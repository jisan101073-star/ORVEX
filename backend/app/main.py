from __future__ import annotations

import io
import re
import secrets
import uuid
import zipfile
from datetime import timezone
from pathlib import Path, PurePosixPath

import httpx
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from .auth import get_current_user
from .config import get_settings
from .database import Base, engine, get_db
from .models import BotProject
from .render_runtime import (
    bot_runtime_token,
    create_bot_service,
    get_bot_logs,
    get_bot_service,
    remove_bot_service,
    restart_bot_service,
    resume_bot_service,
    runtime_is_configured,
    suspend_bot_service,
    validate_environment,
)
from .storage import archive_storage

settings = get_settings()
settings.storage_dir.mkdir(parents=True, exist_ok=True)
Base.metadata.create_all(bind=engine)


def ensure_runtime_schema() -> None:
    """Add runtime columns to existing v0.1 databases without deleting user data."""
    existing = {column["name"] for column in inspect(engine).get_columns("bot_projects")}
    additions = {
        "runtime_service_id": "VARCHAR(128)",
        "runtime_service_url": "VARCHAR(255)",
    }
    with engine.begin() as connection:
        for column_name, column_type in additions.items():
            if column_name not in existing:
                connection.execute(text(f"ALTER TABLE bot_projects ADD COLUMN {column_name} {column_type}"))


ensure_runtime_schema()

app = FastAPI(
    title="ORVEX API",
    version="0.2.0",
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


def validate_zip(data: bytes) -> None:
    """Validate an archive without extracting or executing its contents."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if not entries:
                raise HTTPException(400, "The ZIP file is empty.")
            if len(entries) > settings.max_zip_files:
                raise HTTPException(400, f"ZIP contains too many files (maximum {settings.max_zip_files}).")

            total_size = 0
            has_entrypoint = False
            for entry in entries:
                raw_name = entry.filename.replace("\\", "/")
                path = PurePosixPath(raw_name)
                if path.is_absolute() or ".." in path.parts or not raw_name or "\x00" in raw_name:
                    raise HTTPException(400, "ZIP contains an unsafe file path.")
                if len(path.parts) > 8:
                    raise HTTPException(400, "ZIP folder nesting is too deep.")

                # Unix symlinks are not accepted. Files are never extracted in this release.
                mode = (entry.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise HTTPException(400, "ZIP symbolic links are not allowed.")

                if path.name.lower() == ".env" or path.name.lower().startswith(".env."):
                    raise HTTPException(400, "Do not include .env files. Add secrets later as environment variables.")

                total_size += entry.file_size
                if total_size > settings.max_uncompressed_bytes:
                    raise HTTPException(400, "Uncompressed ZIP contents exceed the 50 MB limit.")
                if entry.file_size > 10 * 1024 * 1024:
                    raise HTTPException(400, "A file inside the ZIP is larger than 10 MB.")
                if entry.file_size > 0 and entry.compress_size == 0:
                    raise HTTPException(400, "ZIP contains an invalid compressed file.")
                if entry.file_size > 0 and entry.file_size / max(entry.compress_size, 1) > 150:
                    raise HTTPException(400, "ZIP compression ratio is too high and was rejected.")

                # Require a single, root-level Python entry file for predictable startup later.
                if len(path.parts) == 1 and path.name in ENTRYPOINTS and not entry.is_dir():
                    has_entrypoint = True

            if not has_entrypoint:
                raise HTTPException(400, "ZIP must contain main.py, bot.py, or app.py at its root.")
    except zipfile.BadZipFile as exc:
        raise HTTPException(400, "The selected file is not a valid ZIP archive.") from exc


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
        "monitor_url": f"{bot.runtime_service_url.rstrip('/')}/health/bot" if bot.runtime_service_url else None,
    }


@app.get("/api/health")
def health() -> dict:
    database_connected = False
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        database_connected = True
    except Exception:
        database_connected = False

    database_persistent = engine.dialect.name == "postgresql"
    storage_configured = archive_storage.configured
    runtime_configured = runtime_is_configured() and database_persistent
    return {
        "success": database_connected,
        "service": "orvex-api",
        "version": "0.2.0",
        "database_connected": database_connected,
        "database_persistent": database_persistent,
        "storage_configured": storage_configured,
        "runtime_connected": runtime_configured,
        "runtime_provider": "render" if runtime_configured else None,
        "message": (
            "ORVEX API and runtime control plane are configured."
            if runtime_configured
            else "ORVEX API is online. Complete the persistent database, private storage, and runtime settings to start bots."
        ),
    }


@app.get("/api/me")
async def me(user: dict = Depends(get_current_user)) -> dict:
    return {"id": user["id"], "email": user.get("email")}


@app.get("/api/bots")
def list_bots(
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    rows = db.scalars(
        select(BotProject).where(BotProject.owner_id == user["id"]).order_by(BotProject.created_at.desc())
    ).all()
    return {"bots": [serialize_bot(bot) for bot in rows]}


@app.post("/api/bots/upload", status_code=status.HTTP_201_CREATED)
async def upload_bot(
    name: str = Form(...),
    file: UploadFile = File(...),
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    clean_name = name.strip()
    if not NAME_PATTERN.fullmatch(clean_name):
        raise HTTPException(400, "Bot name must be 1–48 characters and use simple letters, numbers, spaces, dots, brackets, _ or -.")
    if not file.filename or not file.filename.lower().endswith(".zip"):
        raise HTTPException(400, "Only ZIP archives are accepted.")

    content = await file.read(settings.max_upload_bytes + 1)
    if not content:
        raise HTTPException(400, "The selected ZIP file is empty.")
    if len(content) > settings.max_upload_bytes:
        raise HTTPException(413, "ZIP file is larger than the 20 MB upload limit.")
    validate_zip(content)

    bot_id = str(uuid.uuid4())
    owner_folder = settings.storage_dir / bot_id
    archive_path = owner_folder / "source.zip"
    stored_reference: str | None = None
    try:
        if archive_storage.configured:
            object_path = f"owners/{user['id']}/bots/{bot_id}/source.zip"
            stored_reference = await archive_storage.upload(object_path, content)
        else:
            owner_folder.mkdir(parents=True, exist_ok=False)
            archive_path.write_bytes(content)
            stored_reference = str(archive_path.resolve())

        bot = BotProject(
            id=bot_id,
            owner_id=user["id"],
            name=clean_name,
            original_filename=Path(file.filename).name[:255],
            archive_path=stored_reference,
            archive_size=len(content),
            status="uploaded",
        )
        db.add(bot)
        db.commit()
        db.refresh(bot)
    except Exception:
        db.rollback()
        if stored_reference and stored_reference.startswith("supabase://"):
            try:
                await archive_storage.delete(stored_reference.removeprefix("supabase://"))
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
    message = "ZIP uploaded to private persistent storage and validated." if stored_reference.startswith("supabase://") else "ZIP uploaded to temporary backend storage. Configure Supabase Storage and upload again before starting it."
    return {"success": True, "bot": serialize_bot(bot), "message": message}


class RuntimeStartRequest(BaseModel):
    env: dict[str, str] = Field(default_factory=dict)


def _get_owned_bot(bot_id: str, owner_id: str, db: Session) -> BotProject:
    bot = db.scalar(select(BotProject).where(BotProject.id == bot_id, BotProject.owner_id == owner_id))
    if bot is None:
        raise HTTPException(404, "Bot project not found.")
    return bot


@app.post("/api/bots/{bot_id}/start")
async def start_bot(
    bot_id: str,
    payload: RuntimeStartRequest,
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    bot = _get_owned_bot(bot_id, user["id"], db)
    if engine.dialect.name != "postgresql":
        raise HTTPException(503, "Runtime requires a persistent PostgreSQL database. Connect the ORVEX Supabase database first.")
    if not archive_storage.configured:
        raise HTTPException(503, "Runtime requires private Supabase Storage. Add the backend service-role key first.")
    if not runtime_is_configured():
        raise HTTPException(503, "Runtime is not configured yet. Add the Render API settings and runtime secret to the backend environment.")
    if not bot.archive_path.startswith("supabase://"):
        raise HTTPException(409, "This ZIP is stored temporarily. Upload it again after Supabase Storage has been configured.")

    environment = validate_environment(payload.env)
    if bot.runtime_service_id:
        if environment:
            raise HTTPException(409, "This bot already has a runtime service. Environment-variable editing will be added separately; do not send values again.")
        service = await get_bot_service(bot.runtime_service_id)
        if service.get("suspended") == "suspended":
            await resume_bot_service(bot.runtime_service_id)
            message = "Bot runtime is resuming."
        else:
            message = "Bot runtime service is already active. Use Restart to restart the bot."
        bot.status = "starting"
    else:
        service_id, service_url = await create_bot_service(bot, environment)
        bot.runtime_service_id = service_id
        bot.runtime_service_url = service_url
        bot.status = "starting"
        message = "A separate runtime service has been created for this bot. It may take a few minutes to build and start."

    db.add(bot)
    db.commit()
    db.refresh(bot)
    return {"success": True, "bot": serialize_bot(bot), "message": message}


@app.post("/api/bots/{bot_id}/stop")
async def stop_bot(
    bot_id: str,
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    bot = _get_owned_bot(bot_id, user["id"], db)
    if not bot.runtime_service_id:
        raise HTTPException(409, "This bot has not been started yet.")
    await suspend_bot_service(bot.runtime_service_id)
    bot.status = "stopped"
    db.add(bot)
    db.commit()
    db.refresh(bot)
    return {"success": True, "bot": serialize_bot(bot), "message": "Bot runtime service suspended."}


@app.post("/api/bots/{bot_id}/restart")
async def restart_bot(
    bot_id: str,
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    bot = _get_owned_bot(bot_id, user["id"], db)
    if not bot.runtime_service_id:
        raise HTTPException(409, "This bot has not been started yet.")
    service = await get_bot_service(bot.runtime_service_id)
    if service.get("suspended") == "suspended":
        await resume_bot_service(bot.runtime_service_id)
    else:
        await restart_bot_service(bot.runtime_service_id)
    bot.status = "starting"
    db.add(bot)
    db.commit()
    db.refresh(bot)
    return {"success": True, "bot": serialize_bot(bot), "message": "Bot runtime restart requested."}


@app.get("/api/bots/{bot_id}/logs")
async def bot_logs(
    bot_id: str,
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    bot = _get_owned_bot(bot_id, user["id"], db)
    if not bot.runtime_service_id:
        raise HTTPException(409, "This bot has not been started yet.")
    return {"logs": await get_bot_logs(bot.runtime_service_id)}


@app.get("/api/bots/{bot_id}/runtime-status")
async def bot_runtime_status(
    bot_id: str,
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    bot = _get_owned_bot(bot_id, user["id"], db)
    if not bot.runtime_service_id or not bot.runtime_service_url:
        return {"status": "uploaded", "monitor_url": None}

    service = await get_bot_service(bot.runtime_service_id)
    if service.get("suspended") == "suspended":
        bot.status = "stopped"
    else:
        token = bot_runtime_token(bot)
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                response = await client.get(
                    f"{bot.runtime_service_url.rstrip('/')}/__orvex/status",
                    headers={"Authorization": f"Bearer {token}"},
                )
            if response.status_code == 200:
                runtime_data = response.json()
                bot.status = runtime_data.get("status", "starting")
            else:
                bot.status = "starting"
        except httpx.HTTPError:
            bot.status = "starting"

    db.add(bot)
    db.commit()
    return {"status": bot.status, "monitor_url": f"{bot.runtime_service_url.rstrip('/')}/health/bot"}


@app.get("/api/internal/runtime/bots/{bot_id}/source")
async def runtime_source(
    bot_id: str,
    x_orvex_runtime_key: str = Header(default="", alias="X-Orvex-Runtime-Key"),
    db: Session = Depends(get_db),
) -> Response:
    bot = db.get(BotProject, bot_id)
    if bot is None:
        raise HTTPException(404, "Bot source not found.")
    expected = bot_runtime_token(bot)
    if not x_orvex_runtime_key or not secrets.compare_digest(x_orvex_runtime_key, expected):
        raise HTTPException(401, "Runtime authentication failed.")

    if bot.archive_path.startswith("supabase://"):
        object_path = bot.archive_path.removeprefix("supabase://")
        content = await archive_storage.download(object_path)
    else:
        stored_path = Path(bot.archive_path).resolve()
        storage_root = settings.storage_dir.resolve()
        if storage_root not in stored_path.parents or stored_path.name != "source.zip":
            raise HTTPException(500, "Stored project path failed its safety check.")
        if not stored_path.is_file():
            raise HTTPException(404, "Stored bot ZIP is missing.")
        content = stored_path.read_bytes()
    return Response(content=content, media_type="application/zip", headers={"Cache-Control": "no-store"})


@app.delete("/api/bots/{bot_id}")
async def delete_bot(
    bot_id: str,
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    bot = _get_owned_bot(bot_id, user["id"], db)
    if bot.runtime_service_id:
        await remove_bot_service(bot.runtime_service_id)

    archive_ref = bot.archive_path
    db.delete(bot)
    db.commit()
    if archive_ref.startswith("supabase://"):
        await archive_storage.delete(archive_ref.removeprefix("supabase://"))
    else:
        stored_path = Path(archive_ref).resolve()
        storage_root = settings.storage_dir.resolve()
        if storage_root in stored_path.parents and stored_path.name == "source.zip":
            stored_path.unlink(missing_ok=True)
            try:
                stored_path.parent.rmdir()
            except OSError:
                pass
    return {"success": True, "message": "Bot project and its runtime service were deleted."}
