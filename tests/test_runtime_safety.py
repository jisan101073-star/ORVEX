import io
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Runtime"))
from runner import validate_and_extract  # noqa: E402


def make_zip(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries:
            archive.writestr(name, content)
    return buffer.getvalue()


def test_valid_root_entrypoint_extracts(tmp_path):
    payload = make_zip([
        ("main.py", "print('hello')\n"),
        ("requirements.txt", "python-telegram-bot==21.10\n"),
    ])
    entrypoint = validate_and_extract(payload, tmp_path / "bot")
    assert entrypoint == "main.py"
    assert (tmp_path / "bot" / "main.py").read_text() == "print('hello')\n"


def test_zip_path_traversal_rejected(tmp_path):
    payload = make_zip([
        ("main.py", "print('hello')\n"),
        ("../escaped.py", "bad = True\n"),
    ])
    with pytest.raises(ValueError, match="unsafe file path"):
        validate_and_extract(payload, tmp_path / "bot")
    assert not (tmp_path / "escaped.py").exists()


def test_env_file_rejected(tmp_path):
    payload = make_zip([
        ("main.py", "print('hello')\n"),
        (".env", "BOT_TOKEN=secret\n"),
    ])
    with pytest.raises(ValueError, match="Do not put .env"):
        validate_and_extract(payload, tmp_path / "bot")


def test_missing_root_entrypoint_rejected(tmp_path):
    payload = make_zip([("src/main.py", "print('hello')\n")])
    with pytest.raises(ValueError, match="root"):
        validate_and_extract(payload, tmp_path / "bot")


def test_runtime_environment_rejects_platform_variables(monkeypatch):
    sys.path.insert(0, str(ROOT / "backend"))
    from app.render_runtime import validate_environment
    from fastapi import HTTPException

    assert validate_environment({"BOT_TOKEN": "test-value"}) == {"BOT_TOKEN": "test-value"}
    with pytest.raises(HTTPException):
        validate_environment({"ORVEX_RUNTIME_KEY": "not-allowed"})
    with pytest.raises(HTTPException):
        validate_environment({"PATH": "/tmp"})


def test_render_service_request_shape(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    sys.path.insert(0, str(ROOT / "backend"))
    from app import render_runtime

    settings = SimpleNamespace(
        render_api_key="render-test-key",
        render_owner_id="owner-test",
        render_repo="https://github.com/example/orvex",
        render_branch="main",
        render_root_dir="Runtime",
        render_region="singapore",
        render_plan="free",
        runtime_shared_secret="x" * 48,
        public_api_url="https://api.example.com",
        supabase_service_role_key="service-role-test",
        supabase_url="https://project.example.supabase.co",
    )
    monkeypatch.setattr(render_runtime, "get_settings", lambda: settings)
    captured = {}

    async def fake_request(method, path, *, payload=None, params=None):
        captured.update({"method": method, "path": path, "payload": payload})
        return {"service": {"id": "srv-test", "url": "https://orvex-bot-test.onrender.com"}}

    monkeypatch.setattr(render_runtime, "_request", fake_request)
    bot = SimpleNamespace(id="12345678-1234-5678-1234-567812345678", owner_id="user-test", archive_path="supabase://owners/user/bots/source.zip")
    service_id, service_url = asyncio.run(render_runtime.create_bot_service(bot, {"BOT_TOKEN": "example"}))
    assert service_id == "srv-test"
    assert service_url == "https://orvex-bot-test.onrender.com"
    assert captured["method"] == "POST"
    assert captured["path"] == "/services"
    payload = captured["payload"]
    assert payload["type"] == "web_service"
    assert payload["serviceDetails"]["plan"] == "free"
    assert payload["serviceDetails"]["envSpecificDetails"]["startCommand"] == "python runner.py"
    assert payload["rootDir"] == "Runtime"


def test_shutdown_signals_the_entire_bot_process_group(monkeypatch):
    import signal
    from types import SimpleNamespace

    import runner

    calls = []
    monkeypatch.setattr(runner.os, "killpg", lambda pid, sig: calls.append((pid, sig)))
    process = SimpleNamespace(pid=2468)

    runner._signal_bot_process_group(process, signal.SIGTERM)

    assert calls == [(2468, signal.SIGTERM)]
