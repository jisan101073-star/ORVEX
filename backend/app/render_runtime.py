from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from .config import get_settings
from .models import BotProject

RENDER_API = "https://api.render.com/v1"
ENV_KEY_PATTERN = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
RESERVED_ENV_KEYS = {
    "PORT", "BOT_ID", "BOT_ENV_JSON", "ORVEX_BOT_ID", "ORVEX_RUNTIME_KEY",
    "ORVEX_CONTROL_API", "PATH", "HOME", "USER", "SHELL", "PYTHONPATH",
    "PYTHONHOME", "VIRTUAL_ENV", "LD_PRELOAD", "LD_LIBRARY_PATH", "TMPDIR",
}


def runtime_is_configured() -> bool:
    s = get_settings()
    public_api = urlsplit(s.public_api_url or "")
    return bool(
        s.render_api_key
        and s.render_owner_id
        and s.render_repo.startswith("https://github.com/")
        and len(s.runtime_shared_secret) >= 32
        and public_api.scheme == "https"
        and public_api.netloc
        and s.supabase_url.startswith("https://")
        and s.supabase_service_role_key
    )


def bot_runtime_token(bot: BotProject) -> str:
    s = get_settings()
    if not s.runtime_shared_secret:
        raise HTTPException(503, "Runtime secret is not configured on the backend.")
    payload = f"{bot.owner_id}:{bot.id}".encode("utf-8")
    return hmac.new(s.runtime_shared_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def validate_environment(environment: dict[str, str] | None) -> dict[str, str]:
    if environment is None:
        return {}
    if not isinstance(environment, dict) or len(environment) > 30:
        raise HTTPException(400, "Add no more than 30 environment variables.")
    cleaned: dict[str, str] = {}
    total = 0
    for key, value in environment.items():
        if not isinstance(key, str) or not ENV_KEY_PATTERN.fullmatch(key) or key in RESERVED_ENV_KEYS or key.startswith("ORVEX_"):
            raise HTTPException(400, f"Invalid or reserved environment variable name: {key!s}.")
        if not isinstance(value, str) or len(value) > 8192:
            raise HTTPException(400, f"Environment variable {key} is too long or is not text.")
        total += len(key) + len(value)
        cleaned[key] = value
    if total > 24_000:
        raise HTTPException(400, "The total environment variable size is too large.")
    return cleaned


async def _request(method: str, path: str, *, payload: dict[str, Any] | None = None, params: Any = None) -> Any:
    s = get_settings()
    if not s.render_api_key:
        raise HTTPException(503, "Render API key is not configured on the backend.")
    headers = {"Authorization": f"Bearer {s.render_api_key}", "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=35.0) as client:
        response = await client.request(method, f"{RENDER_API}{path}", headers=headers, json=payload, params=params)
    if response.status_code >= 400:
        details = ""
        try:
            body = response.json()
            details = str(body.get("message") or body.get("detail") or body.get("code") or "")
        except Exception:
            pass
        if response.status_code == 402:
            raise HTTPException(402, "Render requires payment or account verification before it can create this service.")
        if response.status_code == 429:
            raise HTTPException(429, "Render API rate limit reached. Please try again later.")
        if response.status_code in (401, 403):
            raise HTTPException(503, "Render API key is invalid or lacks service permissions.")
        raise HTTPException(502, f"Render could not complete the runtime request ({response.status_code}). {details}".strip())
    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError:
        return {}


async def create_bot_service(bot: BotProject, environment: dict[str, str]) -> tuple[str, str]:
    s = get_settings()
    if not runtime_is_configured():
        raise HTTPException(503, "Runtime setup is incomplete. Configure Render API, Supabase private storage, and the runtime secret first.")
    if not bot.archive_path.startswith("supabase://"):
        raise HTTPException(409, "This ZIP is stored only on temporary backend storage. Configure Supabase Storage and upload the bot again before starting it.")

    service_name = f"orvex-bot-{bot.id.replace('-', '')[:10]}"
    env_vars = [
        {"key": "ORVEX_CONTROL_API", "value": s.public_api_url.rstrip("/")},
        {"key": "ORVEX_BOT_ID", "value": bot.id},
        {"key": "ORVEX_RUNTIME_KEY", "value": bot_runtime_token(bot)},
        {"key": "BOT_ENV_JSON", "value": json.dumps(environment, separators=(",", ":"))},
        {"key": "PYTHON_VERSION", "value": "3.12.8"},
    ]
    payload = {
        "type": "web_service",
        "name": service_name,
        "ownerId": s.render_owner_id,
        "repo": s.render_repo,
        "branch": s.render_branch,
        "rootDir": s.render_root_dir,
        "autoDeployTrigger": "off",
        "envVars": env_vars,
        "serviceDetails": {
            "runtime": "python",
            "plan": s.render_plan,
            "region": s.render_region,
            "numInstances": 1,
            "healthCheckPath": "/health",
            "envSpecificDetails": {
                "buildCommand": "pip install --no-cache-dir -r requirements.txt",
                "startCommand": "python runner.py",
            },
        },
    }
    result = await _request("POST", "/services", payload=payload)
    service = result.get("service", result) if isinstance(result, dict) else {}
    service_id = service.get("id") if isinstance(service, dict) else None
    if not service_id:
        raise HTTPException(502, "Render accepted the request but did not return a service ID.")
    service_url = service.get("url") or f"https://{service_name}.onrender.com"
    return str(service_id), str(service_url)


async def resume_bot_service(service_id: str) -> None:
    await _request("POST", f"/services/{service_id}/resume")


async def suspend_bot_service(service_id: str) -> None:
    await _request("POST", f"/services/{service_id}/suspend")


async def restart_bot_service(service_id: str) -> None:
    await _request("POST", f"/services/{service_id}/restart")


async def remove_bot_service(service_id: str) -> None:
    await _request("DELETE", f"/services/{service_id}")


async def get_bot_service(service_id: str) -> dict[str, Any]:
    result = await _request("GET", f"/services/{service_id}")
    service = result.get("service", result) if isinstance(result, dict) else {}
    return service if isinstance(service, dict) else {}


async def get_bot_logs(service_id: str) -> list[dict[str, str]]:
    s = get_settings()
    result = await _request(
        "GET",
        "/logs",
        params={"ownerId": s.render_owner_id, "resource": [service_id], "limit": 100, "direction": "backward", "type": ["app"]},
    )
    raw_logs = result.get("logs", []) if isinstance(result, dict) else []
    return [
        {"timestamp": str(item.get("timestamp", "")), "message": str(item.get("message", ""))[:4000]}
        for item in raw_logs if isinstance(item, dict)
    ]
