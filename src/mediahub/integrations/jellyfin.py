"""Async Jellyfin REST API client."""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class JellyfinError(Exception):
    """Base error for Jellyfin API operations."""


class JellyfinAuthError(JellyfinError):
    """Raised when Jellyfin rejects the API token."""


class JellyfinClient:
    """Thin async client for Jellyfin library sync, health checks, and scan triggers."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout_seconds: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self.timeout_seconds = timeout_seconds
        self._client = client

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _headers(self) -> dict[str, str]:
        return {
            "X-Emby-Token": self.api_key,
            "Accept": "application/json",
        }

    def _url(self, path: str) -> str:
        if not self.base_url:
            raise JellyfinError("Jellyfin URL is not configured")
        if self._client is not None and str(self._client.base_url):
            return path
        return f"{self.base_url}{path}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        if not self.is_configured:
            raise JellyfinError("Jellyfin URL or API key is not configured")

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self.timeout_seconds)
        try:
            resp = await client.request(
                method,
                self._url(path),
                headers=self._headers(),
                params=params,
                json=json_body,
            )
        except httpx.RequestError as exc:
            raise JellyfinError(f"Jellyfin connection failed: {exc}") from exc
        finally:
            if owns_client:
                await client.aclose()

        if resp.status_code in (401, 403):
            raise JellyfinAuthError("Jellyfin rejected API key (401/403)")
        if resp.status_code >= 400:
            raise JellyfinError(f"Jellyfin HTTP {resp.status_code} on {method} {path}")
        return resp

    async def ping(self) -> dict[str, Any]:
        resp = await self._request("GET", "/System/Info")
        data = resp.json()
        return data if isinstance(data, dict) else {"status": "ok"}

    async def list_movies(self) -> list[dict[str, Any]]:
        resp = await self._request(
            "GET",
            "/Items",
            params={
                "IncludeItemTypes": "Movie",
                "Recursive": "true",
                "Fields": "ProviderIds,Path,ProductionYear,OriginalTitle",
            },
        )
        return list((resp.json() or {}).get("Items") or [])

    async def list_series(self) -> list[dict[str, Any]]:
        resp = await self._request(
            "GET",
            "/Items",
            params={
                "IncludeItemTypes": "Series",
                "Recursive": "true",
                "Fields": "ProviderIds,Path,ProductionYear,OriginalTitle",
            },
        )
        return list((resp.json() or {}).get("Items") or [])

    async def list_episodes(self, series_id: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "IncludeItemTypes": "Episode",
            "Recursive": "true",
            "Fields": "ProviderIds,Path,ParentId,SeriesId",
        }
        if series_id:
            params["ParentId"] = series_id
        resp = await self._request("GET", "/Items", params=params)
        return list((resp.json() or {}).get("Items") or [])

    async def refresh_library(self, item_id: str | None = None) -> None:
        if item_id:
            try:
                await self._request("POST", f"/Items/{item_id}/Refresh")
            except JellyfinError as exc:
                logger.warning(
                    "Targeted Jellyfin item refresh failed; falling back to full scan",
                    extra={"item_id": item_id, "error": str(exc)},
                )
        await self._request("POST", "/Library/Refresh")

    async def get_primary_image(
        self, item_id: str, *, max_width: int = 342
    ) -> tuple[bytes, str] | None:
        if not self.is_configured:
            return None

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self.timeout_seconds)
        try:
            resp = await client.get(
                self._url(f"/Items/{item_id}/Images/Primary"),
                headers={"X-Emby-Token": self.api_key},
                params={"fillWidth": max_width, "quality": 85},
            )
        except httpx.RequestError as exc:
            raise JellyfinError(f"Jellyfin connection failed: {exc}") from exc
        finally:
            if owns_client:
                await client.aclose()

        if resp.status_code == 404:
            return None
        if resp.status_code in (401, 403):
            raise JellyfinAuthError("Jellyfin rejected API key (401/403)")
        if resp.status_code >= 400:
            raise JellyfinError(
                f"Jellyfin HTTP {resp.status_code} on GET /Items/{item_id}/Images/Primary"
            )

        content_type = (
            resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
            or "image/jpeg"
        )
        return resp.content, content_type

    @staticmethod
    def extract_tmdb_id(item: dict[str, Any]) -> int | None:
        providers = item.get("ProviderIds") or {}
        if not isinstance(providers, dict):
            return None
        for key in ("Tmdb", "tmdb", "TMDB"):
            val = providers.get(key)
            if val is not None and str(val).strip().isdigit():
                return int(str(val).strip())
        return None

    @staticmethod
    def extract_imdb_id(item: dict[str, Any]) -> str | None:
        providers = item.get("ProviderIds") or {}
        if not isinstance(providers, dict):
            return None
        for key in ("Imdb", "imdb", "IMDB"):
            val = providers.get(key)
            if val and str(val).strip():
                return str(val).strip()
        return None

    @staticmethod
    def extract_tvdb_id(item: dict[str, Any]) -> int | None:
        providers = item.get("ProviderIds") or {}
        if not isinstance(providers, dict):
            return None
        for key in ("Tvdb", "tvdb", "TVDB"):
            val = providers.get(key)
            if val is not None and str(val).strip().isdigit():
                return int(str(val).strip())
        return None
