"""Metadata providers (TMDB with TTL caching + rate-limit backoff, and Mock provider)."""

from __future__ import annotations

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx

from mediahub.models.schemas import (
    EpisodeSummary,
    MediaDetails,
    MediaSearchResult,
    MediaType,
    SeasonSummary,
)

if TYPE_CHECKING:
    from mediahub.db.repository import MediaRepository

logger = logging.getLogger(__name__)


class MetadataError(Exception):
    """Base exception for metadata provider failures."""


class MetadataNotConfiguredError(MetadataError):
    """Raised when metadata provider credentials are missing."""


class MetadataRateLimitError(MetadataError):
    """Raised when upstream metadata API rate-limit persists after retries."""


class MetadataProvider(ABC):
    """Abstract interface for movie & TV discovery metadata providers."""

    @abstractmethod
    async def search(
        self, query: str, media_type: str = "multi", page: int = 1
    ) -> list[MediaSearchResult]:
        """Search for movies or TV shows."""

    @abstractmethod
    async def trending(
        self, media_type: str = "all", page: int = 1
    ) -> list[MediaSearchResult]:
        """Fetch trending movies or TV shows."""

    @abstractmethod
    async def popular(
        self, media_type: str = "movie", page: int = 1
    ) -> list[MediaSearchResult]:
        """Fetch popular movies or TV shows."""

    @abstractmethod
    async def top_rated(
        self, media_type: str = "movie", page: int = 1
    ) -> list[MediaSearchResult]:
        """Fetch top-rated movies or TV shows."""

    @abstractmethod
    async def upcoming(self, page: int = 1) -> list[MediaSearchResult]:
        """Fetch upcoming movies."""

    @abstractmethod
    async def get_details(self, media_type: MediaType, tmdb_id: int) -> MediaDetails:
        """Fetch detailed metadata (including seasons for TV)."""

    @abstractmethod
    async def get_season_episodes(
        self, tmdb_id: int, season_number: int
    ) -> list[EpisodeSummary]:
        """Fetch episode metadata for a TV show season."""


def _parse_year(date_str: str | None) -> int | None:
    if not date_str or len(date_str) < 4:
        return None
    try:
        return int(date_str[:4])
    except ValueError:
        return None


class TMDBClient(MetadataProvider):
    """Async TMDB v3/v4 client with two-tier TTL caching and 429 Retry-After backoff."""

    BASE_URL = "https://api.themoviedb.org/3"

    def __init__(
        self,
        api_key: str,
        *,
        repository: MediaRepository | None = None,
        cache_ttl: int = 1800,
        details_cache_ttl: int = 21600,
        client: httpx.AsyncClient | None = None,
        max_retries: int = 3,
        max_backoff: float = 10.0,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        mem_cache_max_entries: int = 500,
    ) -> None:
        self.api_key = api_key.strip()
        self.repository = repository
        self.cache_ttl = cache_ttl
        self.details_cache_ttl = details_cache_ttl
        self._client = client
        self.max_retries = max_retries
        self.max_backoff = max_backoff
        self._sleep = sleep_fn
        self._mem_cache: dict[str, tuple[float, Any]] = {}
        self._mem_cache_max_entries = mem_cache_max_entries

    def _get_cached(self, cache_key: str) -> Any | None:
        now = time.monotonic()
        entry = self._mem_cache.get(cache_key)
        if entry is not None:
            expires_at, payload = entry
            if now < expires_at:
                return payload
            self._mem_cache.pop(cache_key, None)

        if self.repository is not None:
            db_payload = self.repository.get_cache(cache_key)
            if db_payload is not None:
                self._mem_put(cache_key, now + min(self.cache_ttl, 300), db_payload)
                return db_payload
        return None

    def _mem_put(self, cache_key: str, expires_at: float, payload: Any) -> None:
        """Store in the in-memory cache, bounded so one-off searches cannot grow it forever."""
        cache = self._mem_cache
        cache.pop(cache_key, None)  # re-insert at the end (newest)
        if len(cache) >= self._mem_cache_max_entries:
            now = time.monotonic()
            for key in [k for k, (exp, _) in cache.items() if exp <= now]:
                del cache[key]
            # Still full: evict the oldest insertions (dicts keep insertion order)
            while len(cache) >= self._mem_cache_max_entries:
                del cache[next(iter(cache))]
        cache[cache_key] = (expires_at, payload)

    def _set_cached(self, cache_key: str, payload: Any, ttl_seconds: int) -> None:
        self._mem_put(cache_key, time.monotonic() + ttl_seconds, payload)
        if self.repository is not None:
            self.repository.set_cache(cache_key, payload, ttl_seconds)

    async def _request_json(
        self, path: str, params: dict[str, Any] | None = None, *, ttl_seconds: int
    ) -> dict[str, Any]:
        if not self.api_key:
            raise MetadataNotConfiguredError(
                "TMDB API key is not configured. Set TMDB_API_KEY or switch METADATA_PROVIDER=mock."
            )

        query_params = dict(params or {})
        cache_items = "&".join(f"{k}={query_params[k]}" for k in sorted(query_params))
        cache_key = f"tmdb:{path}?{cache_items}"
        cached = self._get_cached(cache_key)
        if isinstance(cached, dict):
            return cached

        headers: dict[str, str] = {"Accept": "application/json"}
        if len(self.api_key) > 40 or "." in self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        else:
            query_params["api_key"] = self.api_key

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(base_url=self.BASE_URL, timeout=15.0)
        url = path if self._client is None else f"{self.BASE_URL}{path}"
        if self._client is not None and str(self._client.base_url):
            url = path

        try:
            for attempt in range(self.max_retries + 1):
                try:
                    resp = await client.get(url, params=query_params, headers=headers)
                except httpx.RequestError as exc:
                    if attempt >= self.max_retries:
                        raise MetadataError(f"TMDB network error: {exc}") from exc
                    await self._sleep(min(0.5 * (2**attempt), self.max_backoff))
                    continue

                if resp.status_code == 429:
                    if attempt >= self.max_retries:
                        raise MetadataRateLimitError("TMDB rate limit exceeded after retries")
                    retry_after_raw = resp.headers.get("Retry-After", "1")
                    try:
                        delay = float(retry_after_raw)
                    except ValueError:
                        delay = 1.0
                    delay = max(0.0, min(delay, self.max_backoff))
                    logger.warning(
                        "TMDB rate limit hit, backing off",
                        extra={"path": path, "delay_seconds": delay, "attempt": attempt + 1},
                    )
                    await self._sleep(delay)
                    continue

                if resp.status_code in (401, 403):
                    raise MetadataError("TMDB authentication failed; verify TMDB_API_KEY")
                if resp.status_code >= 400:
                    raise MetadataError(f"TMDB HTTP {resp.status_code} for {path}")

                data = resp.json()
                self._set_cached(cache_key, data, ttl_seconds)
                return data
        finally:
            if owns_client:
                await client.aclose()

        raise MetadataError("Unexpected TMDB request termination")

    def _to_search_result(
        self, raw: dict[str, Any], forced_type: MediaType | None = None
    ) -> MediaSearchResult | None:
        mtype = forced_type or raw.get("media_type")
        if mtype not in ("movie", "tv"):
            return None
        title = raw.get("title") if mtype == "movie" else raw.get("name")
        if not title:
            return None
        date_val = raw.get("release_date") if mtype == "movie" else raw.get("first_air_date")
        return MediaSearchResult(
            media_type=mtype,
            tmdb_id=int(raw["id"]),
            title=str(title),
            year=_parse_year(date_val),
            overview=str(raw.get("overview") or ""),
            poster_path=raw.get("poster_path"),
            backdrop_path=raw.get("backdrop_path"),
            vote_average=float(raw.get("vote_average") or 0.0),
        )

    async def _fetch_list(
        self,
        path: str,
        params: dict[str, Any],
        *,
        forced_type: MediaType | None,
    ) -> list[MediaSearchResult]:
        data = await self._request_json(path, params, ttl_seconds=self.cache_ttl)
        results: list[MediaSearchResult] = []
        for item in data.get("results", []):
            parsed = self._to_search_result(item, forced_type=forced_type)
            if parsed is not None:
                results.append(parsed)
        return results

    async def search(
        self, query: str, media_type: str = "multi", page: int = 1
    ) -> list[MediaSearchResult]:
        if not query.strip():
            return []
        endpoint = {
            "movie": "/search/movie",
            "tv": "/search/tv",
            "multi": "/search/multi",
        }.get(media_type, "/search/multi")
        forced: MediaType | None = media_type if media_type in ("movie", "tv") else None  # type: ignore[assignment]
        return await self._fetch_list(
            endpoint,
            {"query": query.strip(), "page": page, "include_adult": "false"},
            forced_type=forced,
        )

    async def trending(
        self, media_type: str = "all", page: int = 1
    ) -> list[MediaSearchResult]:
        target = media_type if media_type in ("all", "movie", "tv") else "all"
        forced: MediaType | None = target if target in ("movie", "tv") else None  # type: ignore[assignment]
        return await self._fetch_list(
            f"/trending/{target}/week",
            {"page": page},
            forced_type=forced,
        )

    async def popular(
        self, media_type: str = "movie", page: int = 1
    ) -> list[MediaSearchResult]:
        target: MediaType = "tv" if media_type == "tv" else "movie"
        return await self._fetch_list(
            f"/{target}/popular",
            {"page": page},
            forced_type=target,
        )

    async def top_rated(
        self, media_type: str = "movie", page: int = 1
    ) -> list[MediaSearchResult]:
        target: MediaType = "tv" if media_type == "tv" else "movie"
        return await self._fetch_list(
            f"/{target}/top_rated",
            {"page": page},
            forced_type=target,
        )

    async def upcoming(self, page: int = 1) -> list[MediaSearchResult]:
        return await self._fetch_list(
            "/movie/upcoming",
            {"page": page},
            forced_type="movie",
        )

    async def get_details(self, media_type: MediaType, tmdb_id: int) -> MediaDetails:
        data = await self._request_json(
            f"/{media_type}/{tmdb_id}",
            {"append_to_response": "external_ids,credits"},
            ttl_seconds=self.details_cache_ttl,
        )
        ext_ids = data.get("external_ids") or {}
        credits = data.get("credits") or {}
        title = data.get("title") if media_type == "movie" else data.get("name")
        date_val = data.get("release_date") if media_type == "movie" else data.get("first_air_date")

        runtime_minutes: int | None = None
        if media_type == "movie":
            raw_rt = data.get("runtime")
            if isinstance(raw_rt, int) and raw_rt > 0:
                runtime_minutes = raw_rt
        else:
            raw_ep_rts = data.get("episode_run_time") or []
            if isinstance(raw_ep_rts, list):
                for rt in raw_ep_rts:
                    if isinstance(rt, int) and rt > 0:
                        runtime_minutes = rt
                        break

        cast = [
            str(person["name"])
            for person in (credits.get("cast") or [])
            if isinstance(person, dict) and person.get("name")
        ][:6]

        if media_type == "movie":
            leaders = [
                str(person["name"])
                for person in (credits.get("crew") or [])
                if isinstance(person, dict)
                and person.get("job") == "Director"
                and person.get("name")
            ][:3]
        else:
            leaders = [
                str(person["name"])
                for person in (data.get("created_by") or [])
                if isinstance(person, dict) and person.get("name")
            ][:3]

        seasons: list[SeasonSummary] = []
        if media_type == "tv":
            for s in data.get("seasons", []):
                seasons.append(
                    SeasonSummary(
                        season_number=int(s.get("season_number", 0)),
                        name=str(s.get("name") or f"Season {s.get('season_number', 0)}"),
                        episode_count=int(s.get("episode_count") or 0),
                        air_date=s.get("air_date"),
                        overview=str(s.get("overview") or ""),
                        poster_path=s.get("poster_path"),
                    )
                )

        tvdb_raw = ext_ids.get("tvdb_id")
        return MediaDetails(
            media_type=media_type,
            tmdb_id=int(data.get("id", tmdb_id)),
            imdb_id=ext_ids.get("imdb_id") or data.get("imdb_id"),
            tvdb_id=int(tvdb_raw) if tvdb_raw else None,
            title=str(title or f"TMDB {tmdb_id}"),
            year=_parse_year(date_val),
            overview=str(data.get("overview") or ""),
            poster_path=data.get("poster_path"),
            backdrop_path=data.get("backdrop_path"),
            vote_average=float(data.get("vote_average") or 0.0),
            status=str(data.get("status") or ""),
            tagline=str(data.get("tagline") or ""),
            release_date=str(date_val) if date_val else None,
            runtime_minutes=runtime_minutes,
            director_or_creator=", ".join(leaders),
            cast=cast,
            genres=[str(g.get("name")) for g in data.get("genres", []) if g.get("name")],
            seasons=seasons,
        )

    async def get_season_episodes(
        self, tmdb_id: int, season_number: int
    ) -> list[EpisodeSummary]:
        data = await self._request_json(
            f"/tv/{tmdb_id}/season/{season_number}",
            ttl_seconds=self.details_cache_ttl,
        )
        episodes: list[EpisodeSummary] = []
        for ep in data.get("episodes", []):
            episodes.append(
                EpisodeSummary(
                    season_number=int(ep.get("season_number", season_number)),
                    episode_number=int(ep.get("episode_number", 1)),
                    title=str(ep.get("name") or ""),
                    air_date=ep.get("air_date"),
                    overview=str(ep.get("overview") or ""),
                )
            )
        return episodes


class MockMetadataProvider(MetadataProvider):
    """Deterministic built-in catalog for offline testing and zero-config demos."""

    _CATALOG: list[dict[str, Any]] = [
        {
            "media_type": "movie",
            "tmdb_id": 693134,
            "imdb_id": "tt15239678",
            "title": "Dune: Part Two",
            "poster_path": "/1pdfLvkbY9ohJlCjQH2CZjjYVvJ.jpg",
            "year": 2024,
            "release_date": "2024-02-27",
            "runtime_minutes": 166,
            "tagline": "Long live the fighters.",
            "director_or_creator": "Denis Villeneuve",
            "cast": ["Timothée Chalamet", "Zendaya", "Rebecca Ferguson", "Javier Bardem"],
            "overview": "Paul Atreides unites with Chani and the Fremen while seeking revenge against the conspirators who destroyed his family.",
            "vote_average": 8.2,
            "genres": ["Science Fiction", "Adventure"],
        },
        {
            "media_type": "movie",
            "tmdb_id": 27205,
            "imdb_id": "tt1375666",
            "title": "Inception",
            "poster_path": "/9gk7adHYeDvHkCSEqAvQNLV5Uge.jpg",
            "year": 2010,
            "release_date": "2010-07-15",
            "runtime_minutes": 148,
            "tagline": "Your mind is the scene of the crime.",
            "director_or_creator": "Christopher Nolan",
            "cast": ["Leonardo DiCaprio", "Joseph Gordon-Levitt", "Elliot Page", "Tom Hardy"],
            "overview": "A skilled thief who steals corporate secrets through dream-sharing technology is given the inverse task of planting an idea.",
            "vote_average": 8.4,
            "genres": ["Action", "Science Fiction"],
        },
        {
            "media_type": "movie",
            "tmdb_id": 157336,
            "imdb_id": "tt0816692",
            "title": "Interstellar",
            "poster_path": "/gEU2QniE6E77NI6lCU6MxlNBvIx.jpg",
            "year": 2014,
            "release_date": "2014-11-05",
            "runtime_minutes": 169,
            "tagline": "Mankind was born on Earth. It was never meant to die here.",
            "director_or_creator": "Christopher Nolan",
            "cast": ["Matthew McConaughey", "Anne Hathaway", "Jessica Chastain"],
            "overview": "A team of explorers travel through a wormhole in space in an attempt to ensure humanity's survival.",
            "vote_average": 8.4,
            "genres": ["Adventure", "Drama", "Science Fiction"],
        },
        {
            "media_type": "movie",
            "tmdb_id": 335984,
            "imdb_id": "tt1856101",
            "title": "Blade Runner 2049",
            "poster_path": "/gajva2L0rPYkEWjzgFlBXCAVBE5.jpg",
            "year": 2017,
            "release_date": "2017-10-04",
            "runtime_minutes": 164,
            "tagline": "The key to the future is finally unearthed.",
            "director_or_creator": "Denis Villeneuve",
            "cast": ["Ryan Gosling", "Harrison Ford", "Ana de Armas"],
            "overview": "Young Blade Runner K's discovery of a long-buried secret leads him to track down former Blade Runner Rick Deckard.",
            "vote_average": 7.6,
            "genres": ["Science Fiction", "Drama"],
        },
        {
            "media_type": "tv",
            "tmdb_id": 95396,
            "imdb_id": "tt11280740",
            "tvdb_id": 371980,
            "title": "Severance",
            "poster_path": "/pPHpeI2X1qEd1CS1SeyrdhZ4qnT.jpg",
            "year": 2022,
            "release_date": "2022-02-18",
            "runtime_minutes": 55,
            "tagline": "We are here because we are not all there.",
            "director_or_creator": "Dan Erickson",
            "cast": ["Adam Scott", "Zach Cherry", "Britt Lower", "John Turturro"],
            "overview": "Mark leads a team of office workers whose memories have been surgically divided between their work and personal lives.",
            "vote_average": 8.4,
            "genres": ["Drama", "Mystery", "Sci-Fi & Fantasy"],
            "seasons": {
                1: [
                    (1, "Good News About Hell", "2022-02-18"),
                    (2, "Half Loop", "2022-02-18"),
                    (3, "In Perpetuity", "2022-02-25"),
                ],
                2: [
                    (1, "Hello, Ms. Cobel", "2025-01-17"),
                    (2, "Goodbye, Mrs. Selvig", "2025-01-24"),
                ],
            },
        },
        {
            "media_type": "tv",
            "tmdb_id": 83867,
            "imdb_id": "tt9253284",
            "tvdb_id": 362472,
            "title": "Andor",
            "poster_path": "/59SVNwLfoMnZPPB6ukW6dlPxAdI.jpg",
            "year": 2022,
            "overview": "In an era filled with danger, deception and intrigue, Cassian Andor embarks on a path that is destined to turn him into a rebel hero.",
            "vote_average": 8.2,
            "genres": ["Sci-Fi & Fantasy", "Action & Adventure"],
            "seasons": {
                1: [
                    (1, "Kassa", "2022-09-21"),
                    (2, "That Would Be Me", "2022-09-21"),
                    (3, "Reckoning", "2022-09-21"),
                ],
            },
        },
        {
            "media_type": "tv",
            "tmdb_id": 100088,
            "imdb_id": "tt3581920",
            "tvdb_id": 392256,
            "title": "The Last of Us",
            "poster_path": "/uKvVjHNqB5VmOrdxqAt2F7J78ED.jpg",
            "year": 2023,
            "overview": "Twenty years after modern civilization has been destroyed, Joel is hired to smuggle Ellie out of an oppressive quarantine zone.",
            "vote_average": 8.6,
            "genres": ["Drama", "Sci-Fi & Fantasy"],
            "seasons": {
                1: [
                    (1, "When You're Lost in the Darkness", "2023-01-15"),
                    (2, "Infected", "2023-01-22"),
                ],
            },
        },
    ]

    def _to_result(self, row: dict[str, Any]) -> MediaSearchResult:
        return MediaSearchResult(
            media_type=row["media_type"],
            tmdb_id=row["tmdb_id"],
            title=row["title"],
            year=row.get("year"),
            overview=row.get("overview", ""),
            poster_path=row.get("poster_path"),
            vote_average=float(row.get("vote_average", 0.0)),
        )

    async def search(
        self, query: str, media_type: str = "multi", page: int = 1
    ) -> list[MediaSearchResult]:
        if page > 1:
            return []
        q = query.strip().lower()
        if not q:
            return []
        results = []
        for row in self._CATALOG:
            if media_type in ("movie", "tv") and row["media_type"] != media_type:
                continue
            if q in row["title"].lower() or q in row.get("overview", "").lower():
                results.append(self._to_result(row))
        return results

    async def trending(
        self, media_type: str = "all", page: int = 1
    ) -> list[MediaSearchResult]:
        if page > 1:
            return []
        results = []
        for row in self._CATALOG:
            if media_type in ("movie", "tv") and row["media_type"] != media_type:
                continue
            results.append(self._to_result(row))
        return results

    async def popular(
        self, media_type: str = "movie", page: int = 1
    ) -> list[MediaSearchResult]:
        if page > 1:
            return []
        target = "tv" if media_type == "tv" else "movie"
        return [self._to_result(row) for row in self._CATALOG if row["media_type"] == target]

    async def top_rated(
        self, media_type: str = "movie", page: int = 1
    ) -> list[MediaSearchResult]:
        if page > 1:
            return []
        target = "tv" if media_type == "tv" else "movie"
        rows = [row for row in self._CATALOG if row["media_type"] == target]
        rows.sort(key=lambda r: float(r.get("vote_average", 0.0)), reverse=True)
        return [self._to_result(row) for row in rows]

    async def upcoming(self, page: int = 1) -> list[MediaSearchResult]:
        if page > 1:
            return []
        rows = [row for row in self._CATALOG if row["media_type"] == "movie"]
        rows.sort(key=lambda r: int(r.get("year") or 0), reverse=True)
        return [self._to_result(row) for row in rows]

    async def get_details(self, media_type: MediaType, tmdb_id: int) -> MediaDetails:
        for row in self._CATALOG:
            if row["media_type"] == media_type and row["tmdb_id"] == tmdb_id:
                seasons: list[SeasonSummary] = []
                for s_num, eps in sorted((row.get("seasons") or {}).items()):
                    seasons.append(
                        SeasonSummary(
                            season_number=int(s_num),
                            name=f"Season {s_num}",
                            episode_count=len(eps),
                            air_date=eps[0][2] if eps else None,
                        )
                    )
                return MediaDetails(
                    media_type=media_type,
                    tmdb_id=tmdb_id,
                    imdb_id=row.get("imdb_id"),
                    tvdb_id=row.get("tvdb_id"),
                    title=row["title"],
                    year=row.get("year"),
                    overview=row.get("overview", ""),
                    poster_path=row.get("poster_path"),
                    vote_average=float(row.get("vote_average", 0.0)),
                    status="Released" if media_type == "movie" else "Returning Series",
                    tagline=str(row.get("tagline") or ""),
                    release_date=row.get("release_date"),
                    runtime_minutes=row.get("runtime_minutes"),
                    director_or_creator=str(row.get("director_or_creator") or ""),
                    cast=list(row.get("cast", [])),
                    genres=list(row.get("genres", [])),
                    seasons=seasons,
                )
        raise MetadataError(f"{media_type} {tmdb_id} not found in mock metadata catalog")

    async def get_season_episodes(
        self, tmdb_id: int, season_number: int
    ) -> list[EpisodeSummary]:
        for row in self._CATALOG:
            if row["media_type"] == "tv" and row["tmdb_id"] == tmdb_id:
                eps = (row.get("seasons") or {}).get(season_number, [])
                return [
                    EpisodeSummary(
                        season_number=season_number,
                        episode_number=int(ep_num),
                        title=ep_title,
                        air_date=air_date,
                    )
                    for ep_num, ep_title, air_date in eps
                ]
        return []
