"""Pluggable release indexer providers (Prowlarr, Torznab, Mock) and release ranker."""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from typing import Any
from urllib.parse import quote

import httpx

from mediahub.models.schemas import ReleaseCandidate
from mediahub.services.naming import extract_quality

_CAM_TAGS_RE = re.compile(r"(?i)\b(CAM|HDCAM|TS|TELESYNC|TELECINE|TC|WORKPRINT|SCR)\b")
_REMUX_TAGS_RE = re.compile(r"(?i)\b(REMUX|BDREMUX)\b")
_X265_TAGS_RE = re.compile(r"(?i)(?:^|[^A-Za-z0-9])(x265|H\.?265|HEVC)(?:[^A-Za-z0-9]|$)")
_TORZNAB_UNSUPPORTED_CODES = frozenset({"201", "202", "203"})


class IndexerError(Exception):
    """Raised when an indexer query fails or returns malformed data."""


class TorznabApiError(IndexerError):
    """Raised when a Torznab endpoint returns an XML <error> element."""

    def __init__(self, code: str, description: str) -> None:
        self.code = code
        self.description = description
        super().__init__(f"Torznab error {code}: {description}".strip())


class IndexerProvider(ABC):
    """Adapter contract for searching downloadable releases."""

    @abstractmethod
    async def ping(self) -> dict[str, Any]:
        """Verify connectivity and credentials against the indexer."""

    @abstractmethod
    async def search_movie(
        self,
        title: str,
        year: int | None = None,
        tmdb_id: int | None = None,
        imdb_id: str | None = None,
    ) -> list[ReleaseCandidate]:
        """Search releases for a movie."""

    @abstractmethod
    async def search_tv(
        self,
        title: str,
        season: int | None = None,
        episode: int | None = None,
        tmdb_id: int | None = None,
        tvdb_id: int | None = None,
    ) -> list[ReleaseCandidate]:
        """Search releases for a TV series, season pack, or single episode."""


class TorznabIndexer(IndexerProvider):
    """Standard Torznab XML client compatible with Prowlarr/{id}/api and Jackett endpoints."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        *,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self._client = client
        self.timeout_seconds = timeout_seconds

    def _endpoint_url(self) -> str:
        if not self.base_url:
            raise IndexerError("Indexer URL is not configured")
        if self.base_url.endswith("/api"):
            return self.base_url
        return f"{self.base_url}/api"

    async def _query_xml(self, params: dict[str, str | int]) -> ET.Element:
        endpoint = self._endpoint_url()
        query_params = dict(params)
        if self.api_key:
            query_params["apikey"] = self.api_key

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self.timeout_seconds)
        url = endpoint if self._client is None or not str(self._client.base_url) else endpoint
        try:
            resp = await client.get(url, params=query_params)
            if resp.status_code in (401, 403):
                raise IndexerError(f"Torznab authentication failed (HTTP {resp.status_code})")
            if resp.status_code >= 400:
                raise IndexerError(f"Torznab HTTP {resp.status_code} from {endpoint}")
            return self._parse_xml_root(resp.text, endpoint)
        except httpx.RequestError as exc:
            raise IndexerError(f"Torznab network error: {exc}") from exc
        finally:
            if owns_client:
                await client.aclose()

    @staticmethod
    def _parse_xml_root(xml_text: str, endpoint: str) -> ET.Element:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as exc:
            snippet = xml_text.lstrip()[:80].lower()
            if snippet.startswith(("<html", "<!doctype", "{", "[")):
                raise IndexerError(
                    f"Expected Torznab XML from {endpoint}, but received HTML/JSON. "
                    "For Prowlarr all-indexers search, set Indexer Provider to 'prowlarr' "
                    "with the base URL (e.g. http://host.docker.internal:9696), or use "
                    "/{indexerId}/api for a single Torznab feed."
                ) from exc
            raise IndexerError(f"Invalid Torznab XML response: {exc}") from exc

        root_local = root.tag.split("}")[-1].lower()
        if root_local == "error":
            code = root.attrib.get("code", "")
            desc = root.attrib.get("description", "Unknown Torznab error")
            raise TorznabApiError(code, desc)
        if root_local == "html":
            raise IndexerError(
                f"Expected Torznab XML from {endpoint}, but received HTML. "
                "For Prowlarr all-indexers search, set Indexer Provider to 'prowlarr' "
                "with the base URL (e.g. http://host.docker.internal:9696), or use "
                "/{indexerId}/api for a single Torznab feed."
            )

        return root

    def _parse_torznab_xml(self, xml_text: str) -> list[ReleaseCandidate]:
        root = self._parse_xml_root(xml_text, self._endpoint_url())
        return self._items_from_root(root)

    @staticmethod
    def _items_from_root(root: ET.Element) -> list[ReleaseCandidate]:
        candidates: list[ReleaseCandidate] = []
        for item in root.findall("./channel/item"):
            title_el = item.find("title")
            if title_el is None or not (title_el.text or "").strip():
                continue
            title = (title_el.text or "").strip()

            attrs: dict[str, str] = {}
            for child in item:
                local_name = child.tag.split("}")[-1].lower()
                if local_name == "attr":
                    name = child.attrib.get("name", "").lower()
                    val = child.attrib.get("value", "")
                    if name:
                        attrs[name] = val

            enclosure = item.find("enclosure")
            link_el = item.find("link")
            download_uri = (
                attrs.get("magneturl")
                or (enclosure.attrib.get("url") if enclosure is not None else None)
                or (link_el.text.strip() if link_el is not None and link_el.text else "")
            )
            if not download_uri:
                continue

            size_raw = attrs.get("size") or (
                enclosure.attrib.get("length") if enclosure is not None else "0"
            )
            try:
                size_bytes = int(size_raw or 0)
            except ValueError:
                size_bytes = 0

            try:
                seeders = int(attrs.get("seeders") or 0)
            except ValueError:
                seeders = 0

            info_hash = (attrs.get("infohash") or "").strip().lower() or None
            candidates.append(
                ReleaseCandidate(
                    title=title,
                    download_uri=download_uri,
                    indexer="torznab",
                    size_bytes=size_bytes,
                    seeders=seeders,
                    quality=extract_quality(title),
                    info_hash=info_hash,
                )
            )
        return candidates

    async def _query(self, params: dict[str, str | int]) -> list[ReleaseCandidate]:
        root = await self._query_xml(params)
        return self._items_from_root(root)

    async def _query_allowing_unsupported(
        self, params: dict[str, str | int]
    ) -> list[ReleaseCandidate]:
        try:
            return await self._query(params)
        except TorznabApiError as exc:
            if exc.code in _TORZNAB_UNSUPPORTED_CODES:
                return []
            raise

    async def ping(self) -> dict[str, Any]:
        endpoint = self._endpoint_url()
        root = await self._query_xml({"t": "caps"})
        return {
            "ok": True,
            "provider": "torznab",
            "endpoint": endpoint,
            "root_tag": root.tag.split("}")[-1],
        }

    async def search_movie(
        self,
        title: str,
        year: int | None = None,
        tmdb_id: int | None = None,
        imdb_id: str | None = None,
    ) -> list[ReleaseCandidate]:
        q = f"{title} {year}" if year else title
        results = await self._query_allowing_unsupported({"t": "movie", "q": q})
        if not results and imdb_id:
            results = await self._query_allowing_unsupported(
                {"t": "movie", "imdbid": imdb_id.lstrip("t")}
            )
        if not results:
            results = await self._query_allowing_unsupported(
                {"t": "search", "q": q, "cat": "2000"}
            )
        if not results:
            results = await self._query_allowing_unsupported({"t": "search", "q": q})
        return results

    async def search_tv(
        self,
        title: str,
        season: int | None = None,
        episode: int | None = None,
        tmdb_id: int | None = None,
        tvdb_id: int | None = None,
    ) -> list[ReleaseCandidate]:
        params: dict[str, str | int] = {"t": "tvsearch", "q": title}
        if season is not None:
            params["season"] = season
        if episode is not None:
            params["ep"] = episode
        results = await self._query_allowing_unsupported(params)
        if not results:
            if season is not None and episode is not None:
                fallback_q = f"{title} S{season:02d}E{episode:02d}"
            elif season is not None:
                fallback_q = f"{title} S{season:02d}"
            else:
                fallback_q = title
            results = await self._query_allowing_unsupported(
                {"t": "search", "q": fallback_q, "cat": "5000"}
            )
            if not results:
                results = await self._query_allowing_unsupported(
                    {"t": "search", "q": fallback_q}
                )
        return results


class ProwlarrIndexer(IndexerProvider):
    """Native Prowlarr v1 REST API client searching across all enabled indexers."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        *,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 20.0,
    ) -> None:
        raw = base_url.strip().rstrip("/")
        # Normalize accidental Torznab suffixes like /1/api or /api/v1
        self.base_url = re.sub(r"/(?:\d+/)?api(?:/v1)?$", "", raw)
        self.api_key = api_key.strip()
        self._client = client
        self.timeout_seconds = timeout_seconds

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        return headers

    def _url(self, path: str) -> str:
        if not self.base_url:
            raise IndexerError("Prowlarr URL is not configured")
        if self._client is not None and str(self._client.base_url):
            return path
        return f"{self.base_url}{path}"

    async def _get_json(
        self, path: str, params: list[tuple[str, str | int]] | None = None
    ) -> Any:
        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self.timeout_seconds)
        try:
            resp = await client.get(
                self._url(path),
                headers=self._headers(),
                params=params,
            )
        except httpx.RequestError as exc:
            raise IndexerError(f"Prowlarr connection error: {exc}") from exc
        finally:
            if owns_client:
                await client.aclose()

        if resp.status_code in (401, 403):
            raise IndexerError("Prowlarr authentication failed; verify Indexer API Key")
        if resp.status_code >= 400:
            raise IndexerError(f"Prowlarr HTTP {resp.status_code} on {path}")
        try:
            return resp.json()
        except ValueError as exc:
            raise IndexerError(f"Invalid JSON from Prowlarr {path}: {exc}") from exc

    async def ping(self) -> dict[str, Any]:
        status_data = await self._get_json("/api/v1/system/status")
        indexers_data = await self._get_json("/api/v1/indexer")
        indexers = indexers_data if isinstance(indexers_data, list) else []
        enabled = sum(1 for idx in indexers if isinstance(idx, dict) and idx.get("enable"))
        return {
            "ok": True,
            "provider": "prowlarr",
            "version": (status_data or {}).get("version") if isinstance(status_data, dict) else None,
            "enabled_indexers": enabled,
            "total_indexers": len(indexers),
        }

    async def _search(
        self, query: str, categories: list[int] | None = None
    ) -> list[ReleaseCandidate]:
        params: list[tuple[str, str | int]] = [("query", query), ("type", "search")]
        if categories:
            for cat in categories:
                params.append(("categories", cat))

        payload = await self._get_json("/api/v1/search", params=params)
        items = payload if isinstance(payload, list) else []

        if not items and categories:
            payload = await self._get_json(
                "/api/v1/search",
                params=[("query", query), ("type", "search")],
            )
            items = payload if isinstance(payload, list) else []

        candidates: list[ReleaseCandidate] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            protocol = str(item.get("protocol") or "").lower()
            if protocol == "usenet":
                continue
            title = str(item.get("title") or "").strip()
            download_uri = str(
                item.get("magnetUrl") or item.get("downloadUrl") or ""
            ).strip()
            if not title or not download_uri:
                continue

            info_hash = str(item.get("infoHash") or "").strip().lower() or None
            candidates.append(
                ReleaseCandidate(
                    title=title,
                    download_uri=download_uri,
                    indexer=str(item.get("indexer") or "prowlarr"),
                    size_bytes=int(item.get("size") or 0),
                    seeders=int(item.get("seeders") or 0),
                    quality=extract_quality(title),
                    info_hash=info_hash,
                )
            )
        return candidates

    async def search_movie(
        self,
        title: str,
        year: int | None = None,
        tmdb_id: int | None = None,
        imdb_id: str | None = None,
    ) -> list[ReleaseCandidate]:
        q = f"{title} {year}" if year else title
        results = await self._search(q, categories=[2000])
        if not results and year:
            results = await self._search(title, categories=[2000])
        return results

    async def search_tv(
        self,
        title: str,
        season: int | None = None,
        episode: int | None = None,
        tmdb_id: int | None = None,
        tvdb_id: int | None = None,
    ) -> list[ReleaseCandidate]:
        if season is not None and episode is not None:
            q = f"{title} S{season:02d}E{episode:02d}"
        elif season is not None:
            q = f"{title} S{season:02d}"
        else:
            q = title
        return await self._search(q, categories=[5000])


class MockIndexer(IndexerProvider):
    """Deterministic mock release provider returning valid magnet candidates."""

    async def ping(self) -> dict[str, Any]:
        return {"ok": True, "provider": "mock"}

    @staticmethod
    def _make_magnet(release_title: str) -> tuple[str, str]:
        info_hash = hashlib.sha1(release_title.encode("utf-8")).hexdigest().lower()
        magnet = f"magnet:?xt=urn:btih:{info_hash}&dn={quote(release_title)}"
        return info_hash, magnet

    async def search_movie(
        self,
        title: str,
        year: int | None = None,
        tmdb_id: int | None = None,
        imdb_id: str | None = None,
    ) -> list[ReleaseCandidate]:
        clean = re.sub(r"[^A-Za-z0-9]+", ".", title).strip(".")
        yr = str(year or 2024)
        specs = [
            (f"{clean}.{yr}.2160p.UHD.BluRay.x265-MOCK", "2160p", 18_500_000_000, 42),
            (f"{clean}.{yr}.1080p.WEB-DL.DDP5.1.H264-MOCK", "1080p", 5_400_000_000, 128),
            (f"{clean}.{yr}.720p.BluRay.x264-MOCK", "720p", 2_200_000_000, 35),
        ]
        results: list[ReleaseCandidate] = []
        for rel_title, qual, size_b, seeders in specs:
            info_hash, magnet = self._make_magnet(rel_title)
            results.append(
                ReleaseCandidate(
                    title=rel_title,
                    download_uri=magnet,
                    indexer="mock",
                    size_bytes=size_b,
                    seeders=seeders,
                    quality=qual,
                    info_hash=info_hash,
                )
            )
        return results

    async def search_tv(
        self,
        title: str,
        season: int | None = None,
        episode: int | None = None,
        tmdb_id: int | None = None,
        tvdb_id: int | None = None,
    ) -> list[ReleaseCandidate]:
        clean = re.sub(r"[^A-Za-z0-9]+", ".", title).strip(".")
        s_num = 1 if season is None else season
        tag = f"S{s_num:02d}E{episode:02d}" if episode is not None else f"S{s_num:02d}"
        specs = [
            (f"{clean}.{tag}.2160p.WEB-DL.H265-MOCK", "2160p", 4_800_000_000, 29),
            (f"{clean}.{tag}.1080p.WEB-DL.DDP5.1.H264-MOCK", "1080p", 1_900_000_000, 94),
            (f"{clean}.{tag}.720p.HDTV.x264-MOCK", "720p", 850_000_000, 22),
        ]
        results: list[ReleaseCandidate] = []
        for rel_title, qual, size_b, seeders in specs:
            info_hash, magnet = self._make_magnet(rel_title)
            results.append(
                ReleaseCandidate(
                    title=rel_title,
                    download_uri=magnet,
                    indexer="mock",
                    size_bytes=size_b,
                    seeders=seeders,
                    quality=qual,
                    info_hash=info_hash,
                )
            )
        return results


class ReleaseRanker:
    """Filters unusable releases and ranks candidates against quality preferences."""

    _QUALITY_RANK = {"2160p": 40, "1080p": 30, "720p": 20, "480p": 10}

    @classmethod
    def rank(
        cls,
        candidates: list[ReleaseCandidate],
        *,
        preferred_quality: str = "1080p",
        min_seeders: int = 1,
        max_size_gb: float = 0.0,
        reject_remux: bool = False,
        prefer_x265: bool = False,
    ) -> list[ReleaseCandidate]:
        pref = preferred_quality.lower().strip()
        max_size_bytes = int(max_size_gb * (1024**3)) if max_size_gb > 0 else 0
        filtered: list[ReleaseCandidate] = []
        for cand in candidates:
            if cand.seeders < min_seeders:
                continue
            if _CAM_TAGS_RE.search(cand.title):
                continue
            if reject_remux and _REMUX_TAGS_RE.search(cand.title):
                continue
            if max_size_bytes > 0 and cand.size_bytes > max_size_bytes:
                continue

            score = 0.0
            qual = cand.quality.lower()
            if pref == "any":
                score += float(cls._QUALITY_RANK.get(qual, 15)) * 10.0
            elif qual == pref:
                score += 1000.0
            else:
                # Prefer closer fallback quality without exceeding heavily
                pref_rank = cls._QUALITY_RANK.get(pref, 30)
                cand_rank = cls._QUALITY_RANK.get(qual, 20)
                score += max(0.0, 400.0 - abs(pref_rank - cand_rank) * 15.0)

            upper = cand.title.upper()
            if "REMUX" in upper:
                score += 45.0
            elif "BLURAY" in upper:
                score += 35.0
            elif "WEB-DL" in upper or "WEBDL" in upper:
                score += 30.0
            elif "WEBRIP" in upper:
                score += 20.0
            elif "HDTV" in upper:
                score += 10.0

            if prefer_x265 and _X265_TAGS_RE.search(cand.title):
                score += 60.0

            score += min(cand.seeders, 500) * 0.1
            scored = cand.model_copy(update={"score": round(score, 2)})
            filtered.append(scored)

        if prefer_x265:
            filtered.sort(
                key=lambda c: (c.score, c.seeders, -(c.size_bytes or 2**62)),
                reverse=True,
            )
        else:
            filtered.sort(key=lambda c: (c.score, c.seeders, c.size_bytes), reverse=True)
        return filtered
