"""Async qBittorrent Web API v2 client and torrent state helpers."""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import re
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_BTIH_RE = re.compile(r"(?i)xt=urn:btih:([A-Za-z0-9=]+)")

_SEEDING_STATES = frozenset({"uploading", "stalledUP", "queuedUP", "forcedUP", "checkingUP"})
_COMPLETED_IDLE_STATES = frozenset({"pausedUP", "stoppedUP"})
_DOWNLOADING_STATES = frozenset(
    {
        "downloading",
        "forcedDL",
        "metaDL",
        "allocating",
        "checkingDL",
        "queuedDL",
        "checkingResumeData",
        "moving",
    }
)
_STALLED_STATES = frozenset({"stalledDL", "pausedDL", "stoppedDL"})
_ERROR_STATES = frozenset({"error", "missingFiles", "unknown"})


class QBittorrentError(Exception):
    """Base error for qBittorrent API failures."""


class QBittorrentAuthError(QBittorrentError):
    """Raised when qBittorrent login fails or session cannot be authenticated."""


def extract_magnet_hash(uri: str) -> str | None:
    """Extract lowercase 40-char hex infohash from a magnet URI (supports hex or base32)."""
    match = _BTIH_RE.search(uri)
    if not match:
        return None
    raw = match.group(1).strip()
    if len(raw) == 40 and all(c in "0123456789abcdefABCDEF" for c in raw):
        return raw.lower()
    if len(raw) == 32:
        try:
            decoded = base64.b32decode(raw.upper())
            return decoded.hex().lower()
        except (binascii.Error, ValueError):
            return None
    return raw.lower() if raw else None


def _read_bencode_bytes(data: bytes, idx: int) -> tuple[bytes, int]:
    colon = data.find(b":", idx)
    if colon == -1:
        raise ValueError("Missing bencode string colon")
    length = int(data[idx:colon])
    if length < 0:
        raise ValueError("Negative bencode string length")
    start = colon + 1
    end = start + length
    if end > len(data):
        raise ValueError("Truncated bencode string")
    return data[start:end], end


def _skip_bencode(data: bytes, idx: int) -> int:
    if idx >= len(data):
        raise ValueError("Unexpected end of bencode stream")
    token = data[idx : idx + 1]
    if token == b"i":
        end = data.find(b"e", idx + 1)
        if end == -1:
            raise ValueError("Unterminated bencode integer")
        int(data[idx + 1 : end])
        return end + 1
    if token == b"l":
        pos = idx + 1
        while pos < len(data) and data[pos : pos + 1] != b"e":
            pos = _skip_bencode(data, pos)
        if pos >= len(data):
            raise ValueError("Unterminated bencode list")
        return pos + 1
    if token == b"d":
        pos = idx + 1
        while pos < len(data) and data[pos : pos + 1] != b"e":
            _, pos = _read_bencode_bytes(data, pos)
            pos = _skip_bencode(data, pos)
        if pos >= len(data):
            raise ValueError("Unterminated bencode dict")
        return pos + 1
    if b"0" <= token <= b"9":
        _, end = _read_bencode_bytes(data, idx)
        return end
    raise ValueError(f"Invalid bencode token at offset {idx}")


def extract_torrent_infohash(torrent_bytes: bytes) -> str | None:
    """Compute lowercase 40-char SHA-1 infohash from a bencoded .torrent file."""
    try:
        if not torrent_bytes or torrent_bytes[0:1] != b"d":
            return None
        pos = 1
        while pos < len(torrent_bytes) and torrent_bytes[pos : pos + 1] != b"e":
            key, pos = _read_bencode_bytes(torrent_bytes, pos)
            val_start = pos
            val_end = _skip_bencode(torrent_bytes, pos)
            if key == b"info":
                return hashlib.sha1(torrent_bytes[val_start:val_end]).hexdigest().lower()
            pos = val_end
    except (ValueError, IndexError):
        return None
    return None


def normalize_qbit_state(
    raw_state: str, progress: float = 0.0, amount_left: int = 0
) -> tuple[str, bool]:
    """Map qBittorrent raw torrent state to (normalized_state, is_seeding)."""
    state = (raw_state or "").strip()

    if state in _SEEDING_STATES:
        if progress < 0.9999 and amount_left > 0:
            return "downloading", False
        return "completed", True

    if state in _COMPLETED_IDLE_STATES:
        if progress < 0.9999 and amount_left > 0:
            return "stalled", False
        return "completed", False

    if state in _DOWNLOADING_STATES:
        return "downloading", False

    if state in _STALLED_STATES:
        return "stalled", False

    if state in _ERROR_STATES:
        return "failed", False

    if progress >= 0.9999 and amount_left == 0:
        return "completed", False
    return "downloading", False


class QBittorrentClient:
    """Async client for qBittorrent Web API v2 with cookie auth and 403 re-login."""

    def __init__(
        self,
        base_url: str,
        username: str = "",
        password: str = "",
        *,
        timeout_seconds: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.timeout_seconds = timeout_seconds
        self._injected_client = client
        self._owned_client: httpx.AsyncClient | None = None
        self._authenticated = False

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url)

    def _get_client(self) -> httpx.AsyncClient:
        if self._injected_client is not None:
            return self._injected_client
        if self._owned_client is None or self._owned_client.is_closed:
            self._owned_client = httpx.AsyncClient(timeout=self.timeout_seconds)
        return self._owned_client

    async def aclose(self) -> None:
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
            self._owned_client = None

    def _url(self, path: str) -> str:
        if not self.base_url:
            raise QBittorrentError("qBittorrent URL is not configured")
        client = self._get_client()
        if str(client.base_url):
            return path
        return f"{self.base_url}{path}"

    async def login(self) -> None:
        if not self.is_configured:
            raise QBittorrentError("qBittorrent URL is not configured")

        client = self._get_client()
        try:
            resp = await client.post(
                self._url("/api/v2/auth/login"),
                data={"username": self.username, "password": self.password},
            )
        except httpx.RequestError as exc:
            raise QBittorrentError(f"qBittorrent login connection failed: {exc}") from exc

        if resp.status_code in (401, 403):
            raise QBittorrentAuthError("qBittorrent IP banned or authentication forbidden")
        body_text = resp.text.strip()
        if resp.status_code == 204:
            self._authenticated = True
            return
        if resp.status_code == 200 and body_text in ("Ok.", ""):
            self._authenticated = True
            return
        raise QBittorrentAuthError(
            f"qBittorrent login failed (status={resp.status_code}, body={body_text!r})"
        )

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        if not self.is_configured:
            raise QBittorrentError("qBittorrent URL is not configured")

        if not self._authenticated and (self.username or self.password):
            await self.login()

        client = self._get_client()
        try:
            resp = await client.request(method, self._url(path), **kwargs)
        except httpx.RequestError as exc:
            raise QBittorrentError(f"qBittorrent request failed: {exc}") from exc

        if resp.status_code in (401, 403) and (self.username or self.password):
            logger.info(
                "qBittorrent session expired; re-authenticating",
                extra={"status_code": resp.status_code},
            )
            self._authenticated = False
            await self.login()
            try:
                resp = await client.request(method, self._url(path), **kwargs)
            except httpx.RequestError as exc:
                raise QBittorrentError(f"qBittorrent retry failed: {exc}") from exc

        if resp.status_code in (401, 403):
            raise QBittorrentAuthError(
                f"qBittorrent returned {resp.status_code} after authentication"
            )
        if resp.status_code >= 400 and resp.status_code != 409:
            raise QBittorrentError(f"qBittorrent HTTP {resp.status_code} on {method} {path}")
        return resp

    async def ping(self) -> dict[str, Any]:
        resp = await self._request("GET", "/api/v2/app/version")
        return {"version": resp.text.strip()}

    async def ensure_category(self, category: str, save_path: str | None = None) -> None:
        if not category:
            return
        payload: dict[str, str] = {"category": category}
        if save_path:
            payload["savePath"] = save_path
        resp = await self._request("POST", "/api/v2/torrents/createCategory", data=payload)
        if resp.status_code == 409:
            return

    async def add_torrent(
        self,
        url_or_magnet: str = "",
        category: str = "",
        tags: list[str] | None = None,
        save_path: str | None = None,
        *,
        torrent_bytes: bytes | None = None,
        filename: str = "release.torrent",
    ) -> None:
        data: dict[str, str] = {}
        if category:
            data["category"] = category
        if tags:
            data["tags"] = ",".join(t for t in tags if t)
        if save_path:
            data["savepath"] = save_path

        if torrent_bytes is not None:
            resp = await self._request(
                "POST",
                "/api/v2/torrents/add",
                data=data,
                files={"torrents": (filename, torrent_bytes, "application/x-bittorrent")},
            )
        else:
            if not url_or_magnet:
                raise QBittorrentError("Torrent URI or file bytes must be provided")
            data["urls"] = url_or_magnet
            resp = await self._request("POST", "/api/v2/torrents/add", data=data)

        if resp.text.strip() == "Fails.":
            raise QBittorrentError("qBittorrent rejected torrent addition ('Fails.')")

    async def list_torrents(
        self,
        *,
        category: str | None = None,
        tag: str | None = None,
        hashes: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, str] = {}
        if category:
            params["category"] = category
        if tag:
            params["tag"] = tag
        if hashes:
            params["hashes"] = "|".join(h.lower() for h in hashes)

        resp = await self._request("GET", "/api/v2/torrents/info", params=params)
        if resp.status_code == 204 or not resp.content:
            return []
        payload = resp.json()
        return list(payload) if isinstance(payload, list) else []

    async def delete_torrent(self, torrent_hash: str, delete_files: bool = False) -> None:
        await self._request(
            "POST",
            "/api/v2/torrents/delete",
            data={
                "hashes": torrent_hash.lower(),
                "deleteFiles": "true" if delete_files else "false",
            },
        )
