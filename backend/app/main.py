from __future__ import annotations

import io
import re
import uuid
import zipfile
from datetime import timezone
from pathlib import Path, PurePosixPath

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .auth import get_current_user
from .config import get_settings
from .database import Base, engine, get_db
from .models import BotProject

settings = get_settings()
settings.storage_dir.mkdir(parents=True, exist_ok=True)
Base.metadata.create_all(bind=engine)

app = FastAPI(
    title="ORVEX API",
    version="0.1.0",
    description="ORVEX Bot Hosting control-plane API. Bot execution is not enabled in this release.",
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

    return {
        "success": database_connected,
        "service": "orvex-api",
        "version": "0.1.0",
        "database_connected": database_connected,
        "runtime_connected": False,
        "message": (
            "ORVEX API is online. Python bot runtime is not connected yet."
            if database_connected
            else "ORVEX API is running, but the database connection failed."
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
    owner_folder = settings.storage_dir / bot_id  # Random ID avoids trusting account or filename paths.
    owner_folder.mkdir(parents=True, exist_ok=False)
    archive_path = owner_folder / "source.zip"
    try:
        archive_path.write_bytes(content)
        bot = BotProject(
            id=bot_id,
            owner_id=user["id"],
            name=clean_name,
            original_filename=Path(file.filename).name[:255],
            archive_path=str(archive_path.resolve()),
            archive_size=len(content),
            status="uploaded",
        )
        db.add(bot)
        db.commit()
        db.refresh(bot)
    except Exception:
        db.rollback()
        archive_path.unlink(missing_ok=True)
        owner_folder.rmdir()
        raise
    finally:
        await file.close()

    return {"success": True, "bot": serialize_bot(bot), "message": "ZIP uploaded and validated. It has not been executed."}


@app.delete("/api/bots/{bot_id}")
def delete_bot(
    bot_id: str,
    user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    bot = db.scalar(select(BotProject).where(BotProject.id == bot_id, BotProject.owner_id == user["id"]))
    if bot is None:
        raise HTTPException(404, "Bot project not found.")

    stored_path = Path(bot.archive_path).resolve()
    storage_root = settings.storage_dir.resolve()
    if storage_root not in stored_path.parents or stored_path.name != "source.zip":
        raise HTTPException(500, "Stored project path failed its safety check.")

    db.delete(bot)
    db.commit()
    stored_path.unlink(missing_ok=True)
    try:
        stored_path.parent.rmdir()
    except OSError:
        pass
    return {"success": True, "message": "Bot project deleted."}
