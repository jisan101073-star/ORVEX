
from __future__ import annotations

import logging
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from .config import get_settings


logger = logging.getLogger("orvex.storage")


class SupabaseArchiveStorage:
    """Private Supabase Storage adapter. Credentials stay server-side."""

    def __init__(self) -> None:
        self.settings = get_settings()

    @property
    def configured(self) -> bool:
        return bool(
            self.settings.supabase_url
            and self.settings.supabase_url.startswith("https://")
            and self.settings.supabase_service_role_key
            and self.settings.supabase_storage_bucket
        )

    def _headers(self) -> dict[str, str]:
        if not self.configured:
            raise HTTPException(
                503,
                "Private archive storage is not configured correctly."
            )

        key = self.settings.supabase_service_role_key

        return {
            "apikey": key,
            "Authorization": f"Bearer {key}",
        }

    def _bucket_url(self) -> str:
        return (
            f"{self.settings.supabase_url.rstrip('/')}"
            "/storage/v1/bucket"
        )

    def _object_url(self, object_path: str) -> str:
        bucket = quote(
            self.settings.supabase_storage_bucket,
            safe=""
        )
        path = quote(object_path, safe="/")

        return (
            f"{self.settings.supabase_url.rstrip('/')}"
            f"/storage/v1/object/{bucket}/{path}"
        )

    @staticmethod
    def _response_body(response: httpx.Response) -> str:
        """Return a limited response body for diagnostics."""
        try:
            body = response.text.strip()
            return body[:800] if body else "(empty response)"
        except Exception:
            return "(response body unavailable)"

    async def bucket_diagnostic(self) -> dict:
        """
        Read-only bucket diagnostic.
        Does not create, modify or delete anything.
        """

        if not self.configured:
            return {
                "status": "not_configured",
                "http_status": None,
                "message": "Supabase Storage configuration is incomplete."
            }

        bucket = self.settings.supabase_storage_bucket
        bucket_url = (
            f"{self._bucket_url()}/"
            f"{quote(bucket, safe='')}"
        )

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(
                    bucket_url,
                    headers=self._headers()
                )

            body = self._response_body(response)

            logger.warning(
                "Supabase bucket diagnostic: "
                "bucket=%s status=%s response=%s",
                bucket,
                response.status_code,
                body
            )

            if response.status_code == 200:
                return {
                    "status": "connected",
                    "http_status": 200,
                    "bucket_accessible": True,
                    "response_body": body
                }

            return {
                "status": "http_error",
                "http_status": response.status_code,
                "bucket_accessible": False,
                "response_body": body
            }

        except httpx.TimeoutException as exc:
            logger.exception(
                "Supabase bucket diagnostic timed out."
            )

            return {
                "status": "timeout",
                "http_status": None,
                "error_type": type(exc).__name__,
                "message": str(exc)[:300]
            }

        except httpx.RequestError as exc:
            logger.exception(
                "Supabase bucket diagnostic network error."
            )

            return {
                "status": "network_error",
                "http_status": None,
                "error_type": type(exc).__name__,
                "message": str(exc)[:300]
            }

    async def ensure_bucket(self) -> None:
        """
        Verify the configured bucket.
        Create it only when the bucket list confirms it is absent.
        """

        bucket = self.settings.supabase_storage_bucket
        base = self._bucket_url()

        diagnostic = await self.bucket_diagnostic()

        if diagnostic["status"] == "connected":
            return

        if diagnostic.get("http_status") != 404:
            logger.error(
                "Supabase bucket verification failed: %s",
                diagnostic
            )
            raise HTTPException(
                503,
                "Supabase Storage bucket verification failed. "
                "Check backend logs for diagnostics."
            )

        # A 404 alone is not enough to conclude the bucket is absent.
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                listing = await client.get(
                    base,
                    headers=self._headers()
                )

            listing_body = self._response_body(listing)

            logger.warning(
                "Supabase bucket list diagnostic: "
                "status=%s response=%s",
                listing.status_code,
                listing_body
            )

            if listing.status_code != 200:
                raise HTTPException(
                    503,
                    "Could not verify the Supabase Storage bucket list."
                )

            buckets = listing.json()

            if not isinstance(buckets, list):
                raise HTTPException(
                    503,
                    "Supabase returned an unexpected bucket list."
                )

            bucket_exists = any(
                isinstance(item, dict)
                and item.get("id") == bucket
                for item in buckets
            )

            logger.warning(
                "Supabase bucket list result: "
                "configured_bucket=%s found_in_list=%s",
                bucket,
                bucket_exists
            )

            if bucket_exists:
                raise HTTPException(
                    503,
                    "Bucket appears in the bucket list, "
                    "but its detail endpoint returned 404. "
                    "Check backend logs."
                )

        except HTTPException:
            raise

        except (httpx.RequestError, ValueError) as exc:
            logger.exception(
                "Supabase bucket list verification failed."
            )
            raise HTTPException(
                503,
                "Could not verify Supabase Storage bucket existence."
            ) from exc

        # Create only after the list confirms the bucket is absent.
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                created = await client.post(
                    base,
                    headers={
                        **self._headers(),
                        "Content-Type": "application/json",
                    },
                    json={
                        "id": bucket,
                        "name": bucket,
                        "public": False,
                    },
                )

            logger.warning(
                "Supabase bucket creation result: "
                "bucket=%s status=%s response=%s",
                bucket,
                created.status_code,
                self._response_body(created)
            )

            if created.status_code not in (200, 201, 409):
                raise HTTPException(
                    503,
                    "Could not create the private Supabase Storage bucket."
                )

        except HTTPException:
            raise

        except httpx.RequestError as exc:
            logger.exception(
                "Supabase bucket creation network error."
            )
            raise HTTPException(
                503,
                "Supabase Storage bucket creation failed."
            ) from exc

    async def upload(self, object_path: str, content: bytes) -> str:
        await self.ensure_bucket()

        headers = {
            **self._headers(),
            "Content-Type": "application/zip",
            "x-upsert": "true",
        }

        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.post(
                    self._object_url(object_path),
                    headers=headers,
                    content=content,
                )

            if response.status_code not in (200, 201):
                logger.error(
                    "Supabase upload failed: status=%s response=%s",
                    response.status_code,
                    self._response_body(response)
                )
                raise HTTPException(
                    502,
                    "Could not store the ZIP in private Supabase Storage."
                )

            return f"supabase://{object_path}"

        except httpx.RequestError as exc:
            logger.exception("Supabase upload network error.")
            raise HTTPException(
                502,
                "Could not connect to Supabase Storage for upload."
            ) from exc

    async def download(self, object_path: str) -> bytes:
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.get(
                    self._object_url(object_path),
                    headers=self._headers(),
                )

            if response.status_code != 200:
                logger.error(
                    "Supabase download failed: status=%s response=%s",
                    response.status_code,
                    self._response_body(response)
                )
                raise HTTPException(
                    502,
                    "The bot ZIP could not be retrieved from private storage."
                )

            return response.content

        except httpx.RequestError as exc:
            logger.exception("Supabase download network error.")
            raise HTTPException(
                502,
                "Could not connect to Supabase Storage for download."
            ) from exc

    async def delete(self, object_path: str) -> None:
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.delete(
                    self._object_url(object_path),
                    headers=self._headers(),
                )

            if response.status_code not in (200, 204, 404):
                logger.error(
                    "Supabase delete failed: status=%s response=%s",
                    response.status_code,
                    self._response_body(response)
                )
                raise HTTPException(
                    502,
                    "Could not remove the bot ZIP from private storage."
                )

        except httpx.RequestError as exc:
            logger.exception("Supabase delete network error.")
            raise HTTPException(
                502,
                "Could not connect to Supabase Storage for deletion."
            ) from exc


archive_storage = SupabaseArchiveStorage()
