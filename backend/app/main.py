from __future__ import annotations

import io
import re
import secrets
import uuid
import zipfile
from datetime import timezone
from pathlib import Path, PurePosixPath

import httpx
from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    UploadFile,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel, Field

from .auth import get_current_user
from .config import get_settings
from .firebase_db import (
    BotProject,
    delete_bot as firebase_delete_bot,
    firebase_health,
    get_bot as firebase_get_bot,
    list_bots as firebase_list_bots,
    save_bot as firebase_save_bot,
)
from .render_runtime import (
    bot_runtime_token,
    create_bot_service,
    get_bot_logs,
    get_bot_service,
    remove_bot_service,
    render_connection_status,
    restart_bot_service,
    resume_bot_service,
    runtime_is_configured,
    suspend_bot_service,
    validate_environment,
)
from .storage import archive_storage


settings = get_settings()
settings.storage_dir.mkdir(parents=True, exist_ok=True)

app = FastAPI(
    title="ORVEX API",
    version="0.3.0",
    description="ORVEX Bot Hosting control-plane API with per-bot isolated runtime services.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

ENTRYPOINTS = {"main.py", "bot.py", "app.py"}
NAME_PATTERN = re.compile(r"^[\w .()\-]{1,48}$", re.UNICODE)


# ============================================================
# ZIP VALIDATION
# ============================================================

def validate_zip(data: bytes) -> None:
    """Validate an archive without extracting or executing its contents."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()

            if not entries:
                raise HTTPException(400, "The ZIP file is empty.")

            if len(entries) > settings.max_zip_files:
                raise HTTPException(
                    400,
                    f"ZIP contains too many files (maximum {settings.max_zip_files}).",
                )

            total_size = 0
            has_entrypoint = False

            for entry in entries:
                raw_name = entry.filename.replace("\\", "/")
                path = PurePosixPath(raw_name)

                if (
                    path.is_absolute()
                    or ".." in path.parts
                    or not raw_name
                    or "\x00" in raw_name
                ):
                    raise HTTPException(
                        400,
                        "ZIP contains an unsafe file path.",
                    )

                if len(path.parts) > 8:
                    raise HTTPException(
                        400,
                        "ZIP folder nesting is too deep.",
                    )

                mode = (entry.external_attr >> 16) & 0o170000

                if mode == 0o120000:
                    raise HTTPException(
                        400,
                        "ZIP symbolic links are not allowed.",
                    )

                if (
                    path.name.lower() == ".env"
                    or path.name.lower().startswith(".env.")
                ):
                    raise HTTPException(
                        400,
                        "Do not include .env files. Add secrets later as environment variables.",
                    )

                total_size += entry.file_size

                if total_size > settings.max_uncompressed_bytes:
                    raise HTTPException(
                        400,
                        "Uncompressed ZIP contents exceed the 50 MB limit.",
                    )

                if entry.file_size > 10 * 1024 * 1024:
                    raise HTTPException(
                        400,
                        "A file inside the ZIP is larger than 10 MB.",
                    )

                if entry.file_size > 0 and entry.compress_size == 0:
                    raise HTTPException(
                        400,
                        "ZIP contains an invalid compressed file.",
                    )

                if (
                    entry.file_size > 0
                    and entry.file_size / max(entry.compress_size, 1) > 150
                ):
                    raise HTTPException(
                        400,
                        "ZIP compression ratio is too high and was rejected.",
                    )

                if (
                    len(path.parts) == 1
                    and path.name in ENTRYPOINTS
                    and not entry.is_dir()
                ):
                    has_entrypoint = True

            if not has_entrypoint:
                raise HTTPException(
                    400,
                    "ZIP must contain main.py, bot.py, or app.py at its root.",
                )

    except zipfile.BadZipFile as exc:
        raise HTTPException(
            400,
            "The selected file is not a valid ZIP archive.",
        ) from exc


# ============================================================
# BOT SERIALIZATION
# ============================================================

def serialize_bot(bot: BotProject) -> dict:
    created = bot.created_at

    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)

    return {
        "id": bot.id,
        "name": bot.name,
        "filename": bot.original_filename,
        "size": bot.archive_size,
        "status": bot.status,
        "created_at": created.isoformat(),
        "runtime_service_id": bot.runtime_service_id,
        "runtime_service_url": bot.runtime_service_url,
        "monitor_url": (
            f"{bot.runtime_service_url.rstrip('/')}/health/bot"
            if bot.runtime_service_url
            else None
        ),
    }


# ============================================================
# SUPABASE STORAGE CONFIGURATION
# ============================================================

def _storage_configuration() -> dict:
    """Read normalized storage settings without exposing credentials."""
    s = get_settings()

    url = (s.supabase_url or "").strip()
    key = (s.supabase_service_role_key or "").strip()
    bucket = (s.supabase_storage_bucket or "").strip()

    return {
        "url": url,
        "key": key,
        "bucket": bucket,
        "url_present": bool(url),
        "url_https": url.startswith("https://"),
        "key_present": bool(key),
        "bucket_present": bool(bucket),
        "configured": bool(
            url.startswith("https://")
            and key
            and bucket
        ),
    }


# ============================================================
# SUPABASE STORAGE CONFIGURATION DIAGNOSTICS
# ============================================================

@app.get("/api/diagnostics/storage")
async def storage_diagnostics() -> dict:
    """Temporary configuration diagnostic. Never returns secret values."""
    config = _storage_configuration()

    key = config["key"]

    if not key:
        key_format = "missing"
    elif key.startswith("sb_secret_"):
        key_format = "sb_secret"
    elif key.count(".") == 2:
        key_format = "legacy_or_jwt_format"
    else:
        key_format = "other_or_unknown"

    return {
        "service": "orvex-api",
        "diagnostic": "supabase_storage",
        "supabase_url_present": config["url_present"],
        "supabase_url_https": config["url_https"],
        "secret_key_present": config["key_present"],
        "secret_key_format": key_format,
        "bucket_present": config["bucket_present"],
        "archive_storage_configured": archive_storage.configured,
        "health_configuration_valid": config["configured"],
        "message": (
            "Configuration values are present."
            if config["configured"]
            else "One or more Supabase Storage settings are missing or invalid."
        ),
    }


# ============================================================
# SUPABASE STORAGE WRITE PERMISSION TEST
# ============================================================

@app.post("/api/diagnostics/storage/write")
async def test_storage_write(
    user: dict = Depends(get_current_user),
) -> dict:
    """
    Upload a tiny temporary object and delete it immediately.
    This verifies Storage upload and delete permissions only.
    """

    if not archive_storage.configured:
        raise HTTPException(
            503,
            "Supabase Storage is not configured.",
        )

    object_path = (
        f"diagnostics/{user['id']}/"
        f"{uuid.uuid4().hex}.zip"
    )
    test_content = b"ORVEX STORAGE PERMISSION TEST"

    try:
        await archive_storage.upload(
            object_path,
            test_content,
        )
    except HTTPException as exc:
        return {
            "success": False,
            "upload": "failed",
            "delete": "not_needed",
            "cleanup_required": False,
            "message": exc.detail,
        }
    except Exception as exc:
        return {
            "success": False,
            "upload": "failed",
            "delete": "not_needed",
            "cleanup_required": False,
            "error_type": type(exc).__name__,
            "message": "Storage upload test failed.",
        }

    try:
        await archive_storage.delete(object_path)
        deleted = True
    except Exception as exc:
        deleted = False
        return {
            "success": False,
            "upload": "success",
            "delete": "failed",
            "cleanup_required": True,
            "error_type": type(exc).__name__,
            "message": (
                "Upload succeeded, but temporary test-file cleanup failed."
            ),
        }

    return {
        "success": True,
        "upload": "success",
        "delete": "success",
        "cleanup_required": False,
        "message": (
            "Supabase Storage upload and delete permissions verified."
        ),
    }


# ============================================================
# UPDATED SUPABASE STORAGE HEALTH CHECK
# ============================================================

async def _supabase_storage_health() -> dict:
    """
    Read-only Supabase Storage health check.

    Uses archive_storage.bucket_diagnostic() to retrieve
    detailed diagnostic information without exposing credentials.
    """
    config = _storage_configuration()

    result = {
        "status": "not_configured",
        "configured": config["configured"],
        "connected": None,
        "bucket_accessible": None,
        "write_permission": "not_verified",
        "message": "Supabase Storage settings are incomplete.",
        "configuration": {
            "url_present": config["url_present"],
            "url_https": config["url_https"],
            "secret_key_present": config["key_present"],
            "bucket_present": config["bucket_present"],
        },
    }

    if not config["configured"]:
        missing = []

        if not config["url_present"]:
            missing.append("SUPABASE_URL")
        elif not config["url_https"]:
            missing.append("SUPABASE_URL must use HTTPS")

        if not config["key_present"]:
            missing.append("SUPABASE_SERVICE_ROLE_KEY")

        if not config["bucket_present"]:
            missing.append("SUPABASE_STORAGE_BUCKET")

        result["message"] = (
            "Storage configuration incomplete: "
            + ", ".join(missing)
        )
        return result

    try:
        diagnostic = await archive_storage.bucket_diagnostic()

        diagnostic_status = diagnostic.get("status")
        http_status = diagnostic.get("http_status")

        response_body = diagnostic.get("response_body")
        if response_body is not None:
            response_body = str(response_body)[:800]

        result["diagnostic"] = {
            "status": diagnostic_status,
            "http_status": http_status,
            "response_body": response_body,
            "error_type": diagnostic.get("error_type"),
            "error_message": (
                diagnostic.get("error_message")
                or diagnostic.get("message")
            ),
            "detail": diagnostic.get("detail"),
            "bucket_list": diagnostic.get("bucket_list"),
            "bucket_list_status": diagnostic.get("bucket_list_status"),
            "bucket_found_in_list": diagnostic.get("bucket_found_in_list"),
        }

        if diagnostic_status == "connected":
            result.update(
                status="connected",
                connected=True,
                bucket_accessible=True,
                message=(
                    "Supabase Storage bucket endpoint responded successfully. "
                    "Upload permission was not tested."
                ),
            )

        elif http_status in (401, 403):
            result.update(
                status="disconnected",
                connected=False,
                bucket_accessible=False,
                message=(
                    "Supabase rejected the Storage credentials "
                    "or denied access."
                ),
            )

        elif diagnostic_status == "bucket_not_found":
            result.update(
                status="disconnected",
                connected=False,
                bucket_accessible=False,
                message=(
                    "The configured bucket was not found in the "
                    "Supabase Storage bucket list."
                ),
            )

        elif http_status == 404:
            result.update(
                status="disconnected",
                connected=False,
                bucket_accessible=False,
                message=(
                    "Supabase returned HTTP 404 for the configured bucket. "
                    "The bucket name or bucket endpoint needs verification."
                ),
            )

        elif http_status == 429 or (
            isinstance(http_status, int) and http_status >= 500
        ):
            result.update(
                status="unknown",
                message=(
                    "Supabase Storage is temporarily unavailable "
                    "or rate-limited."
                ),
            )

        elif diagnostic_status in ("timeout", "network_error"):
            result.update(
                status="unknown",
                message=(
                    "Could not complete the Supabase Storage check: "
                    + str(
                        diagnostic.get("error_message")
                        or diagnostic.get("message")
                        or diagnostic_status
                    )
                ),
            )

        else:
            result.update(
                status="unknown",
                message=(
                    "Unexpected Supabase Storage diagnostic response."
                ),
            )

    except Exception as exc:
        result.update(
            status="unknown",
            message="Supabase Storage health check failed.",
            diagnostic={
                "error_type": type(exc).__name__,
                "error_message": str(exc)[:500],
            },
        )

    return result


# ============================================================
# MAIN HEALTH CHECK
# ============================================================

@app.get("/api/health")
async def health() -> dict:
    firebase_configured = bool(
        settings.firebase_service_account_json
        and settings.firebase_database_url
    )

    if not firebase_configured:
        database_connected = None
        firebase_status = "not_configured"
        firebase_message = (
            "Firebase credentials or database URL are missing."
        )
    else:
        try:
            database_connected = bool(firebase_health())
            firebase_status = (
                "connected" if database_connected else "disconnected"
            )
            firebase_message = (
                "Firebase Realtime Database responded successfully."
                if database_connected
                else "Firebase health check failed."
            )
        except Exception:
            database_connected = None
            firebase_status = "unknown"
            firebase_message = (
                "Firebase health check could not complete."
            )

    render_check = await render_connection_status()
    storage_check = await _supabase_storage_health()

    render_connected = render_check.get("connected")
    storage_connected = storage_check.get("connected")

    readiness_inputs = (
        database_connected,
        storage_connected,
        render_connected,
    )

    if not runtime_is_configured() or any(
        value is False for value in readiness_inputs
    ):
        runtime_ready = False
        runtime_readiness_status = "blocked"
    elif any(value is None for value in readiness_inputs):
        runtime_ready = None
        runtime_readiness_status = "unknown"
    else:
        runtime_ready = None
        runtime_readiness_status = (
            "needs_manual_write_permission_check"
        )

    return {
        "success": database_connected is True,
        "service": "orvex-api",
        "version": "0.3.0",
        "database_connected": database_connected,
        "database_persistent": database_connected,
        "database_provider": (
            "firebase_realtime_database"
            if database_connected is True
            else None
        ),
        "storage_configured": storage_check["configured"],
        "storage_connected": storage_connected,
        "runtime_connected": render_connected,
        "runtime_provider": (
            "render" if render_connected is True else None
        ),
        "runtime_ready": runtime_ready,
        "runtime_readiness_status": runtime_readiness_status,
        "checks": {
            "firebase": {
                "status": firebase_status,
                "connected": database_connected,
                "message": firebase_message,
            },
            "supabase_storage": storage_check,
            "render": render_check,
        },
        "message": (
            "Health checks completed. "
            "Review each provider's status and message."
        ),
    }


# ============================================================
# USER INFORMATION
# ============================================================

@app.get("/api/me")
async def me(user: dict = Depends(get_current_user)) -> dict:
    return {
        "id": user["id"],
        "email": user.get("email"),
    }


# ============================================================
# BOT LIST
# ============================================================

@app.get("/api/bots")
def list_bots(user: dict = Depends(get_current_user)) -> dict:
    return {
        "bots": [
            serialize_bot(bot)
            for bot in firebase_list_bots(user["id"])
        ]
    }


# ============================================================
# BOT UPLOAD
# ============================================================

@app.post(
    "/api/bots/upload",
    status_code=status.HTTP_201_CREATED,
)
async def upload_bot(
    name: str = Form(...),
    file: UploadFile = File(...),
    user: dict = Depends(get_current_user),
) -> dict:
    clean_name = name.strip()

    if not NAME_PATTERN.fullmatch(clean_name):
        raise HTTPException(
            400,
            "Bot name must be 1–48 characters and use simple letters, numbers, spaces, dots, brackets, _ or -.",
        )

    if not file.filename or not file.filename.lower().endswith(".zip"):
        raise HTTPException(
            400,
            "Only ZIP archives are accepted.",
        )

    content = await file.read(settings.max_upload_bytes + 1)

    if not content:
        raise HTTPException(
            400,
            "The selected ZIP file is empty.",
        )

    if len(content) > settings.max_upload_bytes:
        raise HTTPException(
            413,
            "ZIP file is larger than the 20 MB upload limit.",
        )

    validate_zip(content)

    bot_id = str(uuid.uuid4())
    owner_folder = settings.storage_dir / bot_id
    archive_path = owner_folder / "source.zip"
    stored_reference: str | None = None

    try:
        if archive_storage.configured:
            object_path = (
                f"owners/{user['id']}/bots/{bot_id}/source.zip"
            )
            stored_reference = await archive_storage.upload(
                object_path,
                content,
            )
        else:
            owner_folder.mkdir(
                parents=True,
                exist_ok=False,
            )
            archive_path.write_bytes(content)
            stored_reference = str(
                archive_path.resolve()
            )

        bot = BotProject(
            id=bot_id,
            owner_id=user["id"],
            name=clean_name,
            original_filename=Path(file.filename).name[:255],
            archive_path=stored_reference,
            archive_size=len(content),
            status="uploaded",
        )

        firebase_save_bot(bot)

    except Exception:
        if (
            stored_reference
            and stored_reference.startswith("supabase://")
        ):
            try:
                await archive_storage.delete(
                    stored_reference.removeprefix("supabase://")
                )
            except Exception:
                pass
        elif archive_path.exists():
            archive_path.unlink(missing_ok=True)
            try:
                owner_folder.rmdir()
            except OSError:
                pass
        raise

    finally:
        await file.close()

    assert stored_reference is not None

    message = (
        "ZIP uploaded to private persistent storage and validated."
        if stored_reference.startswith("supabase://")
        else (
            "ZIP uploaded to temporary backend storage. "
            "Configure Supabase Storage and upload again before starting it."
        )
    )

    return {
        "success": True,
        "bot": serialize_bot(bot),
        "message": message,
    }


# ============================================================
# RUNTIME REQUEST MODEL
# ============================================================

class RuntimeStartRequest(BaseModel):
    env: dict[str, str] = Field(default_factory=dict)


# ============================================================
# OWNERSHIP VALIDATION
# ============================================================

def _get_owned_bot(
    bot_id: str,
    owner_id: str,
) -> BotProject:
    bot = firebase_get_bot(bot_id)

    if bot is None or bot.owner_id != owner_id:
        raise HTTPException(
            404,
            "Bot project not found.",
        )

    return bot


# ============================================================
# START BOT
# ============================================================

@app.post("/api/bots/{bot_id}/start")
async def start_bot(
    bot_id: str,
    payload: RuntimeStartRequest,
    user: dict = Depends(get_current_user),
) -> dict:
    bot = _get_owned_bot(bot_id, user["id"])

    if not firebase_health():
        raise HTTPException(
            503,
            "Firebase Realtime Database is not connected.",
        )

    if not archive_storage.configured:
        raise HTTPException(
            503,
            "Runtime requires private Supabase Storage. Add the backend service-role key first.",
        )

    if not runtime_is_configured():
        raise HTTPException(
            503,
            "Runtime is not configured yet. Add the Render API settings and runtime secret to the backend environment.",
        )

    if not bot.archive_path.startswith("supabase://"):
        raise HTTPException(
            409,
            "This ZIP is stored temporarily. Upload it again after Supabase Storage has been configured.",
        )

    environment = validate_environment(payload.env)

    if bot.runtime_service_id:
        if environment:
            raise HTTPException(
                409,
                "This bot already has a runtime service. Environment-variable editing will be added separately; do not send values again.",
            )

        service = await get_bot_service(
            bot.runtime_service_id
        )

        if service.get("suspended") == "suspended":
            await resume_bot_service(
                bot.runtime_service_id
            )
            message = "Bot runtime is resuming."
        else:
            message = (
                "Bot runtime service is already active. "
                "Use Restart to restart the bot."
            )

        bot.status = "starting"
    else:
        service_id, service_url = await create_bot_service(
            bot,
            environment,
        )
        bot.runtime_service_id = service_id
        bot.runtime_service_url = service_url
        bot.status = "starting"
        message = (
            "A separate runtime service has been created for this bot. "
            "It may take a few minutes to build and start."
        )

    firebase_save_bot(bot)

    return {
        "success": True,
        "bot": serialize_bot(bot),
        "message": message,
    }


# ============================================================
# STOP BOT
# ============================================================

@app.post("/api/bots/{bot_id}/stop")
async def stop_bot(
    bot_id: str,
    user: dict = Depends(get_current_user),
) -> dict:
    bot = _get_owned_bot(bot_id, user["id"])

    if not bot.runtime_service_id:
        raise HTTPException(
            409,
            "This bot has not been started yet.",
        )

    await suspend_bot_service(
        bot.runtime_service_id
    )

    bot.status = "stopped"
    firebase_save_bot(bot)

    return {
        "success": True,
        "bot": serialize_bot(bot),
        "message": "Bot runtime service suspended.",
    }


# ============================================================
# RESTART BOT
# ============================================================

@app.post("/api/bots/{bot_id}/restart")
async def restart_bot(
    bot_id: str,
    user: dict = Depends(get_current_user),
) -> dict:
    bot = _get_owned_bot(bot_id, user["id"])

    if not bot.runtime_service_id:
        raise HTTPException(
            409,
            "This bot has not been started yet.",
        )

    service = await get_bot_service(
        bot.runtime_service_id
    )

    if service.get("suspended") == "suspended":
        await resume_bot_service(
            bot.runtime_service_id
        )
    else:
        await restart_bot_service(
            bot.runtime_service_id
        )

    bot.status = "starting"
    firebase_save_bot(bot)

    return {
        "success": True,
        "bot": serialize_bot(bot),
        "message": "Bot runtime restart requested.",
    }


# ============================================================
# BOT LOGS
# ============================================================

@app.get("/api/bots/{bot_id}/logs")
async def bot_logs(
    bot_id: str,
    user: dict = Depends(get_current_user),
) -> dict:
    bot = _get_owned_bot(bot_id, user["id"])

    if not bot.runtime_service_id:
        raise HTTPException(
            409,
            "This bot has not been started yet.",
        )

    return {
        "logs": await get_bot_logs(
            bot.runtime_service_id
        )
    }


# ============================================================
# BOT RUNTIME STATUS
# ============================================================

@app.get("/api/bots/{bot_id}/runtime-status")
async def bot_runtime_status(
    bot_id: str,
    user: dict = Depends(get_current_user),
) -> dict:
    bot = _get_owned_bot(bot_id, user["id"])

    if (
        not bot.runtime_service_id
        or not bot.runtime_service_url
    ):
        return {
            "status": "uploaded",
            "monitor_url": None,
        }

    service = await get_bot_service(
        bot.runtime_service_id
    )

    if service.get("suspended") == "suspended":
        bot.status = "stopped"
    else:
        token = bot_runtime_token(bot)

        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                response = await client.get(
                    (
                        f"{bot.runtime_service_url.rstrip('/')}"
                        "/__orvex/status"
                    ),
                    headers={
                        "Authorization": f"Bearer {token}"
                    },
                )

            if response.status_code == 200:
                runtime_data = response.json()
                bot.status = runtime_data.get(
                    "status",
                    "starting",
                )
            else:
                bot.status = "starting"

        except httpx.HTTPError:
            bot.status = "starting"

    firebase_save_bot(bot)

    return {
        "status": bot.status,
        "monitor_url": (
            f"{bot.runtime_service_url.rstrip('/')}/health/bot"
        ),
    }


# ============================================================
# INTERNAL RUNTIME SOURCE
# ============================================================

@app.get(
    "/api/internal/runtime/bots/{bot_id}/source"
)
async def runtime_source(
    bot_id: str,
    x_orvex_runtime_key: str = Header(
        default="",
        alias="X-Orvex-Runtime-Key",
    ),
) -> Response:
    bot = firebase_get_bot(bot_id)

    if bot is None:
        raise HTTPException(
            404,
            "Bot source not found.",
        )

    expected = bot_runtime_token(bot)

    if (
        not x_orvex_runtime_key
        or not secrets.compare_digest(
            x_orvex_runtime_key,
            expected,
        )
    ):
        raise HTTPException(
            401,
            "Runtime authentication failed.",
        )

    if bot.archive_path.startswith("supabase://"):
        object_path = bot.archive_path.removeprefix(
            "supabase://"
        )
        content = await archive_storage.download(
            object_path
        )
    else:
        stored_path = Path(
            bot.archive_path
        ).resolve()
        storage_root = settings.storage_dir.resolve()

        if (
            storage_root not in stored_path.parents
            or stored_path.name != "source.zip"
        ):
            raise HTTPException(
                500,
                "Stored project path failed its safety check.",
            )

        if not stored_path.is_file():
            raise HTTPException(
                404,
                "Stored bot ZIP is missing.",
            )

        content = stored_path.read_bytes()

    return Response(
        content=content,
        media_type="application/zip",
        headers={
            "Cache-Control": "no-store"
        },
    )


# ============================================================
# DELETE BOT
# ============================================================

@app.delete("/api/bots/{bot_id}")
async def delete_bot(
    bot_id: str,
    user: dict = Depends(get_current_user),
) -> dict:
    bot = _get_owned_bot(
        bot_id,
        user["id"],
    )

    if bot.runtime_service_id:
        await remove_bot_service(
            bot.runtime_service_id
        )

    archive_ref = bot.archive_path

    firebase_delete_bot(bot_id)

    if archive_ref.startswith("supabase://"):
        await archive_storage.delete(
            archive_ref.removeprefix("supabase://")
        )
    else:
        stored_path = Path(
            archive_ref
        ).resolve()
        storage_root = settings.storage_dir.resolve()

        if (
            storage_root in stored_path.parents
            and stored_path.name == "source.zip"
        ):
            stored_path.unlink(missing_ok=True)
            try:
                stored_path.parent.rmdir()
            except OSError:
                pass

    return {
        "success": True,
        "message": (
            "Bot project and its runtime service were deleted."
        ),
    }
