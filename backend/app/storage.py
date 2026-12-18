
from __future__ import annotations

import logging
from urllib.parse import quote, urlsplit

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
        url = (self.settings.supabase_url or "").strip()
        return bool(
            url.startswith("https://")
            and self.settings.supabase_service_role_key
            and self.settings.supabase_storage_bucket
        )

    def _base_url(self) -> str:
        return (self.settings.supabase_url or "").strip().rstrip("/")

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
        return f"{self._base_url()}/storage/v1/bucket"

    def _bucket_detail_url(self) -> str:
        bucket = quote(
            self.settings.supabase_storage_bucket,
            safe=""
        )
        return f"{self._bucket_url()}/{bucket}"

    def _object_url(self, object_path: str) -> str:
        bucket = quote(
            self.settings.supabase_storage_bucket,
            safe=""
        )
        path = quote(object_path, safe="/")

        return (
            f"{self._base_url()}"
            f"/storage/v1/object/{bucket}/{path}"
        )

    @staticmethod
    def _response_body(response: httpx.Response) -> str:
        try:
            body = response.text.strip()
            return body[:800] if body else "(empty response)"
        except Exception:
            return "(response body unavailable)"

    @staticmethod
    def _response_info(response: httpx.Response) -> dict:
        return {
            "http_status": response.status_code,
            "response_url": str(response.url),
            "redirect_location": response.headers.get("location"),
            "content_type": response.headers.get("content-type"),
            "response_body": SupabaseArchiveStorage._response_body(
                response
            ),
        }

    async def bucket_diagnostic(self) -> dict:
        """
        Read-only diagnostic.
        Checks the configured bucket and bucket-list endpoint.
        Never creates or modifies a bucket.
        """

        if not self.configured:
            return {
                "status": "not_configured",
                "http_status": None,
                "bucket_accessible": False,
                "message": "Supabase Storage configuration is incomplete.",
            }

        base_url = self._base_url()
        bucket = self.settings.supabase_storage_bucket

        parsed = urlsplit(base_url)

        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            return {
                "status": "invalid_url",
                "http_status": None,
                "bucket_accessible": False,
                "message": (
                    "SUPABASE_URL must be the project base URL, "
                    "without an API path or query string."
                ),
                "configured_url": base_url[:250],
            }

        detail_url = self._bucket_detail_url()
        list_url = self._bucket_url()

        try:
            async with httpx.AsyncClient(
                timeout=20.0,
                follow_redirects=False,
            ) as client:

                detail = await client.get(
                    detail_url,
                    headers=self._headers(),
                )

                detail_info = self._response_info(detail)

                logger.warning(
                    "Supabase bucket detail diagnostic: "
                    "bucket=%s status=%s location=%s",
                    bucket,
                    detail.status_code,
                    detail.headers.get("location"),
                )

                if detail.status_code == 200:
                    return {
                        "status": "connected",
                        "http_status": 200,
                        "bucket_accessible": True,
                        "bucket_list_status": "not_checked",
                        "detail": detail_info,
                    }

                # A detail 404 alone does not prove the bucket is absent.
                listing = await client.get(
                    list_url,
                    headers=self._headers(),
                )

                list_info = self._response_info(listing)

                logger.warning(
                    "Supabase bucket list diagnostic: "
                    "status=%s location=%s",
                    listing.status_code,
                    listing.headers.get("location"),
                )

                bucket_found = None

                if listing.status_code == 200:
                    try:
                        buckets = listing.json()

                        if isinstance(buckets, list):
                            bucket_found = any(
                                isinstance(item, dict)
                                and item.get("id") == bucket
                                for item in buckets
                            )
                    except ValueError:
                        bucket_found = None

                if listing.status_code != 200:
                    status = "endpoint_error"
                    message = (
                        "Supabase Storage bucket-list endpoint "
                        "could not be reached successfully."
                    )
                elif bucket_found is True:
                    status = "bucket_detail_error"
                    message = (
                        "Bucket exists in the list, but its detail "
                        "endpoint did not return HTTP 200."
                    )
                elif bucket_found is False:
                    status = "bucket_not_found"
                    message = (
                        "Storage endpoint is reachable, but the "
                        "configured bucket was not found."
                    )
                else:
                    status = "unexpected_response"
                    message = (
                        "Supabase returned an unexpected bucket-list response."
                    )

                return {
                    "status": status,
                    "http_status": detail.status_code,
                    "bucket_accessible": False,
                    "bucket_list_status": listing.status_code,
                    "bucket_found_in_list": bucket_found,
                    "message": message,
                    "detail": detail_info,
                    "bucket_list": list_info,
                }

        except httpx.TimeoutException as exc:
            logger.exception("Supabase diagnostic timed out.")

            return {
                "status": "timeout",
                "http_status": None,
                "bucket_accessible": False,
                "error_type": type(exc).__name__,
                "message": str(exc)[:300],
            }

        except httpx.RequestError as exc:
            logger.exception("Supabase diagnostic network error.")

            return {
                "status": "network_error",
                "http_status": None,
                "bucket_accessible": False,
                "error_type": type(exc).__name__,
                "message": str(exc)[:300],
            }

    async def ensure_bucket(self) -> None:
        """
        Verify the configured bucket.
        Create it only when the bucket-list endpoint confirms absence.
        """

        bucket = self.settings.supabase_storage_bucket
        base = self._bucket_url()

        diagnostic = await self.bucket_diagnostic()

        if diagnostic.get("status") == "connected":
            return

        # Never create a bucket when the endpoint itself is failing.
        if diagnostic.get("status") != "bucket_not_found":
            logger.error(
                "Supabase bucket verification failed: %s",
                diagnostic,
            )
            raise HTTPException(
                503,
                "Supabase Storage verification failed. "
                "Check backend diagnostics."
            )

        # The read-only diagnostic confirmed that the bucket is absent.
        try:
            async with httpx.AsyncClient(
                timeout=20.0,
                follow_redirects=False,
            ) as client:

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
                self._response_body(created),
            )

            if created.status_code not in (200, 201, 409):
                raise HTTPException(
                    503,
                    "Could not create the private Supabase Storage bucket."
                )

        except HTTPException:
            raise

        except httpx.RequestError as exc:
            logger.exception("Supabase bucket creation network error.")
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
                    self._response_body(response),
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
                    self._response_body(response),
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
                    self._response_body(response),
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
