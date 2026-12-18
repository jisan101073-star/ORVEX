from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hmac
import io
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import venv
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Header, HTTPException

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s ORVEX-RUNTIME %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("orvex-runtime")

BOT_ID = os.getenv("ORVEX_BOT_ID", "")
CONTROL_API = os.getenv("ORVEX_CONTROL_API", "").rstrip("/")
RUNTIME_KEY = os.getenv("ORVEX_RUNTIME_KEY", "")

state: dict[str, Any] = {
    "status": "starting",
    "message": "Runtime service is booting.",
    "return_code": None,
    "process": None,
    "workdir": None,
    "venv_dir": None,
    "task": None,
}


def validate_and_extract(archive_bytes: bytes, destination: Path) -> str:
    """Extract a validated ZIP without honoring links or archive permissions."""
    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            entries = archive.infolist()
            if not entries or len(entries) > 100:
                raise ValueError("ZIP file is empty or contains too many files.")

            total_size = 0
            entrypoint: str | None = None
            seen_paths: set[str] = set()
            for item in entries:
                normalized = item.filename.replace("\\", "/")
                path = PurePosixPath(normalized)
                if (
                    not normalized
                    or path.is_absolute()
                    or ".." in path.parts
                    or "\x00" in normalized
                    or any(part in {"", "."} for part in path.parts)
                ):
                    raise ValueError("ZIP contains an unsafe file path.")
                if len(path.parts) > 8:
                    raise ValueError("ZIP directory nesting is too deep.")
                mode = (item.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise ValueError("ZIP symbolic links are not allowed.")
                if path.name.lower() == ".env" or path.name.lower().startswith(".env."):
                    raise ValueError("Do not put .env files in the bot ZIP. Use ORVEX environment variables.")
                if path.parts[0] == "__orvex_venv__":
                    raise ValueError("ZIP uses a reserved ORVEX runtime path.")

                key = str(path)
                if key in seen_paths:
                    raise ValueError("ZIP contains duplicate file paths.")
                seen_paths.add(key)

                total_size += item.file_size
                if total_size > 50 * 1024 * 1024 or item.file_size > 10 * 1024 * 1024:
                    raise ValueError("ZIP contents exceed the allowed uncompressed size.")
                if item.file_size and item.file_size / max(item.compress_size, 1) > 150:
                    raise ValueError("ZIP compression ratio is too high.")
                if len(path.parts) == 1 and path.name in {"main.py", "bot.py", "app.py"} and not item.is_dir():
                    entrypoint = path.name

            if not entrypoint:
                raise ValueError("ZIP must include main.py, bot.py, or app.py at its root.")

            destination.mkdir(parents=True, exist_ok=True)
            for item in entries:
                if item.is_dir():
                    continue
                relative = PurePosixPath(item.filename.replace("\\", "/"))
                target = (destination / Path(*relative.parts)).resolve()
                root = destination.resolve()
                if root not in target.parents:
                    raise ValueError("ZIP contains an unsafe extraction path.")
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item, "r") as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
            return entrypoint
    except zipfile.BadZipFile as exc:
        raise ValueError("Uploaded file is not a valid ZIP archive.") from exc


async def download_source() -> bytes:
    if not BOT_ID or not CONTROL_API or not RUNTIME_KEY:
        raise RuntimeError("Runtime environment is incomplete. Check ORVEX_BOT_ID, ORVEX_CONTROL_API, and ORVEX_RUNTIME_KEY.")
    url = f"{CONTROL_API}/api/internal/runtime/bots/{BOT_ID}/source"
    async with httpx.AsyncClient(timeout=90.0, follow_redirects=False) as client:
        response = await client.get(url, headers={"X-Orvex-Runtime-Key": RUNTIME_KEY})
    if response.status_code != 200:
        raise RuntimeError(f"Could not download this bot's private source archive (HTTP {response.status_code}).")
    if len(response.content) > 20 * 1024 * 1024:
        raise RuntimeError("Bot source archive is larger than the upload limit.")
    return response.content


def bot_environment() -> dict[str, str]:
    try:
        user_env = json.loads(os.getenv("BOT_ENV_JSON", "{}"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("BOT_ENV_JSON is invalid JSON.") from exc
    if not isinstance(user_env, dict):
        raise RuntimeError("Bot environment variables must be a JSON object.")
    for key, value in user_env.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise RuntimeError("Bot environment variable entries must be text.")
    return user_env


def sanitized_build_environment() -> dict[str, str]:
    """Do not expose platform/runtime secrets to pip build hooks."""
    keep = {"PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    env = {key: value for key, value in os.environ.items() if key in keep}
    env["PYTHONUNBUFFERED"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    return env


def sanitized_bot_environment(user_env: dict[str, str], workdir: Path, venv_dir: Path) -> dict[str, str]:
    """Give the bot only its own variables plus a minimal process environment."""
    temp_dir = workdir / "tmp"
    temp_dir.mkdir(exist_ok=True)
    env = {
        "PATH": f"{venv_dir / 'bin'}:{os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin')}",
        "VIRTUAL_ENV": str(venv_dir),
        "HOME": str(workdir),
        "TMPDIR": str(temp_dir),
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.update(user_env)
    return env


async def prepare_and_launch() -> None:
    workdir = Path(tempfile.mkdtemp(prefix="orvex-bot-"))
    venv_dir = Path(tempfile.mkdtemp(prefix="orvex-venv-"))
    state["workdir"] = str(workdir)
    state["venv_dir"] = str(venv_dir)
    try:
        state["status"] = "downloading"
        state["message"] = "Downloading bot source from private storage."
        archive_bytes = await download_source()

        state["status"] = "validating"
        state["message"] = "Validating bot source ZIP."
        entrypoint = validate_and_extract(archive_bytes, workdir)

        state["status"] = "installing"
        state["message"] = "Creating a private Python environment for this bot."
        await asyncio.to_thread(venv.EnvBuilder(with_pip=True, clear=True).create, str(venv_dir))
        venv_python = venv_dir / "bin" / "python"
        if not venv_python.is_file():
            raise RuntimeError("Could not create the bot's isolated Python environment.")

        requirements = workdir / "requirements.txt"
        if requirements.is_file():
            result = await asyncio.to_thread(
                subprocess.run,
                [str(venv_python), "-m", "pip", "install", "--disable-pip-version-check", "--no-cache-dir", "-r", str(requirements)],
                cwd=str(workdir),
                env=sanitized_build_environment(),
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
            for line in (result.stdout or "").splitlines()[-30:]:
                log.info("pip: %s", line[:1000])
            for line in (result.stderr or "").splitlines()[-30:]:
                log.info("pip: %s", line[:1000])
            if result.returncode != 0:
                raise RuntimeError("Dependency installation failed. Check the runtime logs and requirements.txt.")

        user_env = bot_environment()
        command = [str(venv_python), str(workdir / entrypoint)]
        log.info("Launching bot process for bot id %s", BOT_ID)
        process = subprocess.Popen(
            command,
            cwd=str(workdir),
            env=sanitized_bot_environment(user_env, workdir, venv_dir),
            stdin=subprocess.DEVNULL,
            stdout=None,
            stderr=None,
            close_fds=True,
            start_new_session=True,
        )
        state["process"] = process
        state["status"] = "running"
        state["message"] = "Bot process started."
        return_code = await asyncio.to_thread(process.wait)
        state["return_code"] = return_code
        state["status"] = "stopped" if return_code == 0 else "failed"
        state["message"] = "Bot process exited normally." if return_code == 0 else f"Bot process exited with code {return_code}."
        log.info("Bot process exited with code %s", return_code)
    except Exception as exc:
        state["status"] = "failed"
        state["message"] = str(exc)[:500]
        log.exception("Bot startup failed")
    finally:
        if state["status"] != "running":
            shutil.rmtree(workdir, ignore_errors=True)
            shutil.rmtree(venv_dir, ignore_errors=True)
            state["workdir"] = None
            state["venv_dir"] = None
            log.info("Runtime state: %s", state["status"])


def _signal_bot_process_group(process: subprocess.Popen, sig: int) -> None:
    """Stop the bot and any child processes it started in its own session."""
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass
    except (AttributeError, PermissionError, OSError):
        # Keep shutdown best-effort on platforms without POSIX process groups.
        try:
            process.send_signal(sig)
        except ProcessLookupError:
            pass


async def shutdown_runtime() -> None:
    process = state.get("process")
    if process and process.poll() is None:
        _signal_bot_process_group(process, signal.SIGTERM)
        try:
            await asyncio.to_thread(process.wait, timeout=10)
        except subprocess.TimeoutExpired:
            _signal_bot_process_group(process, signal.SIGKILL)
            await asyncio.to_thread(process.wait)
    for key in ("workdir", "venv_dir"):
        path = state.get(key)
        if path:
            shutil.rmtree(path, ignore_errors=True)
            state[key] = None


@asynccontextmanager
async def runtime_lifespan(application: FastAPI):
    state["task"] = asyncio.create_task(prepare_and_launch())
    try:
        yield
    finally:
        await shutdown_runtime()
        task = state.get("task")
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


app = FastAPI(title="ORVEX Bot Runtime", version="0.2.0", lifespan=runtime_lifespan)


@app.get("/health")
async def health() -> dict[str, Any]:
    # This endpoint is for service liveness and uptime monitors.
    return {"success": True, "service": "orvex-bot-runtime", "bot_id": BOT_ID, "bot_status": state.get("status")}


@app.get("/health/bot")
async def bot_health() -> dict[str, Any]:
    process = state.get("process")
    if process and process.poll() is None and state.get("status") == "running":
        return {"success": True, "status": "running"}
    raise HTTPException(status_code=503, detail={"success": False, "status": state.get("status"), "message": state.get("message")})


@app.get("/__orvex/status")
async def internal_status(authorization: str = Header(default="")) -> dict[str, Any]:
    if not RUNTIME_KEY or not hmac.compare_digest(authorization, f"Bearer {RUNTIME_KEY}"):
        raise HTTPException(401, "Unauthorized")
    process = state.get("process")
    if process and process.poll() is not None and state.get("status") == "running":
        state["status"] = "failed" if process.returncode else "stopped"
        state["return_code"] = process.returncode
    return {"status": state.get("status", "starting"), "message": state.get("message", "")}


if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
