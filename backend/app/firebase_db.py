from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import firebase_admin
from firebase_admin import credentials, db
from fastapi import HTTPException

from .config import get_settings

ROOT = "ORVEX"


def _initialize() -> None:
    settings = get_settings()
    if not settings.firebase_service_account_json or not settings.firebase_database_url:
        raise RuntimeError("Firebase Realtime Database is not configured. Set FIREBASE_SERVICE_ACCOUNT_JSON and FIREBASE_DATABASE_URL.")
    try:
        service_account: dict[str, Any] = json.loads(settings.firebase_service_account_json)
    except json.JSONDecodeError as exc:
        raise RuntimeError("FIREBASE_SERVICE_ACCOUNT_JSON is not valid JSON.") from exc
    if not isinstance(service_account, dict) or not service_account.get("project_id") or not service_account.get("private_key"):
        raise RuntimeError("Firebase service account JSON is missing required fields.")
    if not firebase_admin._apps:
        cred = credentials.Certificate(service_account)
        firebase_admin.initialize_app(cred, {"databaseURL": settings.firebase_database_url})


def _ref(path: str):
    _initialize()
    clean = "/".join(part for part in path.strip("/").split("/") if part)
    return db.reference(f"/{ROOT}/{clean}" if clean else f"/{ROOT}")


class BotProject:
    FIELDS = ("id", "owner_id", "name", "original_filename", "archive_path", "archive_size", "status", "runtime_service_id", "runtime_service_url", "created_at")

    def __init__(self, **values: Any):
        for field in self.FIELDS:
            setattr(self, field, values.get(field))
        self.id = self.id or ""
        self.status = self.status or "uploaded"
        self.created_at = self.created_at or datetime.now(timezone.utc).isoformat()
        if isinstance(self.created_at, str):
            self.created_at = datetime.fromisoformat(self.created_at.replace("Z", "+00:00"))

    def to_dict(self) -> dict[str, Any]:
        result = {}
        for field in self.FIELDS:
            value = getattr(self, field)
            result[field] = value.isoformat() if isinstance(value, datetime) else value
        return result


def firebase_health() -> bool:
    try:
        _ref("meta").get()
        return True
    except Exception:
        return False


def list_bots(owner_id: str) -> list[BotProject]:
    try:
        data = _ref("bots").get() or {}
    except Exception as exc:
        raise HTTPException(503, "Firebase Realtime Database is unavailable.") from exc
    rows = [BotProject(**item) for item in data.values() if isinstance(item, dict) and item.get("owner_id") == owner_id]
    return sorted(rows, key=lambda item: item.created_at, reverse=True)


def get_bot(bot_id: str) -> BotProject | None:
    try:
        data = _ref(f"bots/{bot_id}").get()
    except Exception as exc:
        raise HTTPException(503, "Firebase Realtime Database is unavailable.") from exc
    return BotProject(**data) if isinstance(data, dict) else None


def save_bot(bot: BotProject) -> BotProject:
    try:
        _ref(f"bots/{bot.id}").set(bot.to_dict())
    except Exception as exc:
        raise HTTPException(503, "Could not save bot data to Firebase Realtime Database.") from exc
    return bot


def delete_bot(bot_id: str) -> None:
    try:
        _ref(f"bots/{bot_id}").delete()
    except Exception as exc:
        raise HTTPException(503, "Could not delete bot data from Firebase Realtime Database.") from exc
