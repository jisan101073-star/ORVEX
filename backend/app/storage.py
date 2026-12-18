from __future__ import annotations

from urllib.parse import quote

import httpx
from fastapi import HTTPException

from .config import get_settings


class SupabaseArchiveStorage:
    """Private Supabase Storage adapter. Service-role credentials stay server-side."""

    def __init__(self) -> None:
        self.settings = get_settings()

    @property
    def configured(self) -> bool:
        return bool(self.settings.supabase_url and self.settings.supabase_service_role_key)

    def _headers(self) -> dict[str, str]:
        if not self.configured:
            raise HTTPException(503, "Private archive storage is not configured on the backend.")
        key = self.settings.supabase_service_role_key
        return {"apikey": key, "Authorization": f"Bearer {key}"}

    def _object_url(self, object_path: str) -> str:
        bucket = quote(self.settings.supabase_storage_bucket, safe="")
        path = quote(object_path, safe="/")
        return f"{self.settings.supabase_url.rstrip('/')}/storage/v1/object/{bucket}/{path}"

    async def ensure_bucket(self) -> None:
        headers = self._headers()
        base = f"{self.settings.supabase_url.rstrip('/')}/storage/v1/bucket"
        async with httpx.AsyncClient(timeout=15.0) as client:
            check = await client.get(f"{base}/{quote(self.settings.supabase_storage_bucket, safe='')}", headers=headers)
            if check.status_code == 200:
                return
            if check.status_code not in (404,):
                raise HTTPException(503, "Could not check the private Supabase Storage bucket.")
            created = await client.post(
                base,
                headers={**headers, "Content-Type": "application/json"},
                json={"id": self.settings.supabase_storage_bucket, "name": self.settings.supabase_storage_bucket, "public": False},
            )
            if created.status_code not in (200, 201, 409):
                raise HTTPException(503, "Could not create the private Supabase Storage bucket.")

    async def upload(self, object_path: str, content: bytes) -> str:
        await self.ensure_bucket()
        headers = {**self._headers(), "Content-Type": "application/zip", "x-upsert": "true"}
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(self._object_url(object_path), headers=headers, content=content)
        if response.status_code not in (200, 201):
            raise HTTPException(502, "Could not store the ZIP in private Supabase Storage.")
        return f"supabase://{object_path}"

    async def download(self, object_path: str) -> bytes:
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.get(self._object_url(object_path), headers=self._headers())
        if response.status_code != 200:
            raise HTTPException(502, "The bot ZIP could not be retrieved from private storage.")
        return response.content

    async def delete(self, object_path: str) -> None:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.delete(self._object_url(object_path), headers=self._headers())
        if response.status_code not in (200, 204, 404):
            raise HTTPException(502, "Could not remove the bot ZIP from private storage.")


archive_storage = SupabaseArchiveStorage()
