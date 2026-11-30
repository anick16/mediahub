"""Core orchestration connecting Discovery, Requests, Indexers, qBittorrent, Importer, and Jellyfin."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from mediahub.config import RuntimeConfigManager, Settings
from mediahub.db.repository import MediaRepository
from mediahub.integrations.jellyfin import JellyfinClient, JellyfinError
from mediahub.integrations.qbittorrent import (
    QBittorrentClient,
    QBittorrentError,
    extract_magnet_hash,
    extract_torrent_infohash,
    normalize_qbit_state,
)
from mediahub.models.schemas import (
    AvailabilityStatus,
    CreateRequestPayload,
    DeleteMediaResponse,
    DownloadResponse,
    EpisodeRef,
    EpisodeSummary,
    ImportRecordResponse,
    MediaDetails,
    MediaItemDetailResponse,
    MediaItemResponse,
    MediaItemUpdate,
    MediaRequestResponse,
    MediaSearchResult,
    MediaType,
    ReleaseCandidate,
    TVEpisodeResponse,
    TVSeasonResponse,
)
from mediahub.providers.indexers import (
    IndexerError,
    IndexerProvider,
    MockIndexer,
    ProwlarrIndexer,
    ReleaseRanker,
    TorznabIndexer,
)
from mediahub.providers.metadata import (
    MetadataError,
    MetadataNotConfiguredError,
    MetadataProvider,
    MockMetadataProvider,
    TMDBClient,
)
from mediahub.services.importer import ImportErrorBase, MediaImporter, PathSafetyError
from mediahub.services.naming import (
    extract_quality,
    parse_episode_numbers,
    render_movie_relative_path,
    render_tv_relative_path,
)

logger = logging.getLogger(__name__)
_MEDIA_TAG_RE = re.compile(r"(?i)(?:^|[\s,])media-(\d+)(?=$|[\s,])")


class ResourceNotFoundError(Exception):
    """Raised when a requested local entity does not exist."""


class MediaOrchestrator:
    """Unified service orchestrating discovery, requests, downloading, importing, and sync."""

    def __init__(
        self,
        repository: MediaRepository,
        config_manager: RuntimeConfigManager,
        *,
        importer: MediaImporter | None = None,
        metadata_provider: MetadataProvider | None = None,
        indexer_provider: IndexerProvider | None = None,
        jellyfin_client: JellyfinClient | None = None,
        qbit_client: QBittorrentClient | None = None,
    ) -> None:
        self.repo = repository
        self.config_manager = config_manager
        self.importer = importer or MediaImporter()

        self._override_metadata = metadata_provider
        self._override_indexer = indexer_provider
        self._override_jellyfin = jellyfin_client
        self._override_qbit = qbit_client

        self._cached_qbit: tuple[tuple[Any, ...], QBittorrentClient] | None = None
        self._cached_metadata: tuple[tuple[Any, ...], MetadataProvider] | None = None

        # Serialize each background job so the worker loops and the equivalent manual
        # API actions never run the same job concurrently (duplicate grabs/imports).
        self._request_lock = asyncio.Lock()
        self._poll_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()

    def get_settings(self) -> Settings:
        return self.config_manager.get_effective()

    def get_metadata_provider(self) -> MetadataProvider:
        if self._override_metadata is not None:
            return self._override_metadata
        s = self.get_settings()
        key = (
            s.metadata_provider,
            s.tmdb_api_key,
            s.tmdb_cache_ttl_seconds,
            s.tmdb_details_cache_ttl_seconds,
        )
        if self._cached_metadata and self._cached_metadata[0] == key:
            return self._cached_metadata[1]
        if s.metadata_provider == "mock":
            provider: MetadataProvider = MockMetadataProvider()
        else:
            provider = TMDBClient(
                s.tmdb_api_key,
                repository=self.repo,
                cache_ttl=s.tmdb_cache_ttl_seconds,
                details_cache_ttl=s.tmdb_details_cache_ttl_seconds,
            )
        self._cached_metadata = (key, provider)
        return provider

    def get_indexer_provider(self) -> IndexerProvider:
        if self._override_indexer is not None:
            return self._override_indexer
        s = self.get_settings()
        if s.indexer_provider == "mock":
            return MockIndexer()
        if s.indexer_provider == "prowlarr":
            return ProwlarrIndexer(s.indexer_url, s.indexer_api_key)
        return TorznabIndexer(s.indexer_url, s.indexer_api_key)

    def get_jellyfin_client(self) -> JellyfinClient:
        if self._override_jellyfin is not None:
            return self._override_jellyfin
        s = self.get_settings()
        return JellyfinClient(
            s.jellyfin_url,
            s.jellyfin_api_key,
            timeout_seconds=s.jellyfin_timeout_seconds,
        )

    def get_qbit_client(self) -> QBittorrentClient:
        if self._override_qbit is not None:
            return self._override_qbit
        s = self.get_settings()
        key = (
            s.qbittorrent_url,
            s.qbittorrent_username,
            s.qbittorrent_password,
            s.qbittorrent_timeout_seconds,
        )
        if self._cached_qbit and self._cached_qbit[0] == key:
            return self._cached_qbit[1]
        client = QBittorrentClient(
            s.qbittorrent_url,
            s.qbittorrent_username,
            s.qbittorrent_password,
            timeout_seconds=s.qbittorrent_timeout_seconds,
        )
        self._cached_qbit = (key, client)
        return client

    def recover_interrupted_work(self) -> dict[str, int]:
        """Reset rows left in transient states by a crash or restart mid-operation.

        A download in ``importing`` or a request in ``searching`` is only ever in that state
        while a job is actively running. At startup no job is running, so such rows were
        interrupted and would otherwise never be picked up again by the worker loops.
        """
        downloads_reset = 0
        for dl in self.repo.list_downloads(states=["importing"]):
            self.repo.update_download(
                int(dl["id"]),
                state="completed",
                error_message="Import interrupted by restart; retrying",
            )
            downloads_reset += 1

        requests_reset = 0
        for req in self.repo.list_requests(status="searching"):
            self.repo.update_request(
                int(req["id"]),
                status="approved",
                notes="Search interrupted by restart; retrying",
            )
            requests_reset += 1

        if downloads_reset or requests_reset:
            logger.warning(
                "Recovered work interrupted by a previous shutdown",
                extra={"downloads_reset": downloads_reset, "requests_reset": requests_reset},
            )
        return {"downloads_reset": downloads_reset, "requests_reset": requests_reset}

    async def purge_expired_cache(self) -> dict[str, int]:
        """Remove expired TMDB responses from the metadata_cache table."""
        removed = await asyncio.to_thread(self.repo.purge_expired_cache)
        if removed:
            logger.info("Purged expired metadata cache rows", extra={"removed": removed})
        return {"removed": removed}

    async def aclose(self) -> None:
        if self._cached_qbit is not None:
            await self._cached_qbit[1].aclose()
            self._cached_qbit = None

    # ------------------------------------------------------------------
    # Row Serialization Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def to_media_response(row: dict[str, Any]) -> MediaItemResponse:
        return MediaItemResponse(
            id=int(row["id"]),
            media_type=row["media_type"],
            tmdb_id=int(row["tmdb_id"]),
            imdb_id=row.get("imdb_id"),
            tvdb_id=int(row["tvdb_id"]) if row.get("tvdb_id") is not None else None,
            jellyfin_item_id=row.get("jellyfin_item_id"),
            title=str(row["title"]),
            year=int(row["year"]) if row.get("year") is not None else None,
            overview=str(row.get("overview") or ""),
            poster_path=row.get("poster_path"),
            backdrop_path=row.get("backdrop_path"),
            status=row["status"],
            monitored=bool(row["monitored"]),
            quality_profile=str(row["quality_profile"]),
            root_folder=str(row.get("root_folder") or ""),
            file_path=row.get("file_path"),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def to_request_response(row: dict[str, Any]) -> MediaRequestResponse:
        seasons = json.loads(str(row.get("requested_seasons_json") or "[]"))
        episodes_raw = json.loads(str(row.get("requested_episodes_json") or "[]"))
        return MediaRequestResponse(
            id=int(row["id"]),
            media_item_id=int(row["media_item_id"]),
            media_title=str(row.get("media_title") or ""),
            media_type=row.get("media_type") or "movie",
            tmdb_id=int(row.get("tmdb_id") or 0),
            year=int(row["year"]) if row.get("year") is not None else None,
            poster_path=row.get("poster_path"),
            media_status=row.get("media_status") or "missing",
            requested_by=str(row["requested_by"]),
            scope=str(row["scope"]),
            requested_seasons=[int(s) for s in seasons],
            requested_episodes=[EpisodeRef(**ep) for ep in episodes_raw],
            quality_profile=str(row["quality_profile"]),
            status=row["status"],
            approved_by=row.get("approved_by"),
            notes=str(row.get("notes") or ""),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def to_download_response(row: dict[str, Any]) -> DownloadResponse:
        return DownloadResponse(
            id=int(row["id"]),
            request_id=int(row["request_id"]) if row.get("request_id") is not None else None,
            media_item_id=int(row["media_item_id"]),
            media_title=str(row.get("media_title") or ""),
            media_type=row.get("media_type") or "movie",
            episode_id=int(row["episode_id"]) if row.get("episode_id") is not None else None,
            season_number=int(row["season_number"])
            if row.get("season_number") is not None
            else None,
            torrent_hash=str(row["torrent_hash"]),
            title=str(row["title"]),
            category=str(row.get("category") or ""),
            indexer=str(row.get("indexer") or ""),
            quality=str(row.get("quality") or ""),
            state=row["state"],
            progress=float(row.get("progress") or 0.0),
            is_seeding=bool(row.get("is_seeding")),
            content_path=str(row.get("content_path") or ""),
            save_path=str(row.get("save_path") or ""),
            retry_count=int(row.get("retry_count") or 0),
            error_message=str(row.get("error_message") or ""),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def to_import_response(row: dict[str, Any]) -> ImportRecordResponse:
        return ImportRecordResponse(
            id=int(row["id"]),
            download_id=int(row["download_id"]) if row.get("download_id") is not None else None,
            media_item_id=int(row["media_item_id"]),
            media_title=str(row.get("media_title") or ""),
            media_type=row.get("media_type") or "movie",
            episode_id=int(row["episode_id"]) if row.get("episode_id") is not None else None,
            source_path=str(row["source_path"]),
            source_inode=str(row.get("source_inode") or ""),
            source_size=int(row.get("source_size") or 0),
            destination_path=str(row["destination_path"]),
            import_mode=row["import_mode"],
            status=row["status"],
            error_message=str(row.get("error_message") or ""),
            created_at=str(row["created_at"]),
        )

    # ------------------------------------------------------------------
    # Discovery & Availability Enrichment
    # ------------------------------------------------------------------

    def _enrich_results(self, results: list[MediaSearchResult]) -> list[MediaSearchResult]:
        enriched: list[MediaSearchResult] = []
        for item in results:
            local = self.repo.get_media_by_tmdb(item.media_type, item.tmdb_id)
            if local is not None:
                enriched.append(
                    item.model_copy(
                        update={
                            "availability": local["status"],
                            "media_item_id": int(local["id"]),
                            "jellyfin_item_id": local.get("jellyfin_item_id"),
                        }
                    )
                )
            else:
                enriched.append(item)
        return enriched

    async def discover_search(
        self, query: str, media_type: str = "multi", page: int = 1
    ) -> list[MediaSearchResult]:
        results = await self.get_metadata_provider().search(query, media_type=media_type, page=page)
        return self._enrich_results(results)

    async def discover_trending(
        self, media_type: str = "all", page: int = 1
    ) -> list[MediaSearchResult]:
        results = await self.get_metadata_provider().trending(media_type=media_type, page=page)
        return self._enrich_results(results)

    async def discover_popular(
        self, media_type: str = "movie", page: int = 1
    ) -> list[MediaSearchResult]:
        results = await self.get_metadata_provider().popular(media_type=media_type, page=page)
        return self._enrich_results(results)

    async def discover_top_rated(
        self, media_type: str = "movie", page: int = 1
    ) -> list[MediaSearchResult]:
        results = await self.get_metadata_provider().top_rated(media_type=media_type, page=page)
        return self._enrich_results(results)

    async def discover_upcoming(self, page: int = 1) -> list[MediaSearchResult]:
        results = await self.get_metadata_provider().upcoming(page=page)
        return self._enrich_results(results)

    async def discover_details(self, media_type: MediaType, tmdb_id: int) -> MediaDetails:
        details = await self.get_metadata_provider().get_details(media_type, tmdb_id)
        local = self.repo.get_media_by_tmdb(media_type, tmdb_id)
        if local is not None:
            return details.model_copy(
                update={
                    "availability": local["status"],
                    "media_item_id": int(local["id"]),
                    "jellyfin_item_id": local.get("jellyfin_item_id"),
                }
            )
        return details

    async def discover_season(self, tmdb_id: int, season_number: int) -> list[EpisodeSummary]:
        episodes = await self.get_metadata_provider().get_season_episodes(tmdb_id, season_number)
        local = self.repo.get_media_by_tmdb("tv", tmdb_id)
        if local is None:
            return episodes

        local_eps = {
            int(ep["episode_number"]): ep
            for ep in self.repo.list_episodes(int(local["id"]), season_number=season_number)
        }
        enriched: list[EpisodeSummary] = []
        for ep in episodes:
            row = local_eps.get(ep.episode_number)
            avail: AvailabilityStatus = row["status"] if row is not None else "missing"
            enriched.append(ep.model_copy(update={"availability": avail}))
        return enriched

    # ------------------------------------------------------------------
    # Library Management
    # ------------------------------------------------------------------

    def list_library(
        self,
        *,
        media_type: str | None = None,
        status: str | None = None,
        search: str | None = None,
    ) -> list[MediaItemResponse]:
        rows = self.repo.list_media_items(
            media_type=media_type, status=status, search=search
        )
        return [self.to_media_response(r) for r in rows]

    def get_library_detail(self, media_id: int) -> MediaItemDetailResponse:
        row = self.repo.get_media_item(media_id)
        if row is None:
            raise ResourceNotFoundError(f"Media item {media_id} not found")

        base = self.to_media_response(row)
        seasons_out: list[TVSeasonResponse] = []
        if row["media_type"] == "tv":
            seasons = self.repo.list_seasons(media_id)
            episodes = self.repo.list_episodes(media_id)
            eps_by_season: dict[int, list[TVEpisodeResponse]] = {}
            for ep in episodes:
                s_num = int(ep["season_number"])
                eps_by_season.setdefault(s_num, []).append(
                    TVEpisodeResponse(
                        id=int(ep["id"]),
                        media_item_id=int(ep["media_item_id"]),
                        season_id=int(ep["season_id"]),
                        season_number=s_num,
                        episode_number=int(ep["episode_number"]),
                        title=str(ep.get("title") or ""),
                        air_date=ep.get("air_date"),
                        jellyfin_item_id=ep.get("jellyfin_item_id"),
                        monitored=bool(ep["monitored"]),
                        status=ep["status"],
                        file_path=ep.get("file_path"),
                        updated_at=str(ep["updated_at"]),
                    )
                )
            for s in seasons:
                s_num = int(s["season_number"])
                seasons_out.append(
                    TVSeasonResponse(
                        id=int(s["id"]),
                        media_item_id=int(s["media_item_id"]),
                        season_number=s_num,
                        monitored=bool(s["monitored"]),
                        status=s["status"],
                        episodes=eps_by_season.get(s_num, []),
                    )
                )

        return MediaItemDetailResponse(**base.model_dump(), seasons=seasons_out)

    def update_library_item(self, media_id: int, payload: MediaItemUpdate) -> MediaItemResponse:
        row = self.repo.get_media_item(media_id)
        if row is None:
            raise ResourceNotFoundError(f"Media item {media_id} not found")
        fields = payload.model_dump(exclude_none=True)
        if "root_folder" in fields:
            rf = str(fields["root_folder"]).strip()
            if not rf or ".." in Path(rf).parts:
                raise ValueError(f"Invalid root folder: {rf}")
            fields["root_folder"] = rf.rstrip("/") or "/"
        updated = self.repo.update_media_item(media_id, **fields)
        assert updated is not None
        return self.to_media_response(updated)

    def update_episode_monitored(
        self, media_id: int, episode_id: int, monitored: bool
    ) -> TVEpisodeResponse:
        ep = self.repo.get_episode_by_id(episode_id)
        if ep is None or int(ep["media_item_id"]) != media_id:
            raise ResourceNotFoundError(f"Episode {episode_id} not found for media {media_id}")
        updated = self.repo.update_episode(episode_id, monitored=monitored)
        assert updated is not None
        return TVEpisodeResponse(
            id=int(updated["id"]),
            media_item_id=int(updated["media_item_id"]),
            season_id=int(updated["season_id"]),
            season_number=int(updated["season_number"]),
            episode_number=int(updated["episode_number"]),
            title=str(updated.get("title") or ""),
            air_date=updated.get("air_date"),
            jellyfin_item_id=updated.get("jellyfin_item_id"),
            monitored=bool(updated["monitored"]),
            status=updated["status"],
            file_path=updated.get("file_path"),
            updated_at=str(updated["updated_at"]),
        )

    async def delete_library_item(
        self,
        media_id: int,
        *,
        delete_files: bool = False,
        delete_torrents: bool = False,
        delete_torrent_files: bool = False,
    ) -> DeleteMediaResponse:
        media = self.repo.get_media_item(media_id)
        if media is None:
            raise ResourceNotFoundError(f"Media item {media_id} not found")

        settings = self.get_settings()
        warnings: list[str] = []
        deleted_files: list[str] = []
        deleted_dirs: list[str] = []
        deleted_torrents = 0

        if delete_files:
            allowed_roots = [
                Path(r["path"]) for r in settings.get_root_folders(str(media["media_type"]))
            ]
            target_paths: list[Path] = []
            if media["media_type"] == "movie":
                if media.get("file_path"):
                    target_paths.append(Path(str(media["file_path"])))
            else:
                for ep in self.repo.list_episodes(media_id):
                    if ep.get("file_path"):
                        target_paths.append(Path(str(ep["file_path"])))
            if target_paths:
                fs_res = self.importer.delete_media_files(target_paths, allowed_roots)
                deleted_files = fs_res["deleted_files"]
                deleted_dirs = fs_res["deleted_dirs"]
                warnings.extend(fs_res["warnings"])

        if delete_torrents:
            hashes = list(
                dict.fromkeys(
                    str(dl["torrent_hash"]).strip().lower()
                    for dl in self.repo.list_downloads(media_item_id=media_id)
                    if str(dl.get("torrent_hash") or "").strip()
                )
            )
            qbit = self.get_qbit_client()
            if hashes and qbit.is_configured:
                for thash in hashes:
                    try:
                        await qbit.delete_torrent(thash, delete_files=delete_torrent_files)
                        deleted_torrents += 1
                    except QBittorrentError as exc:
                        warnings.append(f"qBittorrent delete failed for {thash}: {exc}")

        self.repo.delete_media_item(media_id)

        jellyfin_refreshed = False
        if delete_files:
            jf = self.get_jellyfin_client()
            if jf.is_configured:
                try:
                    await jf.refresh_library()
                    jellyfin_refreshed = True
                except JellyfinError as exc:
                    warnings.append(f"Jellyfin refresh failed: {exc}")

        return DeleteMediaResponse(
            deleted=True,
            deleted_files=deleted_files,
            deleted_dirs=deleted_dirs,
            deleted_torrents=deleted_torrents,
            jellyfin_refreshed=jellyfin_refreshed,
            warnings=warnings,
        )

    @staticmethod
    def _resolve_matching_root(
        path_str: str | None, roots: list[dict[str, Any]], fallback: str
    ) -> str:
        if path_str:
            cleaned = path_str.strip()
            best = ""
            for entry in roots:
                rpath = str(entry["path"]).rstrip("/") or "/"
                prefix = "/" if rpath == "/" else rpath + "/"
                if cleaned == rpath or cleaned.startswith(prefix):
                    if len(rpath) > len(best):
                        best = rpath
            if best:
                return best
        return fallback.strip().rstrip("/") or "/"

    # ------------------------------------------------------------------
    # Requests Workflow
    # ------------------------------------------------------------------

    async def _ensure_tv_episodes_populated(
        self,
        media_item_id: int,
        tmdb_id: int,
        details: MediaDetails | None,
        requested_seasons: list[int],
        requested_episodes: list[EpisodeRef],
    ) -> None:
        metadata = self.get_metadata_provider()
        seasons_to_fetch: set[int] = set(requested_seasons)
        seasons_to_fetch.update(ep.season_number for ep in requested_episodes)
        if not seasons_to_fetch and details is not None:
            seasons_to_fetch.update(
                s.season_number for s in details.seasons if s.season_number > 0
            )
        if not seasons_to_fetch:
            seasons_to_fetch.add(1)

        for s_num in sorted(seasons_to_fetch):
            self.repo.upsert_season(media_item_id=media_item_id, season_number=s_num)
            try:
                ep_summaries = await metadata.get_season_episodes(tmdb_id, s_num)
            except MetadataError:
                ep_summaries = []
            for ep in ep_summaries:
                self.repo.upsert_episode(
                    media_item_id=media_item_id,
                    season_number=ep.season_number,
                    episode_number=ep.episode_number,
                    title=ep.title,
                    air_date=ep.air_date,
                )

        for ep_ref in requested_episodes:
            self.repo.upsert_episode(
                media_item_id=media_item_id,
                season_number=ep_ref.season_number,
                episode_number=ep_ref.episode_number,
            )

    async def create_request(self, payload: CreateRequestPayload) -> MediaRequestResponse:
        settings = self.get_settings()
        quality_profile = payload.quality_profile or settings.default_quality_profile

        details: MediaDetails | None = None
        try:
            details = await self.get_metadata_provider().get_details(
                payload.media_type, payload.tmdb_id
            )
        except MetadataNotConfiguredError:
            if not payload.title:
                raise
        except MetadataError:
            if not payload.title:
                raise

        title = details.title if details else (payload.title or f"TMDB {payload.tmdb_id}")
        year = details.year if details else payload.year
        overview = details.overview if details else payload.overview
        poster_path = details.poster_path if details else payload.poster_path
        backdrop_path = details.backdrop_path if details else payload.backdrop_path
        imdb_id = details.imdb_id if details else None
        tvdb_id = details.tvdb_id if details else None

        allowed_roots = settings.get_root_folders(payload.media_type)
        allowed_paths = {str(r["path"]) for r in allowed_roots}
        default_root = (
            (settings.movies_root if payload.media_type == "movie" else settings.tv_root)
            .strip()
            .rstrip("/")
            or "/"
        )
        explicit_root: str | None = None
        if payload.root_folder and payload.root_folder.strip():
            norm_rf = payload.root_folder.strip().rstrip("/") or "/"
            if norm_rf not in allowed_paths:
                raise ValueError(f"Unconfigured root folder: {payload.root_folder}")
            explicit_root = norm_rf
            root_folder = norm_rf
        else:
            root_folder = default_root

        media = self.repo.upsert_media_item(
            media_type=payload.media_type,
            tmdb_id=payload.tmdb_id,
            title=title,
            year=year,
            imdb_id=imdb_id,
            tvdb_id=tvdb_id,
            overview=overview,
            poster_path=poster_path,
            backdrop_path=backdrop_path,
            quality_profile=quality_profile,
            root_folder=root_folder,
        )
        media_id = int(media["id"])
        if (
            explicit_root is not None
            and media["status"] != "available"
            and media.get("root_folder") != explicit_root
        ):
            media = self.repo.update_media_item(media_id, root_folder=explicit_root) or media

        requested_seasons = sorted(set(payload.seasons or []))
        requested_episodes = list(payload.episodes or [])
        if payload.media_type == "tv":
            scope = (
                "episodes"
                if requested_episodes
                else ("seasons" if requested_seasons else "series")
            )
            await self._ensure_tv_episodes_populated(
                media_id, payload.tmdb_id, details, requested_seasons, requested_episodes
            )
            if not requested_seasons and not requested_episodes:
                requested_seasons = [
                    int(s["season_number"])
                    for s in self.repo.list_seasons(media_id)
                    if int(s["season_number"]) > 0
                ]

            target_eps = self._resolve_target_episodes(
                media_id, requested_seasons, requested_episodes
            )
            already_available = bool(target_eps) and all(
                ep["status"] == "available" for ep in target_eps
            )
            for ep in target_eps:
                if ep["status"] == "missing":
                    self.repo.update_episode(int(ep["id"]), status="requested", monitored=True)
            self.repo.recompute_tv_status(media_id)
        else:
            scope = "movie"
            already_available = media["status"] == "available"
            if media["status"] == "missing":
                self.repo.update_media_item(media_id, status="requested")

        if already_available:
            req = self.repo.create_request(
                media_item_id=media_id,
                requested_by=payload.requested_by,
                scope=scope,
                requested_seasons=requested_seasons,
                requested_episodes=[ep.model_dump() for ep in requested_episodes],
                quality_profile=quality_profile,
                status="completed",
                approved_by="system",
                notes="Already available in Jellyfin/library",
            )
            return self.to_request_response(req)

        initial_status = "approved" if settings.auto_approve_requests else "pending"
        approved_by = "auto" if settings.auto_approve_requests else None
        req = self.repo.create_request(
            media_item_id=media_id,
            requested_by=payload.requested_by,
            scope=scope,
            requested_seasons=requested_seasons,
            requested_episodes=[ep.model_dump() for ep in requested_episodes],
            quality_profile=quality_profile,
            status=initial_status,
            approved_by=approved_by,
        )

        if settings.auto_approve_requests:
            return await self.process_request(int(req["id"]))
        return self.to_request_response(req)

    def _resolve_target_episodes(
        self,
        media_id: int,
        requested_seasons: list[int],
        requested_episodes: list[EpisodeRef],
    ) -> list[dict[str, Any]]:
        all_eps = self.repo.list_episodes(media_id)
        if requested_episodes:
            wanted = {(ep.season_number, ep.episode_number) for ep in requested_episodes}
            return [
                ep
                for ep in all_eps
                if (int(ep["season_number"]), int(ep["episode_number"])) in wanted
            ]
        if requested_seasons:
            wanted_seasons = set(requested_seasons)
            return [ep for ep in all_eps if int(ep["season_number"]) in wanted_seasons]
        return [ep for ep in all_eps if int(ep["season_number"]) > 0] or all_eps

    async def approve_request(
        self, request_id: int, *, approved_by: str = "admin", notes: str = ""
    ) -> MediaRequestResponse:
        req = self.repo.get_request(request_id)
        if req is None:
            raise ResourceNotFoundError(f"Request {request_id} not found")
        if req["status"] == "completed":
            return self.to_request_response(req)

        self.repo.update_request(
            request_id,
            status="approved",
            approved_by=approved_by,
            notes=notes or req.get("notes") or "",
        )
        return await self.process_request(request_id)

    async def retry_request(self, request_id: int) -> MediaRequestResponse:
        req = self.repo.get_request(request_id)
        if req is None:
            raise ResourceNotFoundError(f"Request {request_id} not found")
        if req["status"] == "completed":
            return self.to_request_response(req)
        self.repo.update_request(request_id, status="approved", notes="Retrying request")
        return await self.process_request(request_id)

    async def reject_request(self, request_id: int, *, notes: str = "") -> MediaRequestResponse:
        # Wait for any in-flight search so its final status cannot overwrite the rejection.
        async with self._request_lock:
            return self._reject_request_locked(request_id, notes=notes)

    def _reject_request_locked(self, request_id: int, *, notes: str = "") -> MediaRequestResponse:
        req = self.repo.get_request(request_id)
        if req is None:
            raise ResourceNotFoundError(f"Request {request_id} not found")
        updated = self.repo.update_request(request_id, status="rejected", notes=notes)
        assert updated is not None

        media_id = int(req["media_item_id"])
        media = self.repo.get_media_item(media_id)
        if media is not None:
            if media["media_type"] == "movie":
                active_dl = self.repo.list_downloads(
                    states=["queued", "downloading", "stalled", "completed", "importing"],
                    media_item_id=media_id,
                )
                active_reqs = [
                    r
                    for r in self.repo.list_requests(media_item_id=media_id)
                    if r["status"] in ("pending", "approved", "searching", "downloading")
                ]
                if media["status"] == "requested" and not active_dl and not active_reqs:
                    self.repo.update_media_item(media_id, status="missing")
            else:
                seasons = [int(s) for s in json.loads(req.get("requested_seasons_json") or "[]")]
                eps_raw = json.loads(req.get("requested_episodes_json") or "[]")
                ep_refs = [EpisodeRef(**e) for e in eps_raw]
                for ep in self._resolve_target_episodes(media_id, seasons, ep_refs):
                    if ep["status"] == "requested":
                        self.repo.update_episode(int(ep["id"]), status="missing")
                self.repo.recompute_tv_status(media_id)
        return self.to_request_response(updated)

    def delete_request(self, request_id: int) -> bool:
        if not self.repo.delete_request(request_id):
            raise ResourceNotFoundError(f"Request {request_id} not found")
        return True

    # ------------------------------------------------------------------
    # Indexer Search & qBittorrent Grab
    # ------------------------------------------------------------------

    async def _resolve_download_payload(
        self, download_uri: str, settings: Settings
    ) -> tuple[str, bytes | None, str | None]:
        """Resolve Prowlarr/Torznab HTTP download links into magnet URIs or .torrent bytes."""
        uri = download_uri.strip()
        if uri.startswith("magnet:"):
            return uri, None, extract_magnet_hash(uri)
        if not uri.startswith(("http://", "https://")):
            return uri, None, None

        indexer_host = urlparse(settings.indexer_url).netloc
        current_uri = uri
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
                for _ in range(5):
                    parsed = urlparse(current_uri)
                    headers: dict[str, str] = {}
                    if (
                        settings.indexer_api_key
                        and indexer_host
                        and parsed.netloc == indexer_host
                    ):
                        headers["X-Api-Key"] = settings.indexer_api_key

                    resp = await client.get(current_uri, headers=headers)
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("Location", "").strip()
                        if not loc:
                            break
                        if loc.startswith("magnet:"):
                            return loc, None, extract_magnet_hash(loc)
                        current_uri = urljoin(current_uri, loc)
                        continue
                    if resp.status_code == 200 and resp.content.startswith(b"d"):
                        return current_uri, resp.content, extract_torrent_infohash(resp.content)
                    break
        except httpx.RequestError as exc:
            logger.warning(
                "Could not pre-resolve download URL; passing raw URL to qBittorrent",
                extra={"url": uri, "error": str(exc)},
            )
        return uri, None, None

    async def _grab_candidate(
        self,
        *,
        candidate: ReleaseCandidate,
        media: dict[str, Any],
        category: str,
        request_id: int | None = None,
        episode_id: int | None = None,
        season_number: int | None = None,
    ) -> dict[str, Any]:
        settings = self.get_settings()
        qbit = self.get_qbit_client()
        media_id = int(media["id"])

        final_uri, torrent_bytes, detected_hash = await self._resolve_download_payload(
            candidate.download_uri, settings
        )

        torrent_hash = (
            candidate.info_hash
            or detected_hash
            or extract_magnet_hash(final_uri)
            or hashlib.sha1(final_uri.encode("utf-8")).hexdigest()
        ).lower()

        await qbit.ensure_category(category)
        tags = [settings.qbittorrent_tag, f"media-{media_id}"]
        if torrent_bytes is not None:
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", candidate.title).strip("_") or "release"
            await qbit.add_torrent(
                category=category,
                tags=tags,
                torrent_bytes=torrent_bytes,
                filename=f"{safe_name}.torrent",
            )
        else:
            await qbit.add_torrent(
                final_uri,
                category=category,
                tags=tags,
            )

        return self.repo.upsert_download(
            request_id=request_id,
            media_item_id=media_id,
            episode_id=episode_id,
            season_number=season_number,
            torrent_hash=torrent_hash,
            title=candidate.title,
            category=category,
            indexer=candidate.indexer,
            quality=candidate.quality,
            state="queued",
            progress=0.0,
            is_seeding=False,
        )

    async def process_request(self, request_id: int) -> MediaRequestResponse:
        """Search for and grab releases for an approved request.

        Serialized by a lock, and a no-op unless the request is still ``approved`` when the
        lock is acquired: a background batch may hold a stale list while the request is
        processed, rejected, or deleted through the API in the meantime.
        """
        async with self._request_lock:
            req = self.repo.get_request(request_id)
            if req is None:
                raise ResourceNotFoundError(f"Request {request_id} not found")
            if req["status"] != "approved":
                return self.to_request_response(req)
            try:
                return await self._process_request_locked(request_id, req)
            except Exception as exc:
                if isinstance(exc, ResourceNotFoundError):
                    raise
                # Never leave the request stranded in 'searching'; the worker retries it.
                logger.exception(
                    "Unexpected error processing request", extra={"request_id": request_id}
                )
                if self.repo.get_request(request_id) is not None:
                    self.repo.update_request(
                        request_id,
                        status="approved",
                        notes=f"Search/grab deferred after unexpected error: {exc}",
                    )
                raise

    async def _process_request_locked(
        self, request_id: int, req: dict[str, Any]
    ) -> MediaRequestResponse:

        settings = self.get_settings()
        qbit = self.get_qbit_client()
        if not qbit.is_configured:
            updated = self.repo.update_request(
                request_id,
                status="approved",
                notes="Approved; waiting for qBittorrent configuration",
            )
            assert updated is not None
            return self.to_request_response(updated)

        media_id = int(req["media_item_id"])
        media = self.repo.get_media_item(media_id)
        if media is None:
            raise ResourceNotFoundError(f"Media item {media_id} not found")

        self.repo.update_request(request_id, status="searching", notes="")
        indexer = self.get_indexer_provider()
        quality_pref = str(req["quality_profile"] or settings.default_quality_profile)
        grabbed_any = False
        raw_total = 0

        try:
            if media["media_type"] == "movie":
                raw_candidates = await indexer.search_movie(
                    str(media["title"]),
                    year=media.get("year"),
                    tmdb_id=int(media["tmdb_id"]),
                    imdb_id=media.get("imdb_id"),
                )
                raw_total += len(raw_candidates)
                ranked = ReleaseRanker.rank(
                    raw_candidates,
                    preferred_quality=quality_pref,
                    min_seeders=settings.indexer_min_seeders,
                    max_size_gb=settings.max_movie_size_gb,
                    reject_remux=settings.reject_remux,
                    prefer_x265=settings.prefer_x265,
                )
                if ranked:
                    await self._grab_candidate(
                        candidate=ranked[0],
                        media=media,
                        category=settings.qbittorrent_movie_category,
                        request_id=request_id,
                    )
                    self.repo.update_media_item(media_id, status="downloading")
                    grabbed_any = True
            else:
                seasons = [int(s) for s in json.loads(req.get("requested_seasons_json") or "[]")]
                ep_refs = [
                    EpisodeRef(**e)
                    for e in json.loads(req.get("requested_episodes_json") or "[]")
                ]
                target_eps = self._resolve_target_episodes(media_id, seasons, ep_refs)
                missing_eps = [ep for ep in target_eps if ep["status"] in ("missing", "requested")]

                if req["scope"] in ("seasons", "series"):
                    by_season: dict[int, list[dict[str, Any]]] = {}
                    for ep in missing_eps:
                        by_season.setdefault(int(ep["season_number"]), []).append(ep)

                    for s_num, s_eps in sorted(by_season.items()):
                        # Prefer a season pack when grabbing a whole season/series
                        pack_raw = await indexer.search_tv(
                            str(media["title"]),
                            season=s_num,
                            episode=None,
                            tmdb_id=int(media["tmdb_id"]),
                            tvdb_id=media.get("tvdb_id"),
                        )
                        raw_total += len(pack_raw)
                        pack_ranked = [
                            c
                            for c in ReleaseRanker.rank(
                                pack_raw,
                                preferred_quality=quality_pref,
                                min_seeders=settings.indexer_min_seeders,
                                max_size_gb=settings.max_season_pack_size_gb,
                                reject_remux=settings.reject_remux,
                                prefer_x265=settings.prefer_x265,
                            )
                            if parse_episode_numbers(c.title) is None
                        ]
                        if pack_ranked:
                            await self._grab_candidate(
                                candidate=pack_ranked[0],
                                media=media,
                                category=settings.qbittorrent_tv_category,
                                request_id=request_id,
                                season_number=s_num,
                            )
                            for ep in s_eps:
                                self.repo.update_episode(int(ep["id"]), status="downloading")
                            grabbed_any = True
                            continue

                        for ep in s_eps:
                            ep_raw = await indexer.search_tv(
                                str(media["title"]),
                                season=s_num,
                                episode=int(ep["episode_number"]),
                                tmdb_id=int(media["tmdb_id"]),
                                tvdb_id=media.get("tvdb_id"),
                            )
                            raw_total += len(ep_raw)
                            ep_ranked = ReleaseRanker.rank(
                                ep_raw,
                                preferred_quality=quality_pref,
                                min_seeders=settings.indexer_min_seeders,
                                max_size_gb=settings.max_episode_size_gb,
                                reject_remux=settings.reject_remux,
                                prefer_x265=settings.prefer_x265,
                            )
                            if ep_ranked:
                                await self._grab_candidate(
                                    candidate=ep_ranked[0],
                                    media=media,
                                    category=settings.qbittorrent_tv_category,
                                    request_id=request_id,
                                    episode_id=int(ep["id"]),
                                    season_number=s_num,
                                )
                                self.repo.update_episode(int(ep["id"]), status="downloading")
                                grabbed_any = True
                else:
                    for ep in missing_eps:
                        s_num = int(ep["season_number"])
                        e_num = int(ep["episode_number"])
                        ep_raw = await indexer.search_tv(
                            str(media["title"]),
                            season=s_num,
                            episode=e_num,
                            tmdb_id=int(media["tmdb_id"]),
                            tvdb_id=media.get("tvdb_id"),
                        )
                        raw_total += len(ep_raw)
                        ep_ranked = ReleaseRanker.rank(
                            ep_raw,
                            preferred_quality=quality_pref,
                            min_seeders=settings.indexer_min_seeders,
                            max_size_gb=settings.max_episode_size_gb,
                            reject_remux=settings.reject_remux,
                            prefer_x265=settings.prefer_x265,
                        )
                        if ep_ranked:
                            await self._grab_candidate(
                                candidate=ep_ranked[0],
                                media=media,
                                category=settings.qbittorrent_tv_category,
                                request_id=request_id,
                                episode_id=int(ep["id"]),
                                season_number=s_num,
                            )
                            self.repo.update_episode(int(ep["id"]), status="downloading")
                            grabbed_any = True

                self.repo.recompute_tv_status(media_id)

        except (IndexerError, QBittorrentError) as exc:
            logger.warning(
                "Error grabbing release for request",
                extra={"request_id": request_id, "error": str(exc)},
            )
            updated = self.repo.update_request(
                request_id,
                status="approved",
                notes=f"Search/grab deferred: {exc}",
            )
            assert updated is not None
            return self.to_request_response(updated)

        if grabbed_any:
            updated = self.repo.update_request(
                request_id,
                status="downloading",
                notes="Sent to qBittorrent",
            )
        else:
            if raw_total == 0:
                diag_note = f"Indexer returned 0 releases for '{media['title']}'"
            else:
                size_cap = (
                    settings.max_movie_size_gb
                    if media["media_type"] == "movie"
                    else settings.max_season_pack_size_gb
                    if req["scope"] in ("seasons", "series")
                    else settings.max_episode_size_gb
                )
                diag_note = (
                    f"Indexer returned {raw_total} release(s), "
                    f"but 0 passed filters (min_seeders={settings.indexer_min_seeders}, "
                    f"max_size_gb={size_cap or 'unlimited'}, reject_remux={settings.reject_remux})"
                )
            updated = self.repo.update_request(
                request_id,
                status="approved",
                notes=diag_note,
            )
        assert updated is not None
        return self.to_request_response(updated)

    async def process_approved_requests(self) -> dict[str, Any]:
        approved = self.repo.list_requests(status="approved")
        processed = 0
        downloading = 0
        errors = 0
        for req in approved:
            try:
                res = await self.process_request(int(req["id"]))
            except ResourceNotFoundError:
                continue  # deleted while the batch was running
            except Exception:
                # Already logged and reset to 'approved' by process_request; keep going so
                # one bad request cannot starve the rest of the batch.
                errors += 1
                continue
            processed += 1
            if res.status == "downloading":
                downloading += 1
        return {"processed": processed, "downloading": downloading, "errors": errors}

    async def manual_search_and_grab(self, media_id: int) -> dict[str, Any]:
        media = self.repo.get_media_item(media_id)
        if media is None:
            raise ResourceNotFoundError(f"Media item {media_id} not found")

        existing = [
            r
            for r in self.repo.list_requests(media_item_id=media_id)
            if r["status"] in ("pending", "approved", "failed")
        ]
        if existing:
            req_id = int(existing[0]["id"])
            self.repo.update_request(
                req_id,
                status="approved",
                approved_by="admin",
                quality_profile=str(media["quality_profile"]),
            )
        elif media["media_type"] == "movie":
            req = self.repo.create_request(
                media_item_id=media_id,
                requested_by="admin",
                scope="movie",
                quality_profile=str(media["quality_profile"]),
                status="approved",
                approved_by="admin",
            )
            req_id = int(req["id"])
        else:
            missing_seasons = sorted(
                {
                    int(ep["season_number"])
                    for ep in self.repo.list_episodes(media_id)
                    if ep["status"] in ("missing", "requested")
                }
            )
            req = self.repo.create_request(
                media_item_id=media_id,
                requested_by="admin",
                scope="seasons" if missing_seasons else "series",
                requested_seasons=missing_seasons,
                quality_profile=str(media["quality_profile"]),
                status="approved",
                approved_by="admin",
            )
            req_id = int(req["id"])

        res = await self.process_request(req_id)
        return {"request_id": res.id, "status": res.status, "notes": res.notes}

    # ------------------------------------------------------------------
    # Jellyfin Library Sync
    # ------------------------------------------------------------------

    async def sync_jellyfin_library(self) -> dict[str, Any]:
        async with self._sync_lock:
            return await self._sync_jellyfin_library_locked()

    async def _sync_jellyfin_library_locked(self) -> dict[str, Any]:
        jf = self.get_jellyfin_client()
        if not jf.is_configured:
            return {"skipped": True, "reason": "Jellyfin not configured"}

        settings = self.get_settings()
        movie_roots = settings.get_root_folders("movie")
        tv_roots = settings.get_root_folders("tv")
        movies = await jf.list_movies()
        series_list = await jf.list_series()
        episodes = await jf.list_episodes()

        seen_movie_ids: set[int] = set()
        series_jf_to_local: dict[str, int] = {}
        seen_episode_ids: set[int] = set()

        for m in movies:
            jf_id = str(m.get("Id") or "")
            title = str(m.get("Name") or "")
            original_title = str(m.get("OriginalTitle") or "")
            year_val = m.get("ProductionYear")
            year = int(year_val) if isinstance(year_val, int) else None
            tmdb_id = jf.extract_tmdb_id(m)
            imdb_id = jf.extract_imdb_id(m)
            path = m.get("Path")

            local = (
                (self.repo.get_media_by_jellyfin_id(jf_id) if jf_id else None)
                or (self.repo.get_media_by_tmdb("movie", tmdb_id) if tmdb_id else None)
                or (self.repo.find_media_by_title_year("movie", title, year) if title else None)
                or (
                    self.repo.find_media_by_title_year("movie", original_title, year)
                    if original_title
                    else None
                )
            )
            if local is not None:
                updated = self.repo.update_media_item(
                    int(local["id"]),
                    jellyfin_item_id=jf_id or local.get("jellyfin_item_id"),
                    imdb_id=imdb_id or local.get("imdb_id"),
                    status="available",
                    file_path=path or local.get("file_path"),
                )
                if updated:
                    seen_movie_ids.add(int(updated["id"]))
            elif tmdb_id is not None and title:
                created = self.repo.upsert_media_item(
                    media_type="movie",
                    tmdb_id=tmdb_id,
                    imdb_id=imdb_id,
                    jellyfin_item_id=jf_id or None,
                    title=title,
                    year=year,
                    status="available",
                    quality_profile=settings.default_quality_profile,
                    root_folder=self._resolve_matching_root(path, movie_roots, settings.movies_root),
                    file_path=path,
                )
                seen_movie_ids.add(int(created["id"]))

        for s in series_list:
            jf_id = str(s.get("Id") or "")
            title = str(s.get("Name") or "")
            original_title = str(s.get("OriginalTitle") or "")
            year_val = s.get("ProductionYear")
            year = int(year_val) if isinstance(year_val, int) else None
            tmdb_id = jf.extract_tmdb_id(s)
            imdb_id = jf.extract_imdb_id(s)
            tvdb_id = jf.extract_tvdb_id(s)

            local = (
                (self.repo.get_media_by_jellyfin_id(jf_id) if jf_id else None)
                or (self.repo.get_media_by_tmdb("tv", tmdb_id) if tmdb_id else None)
                or (self.repo.find_media_by_title_year("tv", title, year) if title else None)
                or (
                    self.repo.find_media_by_title_year("tv", original_title, year)
                    if original_title
                    else None
                )
            )
            if local is not None:
                self.repo.update_media_item(
                    int(local["id"]),
                    jellyfin_item_id=jf_id or local.get("jellyfin_item_id"),
                    imdb_id=imdb_id or local.get("imdb_id"),
                    tvdb_id=tvdb_id or local.get("tvdb_id"),
                )
                if jf_id:
                    series_jf_to_local[jf_id] = int(local["id"])
            elif tmdb_id is not None and title:
                created = self.repo.upsert_media_item(
                    media_type="tv",
                    tmdb_id=tmdb_id,
                    imdb_id=imdb_id,
                    tvdb_id=tvdb_id,
                    jellyfin_item_id=jf_id or None,
                    title=title,
                    year=year,
                    status="missing",
                    quality_profile=settings.default_quality_profile,
                    root_folder=self._resolve_matching_root(
                        s.get("Path"), tv_roots, settings.tv_root
                    ),
                )
                if jf_id:
                    series_jf_to_local[jf_id] = int(created["id"])

        for ep in episodes:
            jf_ep_id = str(ep.get("Id") or "")
            jf_series_id = str(ep.get("SeriesId") or ep.get("ParentId") or "")
            local_series_id = series_jf_to_local.get(jf_series_id)
            if local_series_id is None and ep.get("SeriesName"):
                found_series = self.repo.find_media_by_title_year(
                    "tv", str(ep["SeriesName"])
                )
                if found_series:
                    local_series_id = int(found_series["id"])
            if local_series_id is None:
                continue

            season_num = ep.get("ParentIndexNumber")
            ep_num = ep.get("IndexNumber")
            if season_num is None or ep_num is None:
                continue

            upserted_ep = self.repo.upsert_episode(
                media_item_id=local_series_id,
                season_number=int(season_num),
                episode_number=int(ep_num),
                title=str(ep.get("Name") or ""),
                jellyfin_item_id=jf_ep_id or None,
                status="available",
                file_path=ep.get("Path"),
            )
            seen_episode_ids.add(int(upserted_ep["id"]))

        # Reconcile previously Jellyfin-backed items that disappeared from Jellyfin
        for local_movie in self.repo.list_media_items(media_type="movie", status="available"):
            mid = int(local_movie["id"])
            if local_movie.get("jellyfin_item_id") and mid not in seen_movie_ids:
                active_dls = self.repo.list_downloads(
                    states=["queued", "downloading", "stalled", "completed", "importing"],
                    media_item_id=mid,
                )
                if not active_dls:
                    self.repo.update_media_item(mid, status="missing")

        for mid in seen_movie_ids:
            for req in self.repo.list_requests(media_item_id=mid):
                if req["status"] in ("pending", "approved", "searching", "downloading"):
                    self.repo.update_request(
                        int(req["id"]),
                        status="completed",
                        notes="Available in Jellyfin",
                    )

        for tv_item in self.repo.list_media_items(media_type="tv"):
            tv_id = int(tv_item["id"])
            for ep in self.repo.list_episodes(tv_id):
                eid = int(ep["id"])
                if (
                    ep["status"] == "available"
                    and ep.get("jellyfin_item_id")
                    and eid not in seen_episode_ids
                ):
                    self.repo.update_episode(eid, status="missing")
            refreshed_status = self.repo.recompute_tv_status(tv_id)
            for req in self.repo.list_requests(media_item_id=tv_id):
                if req["status"] in ("pending", "approved", "searching", "downloading"):
                    seasons = [
                        int(s) for s in json.loads(req.get("requested_seasons_json") or "[]")
                    ]
                    ep_refs = [
                        EpisodeRef(**e)
                        for e in json.loads(req.get("requested_episodes_json") or "[]")
                    ]
                    target_eps = self._resolve_target_episodes(tv_id, seasons, ep_refs)
                    if (target_eps and all(ep["status"] == "available" for ep in target_eps)) or (
                        not target_eps and refreshed_status == "available"
                    ):
                        self.repo.update_request(
                            int(req["id"]),
                            status="completed",
                            notes="Available in Jellyfin",
                        )

        logger.info(
            "Jellyfin sync finished",
            extra={
                "movies_synced": len(seen_movie_ids),
                "series_synced": len(series_jf_to_local),
                "episodes_synced": len(seen_episode_ids),
            },
        )
        return {
            "skipped": False,
            "movies_synced": len(seen_movie_ids),
            "series_synced": len(series_jf_to_local),
            "episodes_synced": len(seen_episode_ids),
        }

    # ------------------------------------------------------------------
    # qBittorrent Poll & Post-Download Import Pipeline
    # ------------------------------------------------------------------

    def _match_download_for_qbit_torrent(
        self, thash: str, tdata: dict[str, Any]
    ) -> dict[str, Any] | None:
        existing = self.repo.get_download_by_hash(thash)
        if existing is not None:
            return existing

        tags_raw = str(tdata.get("tags") or "")
        match = _MEDIA_TAG_RE.search(tags_raw)
        if not match:
            return None

        media_id = int(match.group(1))
        candidates = self.repo.list_downloads(
            states=["queued", "downloading", "stalled"],
            media_item_id=media_id,
        )
        if not candidates:
            return None

        tcat = str(tdata.get("category") or "").strip()
        tname = str(tdata.get("name") or "").strip().lower()
        cat_matches = [c for c in candidates if str(c.get("category") or "").strip() == tcat]

        chosen: dict[str, Any] | None = None
        if len(cat_matches) == 1:
            chosen = cat_matches[0]
        elif tname:
            name_matches = [
                c
                for c in (cat_matches or candidates)
                if str(c.get("title") or "").strip().lower() == tname
            ]
            if len(name_matches) == 1:
                chosen = name_matches[0]
        if chosen is None and len(candidates) == 1:
            chosen = candidates[0]
        if chosen is None:
            return None

        rebound = self.repo.rebind_download_hash(int(chosen["id"]), thash)
        logger.info(
            "Rebound qBittorrent torrent hash via media tag",
            extra={
                "download_id": int(chosen["id"]),
                "media_id": media_id,
                "new_hash": thash,
            },
        )
        return rebound

    def _find_disk_import_source(
        self, dl: dict[str, Any], settings: Settings
    ) -> tuple[str | None, str | None]:
        raw_content = str(dl.get("content_path") or "").strip()
        raw_save = str(dl.get("save_path") or "").strip()
        if not raw_content:
            return None, None

        candidates = [raw_content]
        if raw_save and Path(raw_content).name:
            alt_raw = str(Path(raw_save) / Path(raw_content).name)
            if alt_raw != raw_content:
                candidates.append(alt_raw)

        downloads_root = Path(settings.downloads_root)
        min_bytes = int(settings.min_video_size_mb) * 1024 * 1024
        last_reason: str | None = None

        for cand_raw in candidates:
            src_path = self.importer.translate_source_path(
                cand_raw, downloads_root, settings.qbittorrent_remote_path_prefix
            )
            try:
                safe_src = self.importer.validate_source_path(src_path, downloads_root)
            except PathSafetyError:
                last_reason = (
                    f"content_path '{cand_raw}' is outside downloads_root "
                    f"'{settings.downloads_root}' "
                    "(check Downloads Root / qBittorrent Remote Path Prefix in Settings)"
                )
                continue

            if not safe_src.exists():
                last_reason = (
                    f"content_path '{cand_raw}' not found at '{safe_src}' "
                    "(check Downloads Root / qBittorrent Remote Path Prefix in Settings)"
                )
                continue

            if self.importer.has_incomplete_files(safe_src):
                last_reason = f"incomplete .!qB files still present in '{safe_src}'"
                continue

            videos = self.importer.discover_video_files(
                safe_src, downloads_root, min_size_bytes=min_bytes
            )
            if videos:
                return cand_raw, None

            last_reason = (
                f"no importable video files (>= {settings.min_video_size_mb} MB) "
                f"found in '{safe_src}'"
            )

        return None, last_reason

    async def poll_downloads_and_import(
        self, *, missing_grace_seconds: float = 60.0
    ) -> dict[str, Any]:
        async with self._poll_lock:
            return await self._poll_downloads_locked(missing_grace_seconds=missing_grace_seconds)

    async def _poll_downloads_locked(
        self, *, missing_grace_seconds: float = 60.0
    ) -> dict[str, Any]:
        qbit = self.get_qbit_client()
        if not qbit.is_configured:
            return {"skipped": True, "reason": "qBittorrent not configured"}

        settings = self.get_settings()
        torrents_by_hash: dict[str, dict[str, Any]] = {}

        categories = [settings.qbittorrent_movie_category]
        if settings.qbittorrent_tv_category != settings.qbittorrent_movie_category:
            categories.append(settings.qbittorrent_tv_category)

        for cat in categories:
            for item in await qbit.list_torrents(category=cat):
                thash = str(item.get("hash") or "").strip().lower()
                if thash:
                    torrents_by_hash[thash] = item

        if settings.qbittorrent_tag:
            for item in await qbit.list_torrents(tag=settings.qbittorrent_tag):
                thash = str(item.get("hash") or "").strip().lower()
                if thash and thash not in torrents_by_hash:
                    torrents_by_hash[thash] = item

        # Fallback query by tracked active hashes in case categories were altered externally
        active_dls = self.repo.list_downloads(
            states=["queued", "downloading", "stalled", "completed"]
        )
        missing_hashes = [
            str(d["torrent_hash"]).lower()
            for d in active_dls
            if str(d["torrent_hash"]).lower() not in torrents_by_hash
        ]
        if missing_hashes:
            for item in await qbit.list_torrents(hashes=missing_hashes):
                thash = str(item.get("hash") or "").strip().lower()
                if thash:
                    torrents_by_hash[thash] = item

        updated_count = 0
        seen_download_ids: set[int] = set()
        for thash, tdata in torrents_by_hash.items():
            existing = self._match_download_for_qbit_torrent(thash, tdata)
            if existing is None:
                continue
            seen_download_ids.add(int(existing["id"]))

            progress = float(tdata.get("progress") or 0.0)
            amount_left = int(tdata.get("amount_left") or 0)
            norm_state, is_seeding = normalize_qbit_state(
                str(tdata.get("state") or ""), progress=progress, amount_left=amount_left
            )
            content_path = str(tdata.get("content_path") or existing.get("content_path") or "")
            save_path = str(tdata.get("save_path") or existing.get("save_path") or "")

            if existing["state"] in ("imported", "importing"):
                # Keep seeding state current without disturbing imported status
                self.repo.update_download(
                    int(existing["id"]),
                    is_seeding=is_seeding,
                    progress=progress,
                    content_path=content_path,
                    save_path=save_path,
                )
            else:
                self.repo.update_download(
                    int(existing["id"]),
                    state=norm_state,
                    progress=progress,
                    is_seeding=is_seeding,
                    content_path=content_path,
                    save_path=save_path,
                )
            updated_count += 1

        now_utc = datetime.now(timezone.utc)
        removed_count = 0
        for dl in active_dls:
            if dl["state"] not in ("queued", "downloading", "stalled"):
                continue
            dl_id = int(dl["id"])
            if dl_id in seen_download_ids:
                continue

            progress = float(dl.get("progress") or 0.0)
            has_content_path = bool(str(dl.get("content_path") or "").strip())

            created_raw = str(dl.get("created_at") or "").strip()
            if (
                missing_grace_seconds > 0
                and not (progress >= 0.90 and has_content_path)
                and created_raw
            ):
                try:
                    created_dt = datetime.fromisoformat(created_raw)
                    if created_dt.tzinfo is None:
                        created_dt = created_dt.replace(tzinfo=timezone.utc)
                    if (now_utc - created_dt).total_seconds() < missing_grace_seconds:
                        continue
                except ValueError:
                    pass

            media_id = int(dl["media_item_id"])
            if dl.get("episode_id"):
                ep = self.repo.get_episode_by_id(int(dl["episode_id"]))
                already_available = bool(ep and ep["status"] == "available")
            else:
                media = self.repo.get_media_item(media_id)
                already_available = bool(media and media["status"] == "available")

            if not already_available and progress >= 0.90 and has_content_path:
                matched_raw, diag_reason = self._find_disk_import_source(dl, settings)
                if matched_raw is not None:
                    self.repo.update_download(
                        dl_id,
                        state="completed",
                        progress=1.0,
                        is_seeding=False,
                        content_path=matched_raw,
                        error_message="",
                    )
                    continue
                err_msg = (
                    f"Removed from qBittorrent at {round(progress * 100)}%; {diag_reason}"
                    if diag_reason
                    else "Removed from qBittorrent before import"
                )
            else:
                err_msg = (
                    "Removed from qBittorrent (available in library)"
                    if already_available
                    else "Removed from qBittorrent before import"
                )

            self.repo.update_download(
                dl_id,
                state="removed",
                is_seeding=False,
                error_message=err_msg,
            )
            removed_count += 1
            if already_available:
                self._reconcile_request_after_import(dl.get("request_id"), media_id)

        imported_count = 0
        failed_count = 0
        completed_dls = self.repo.list_downloads(states=["completed"])
        for dl in completed_dls:
            ok = await self._import_completed_download(dl, settings)
            if ok:
                imported_count += 1
            else:
                failed_count += 1

        return {
            "skipped": False,
            "polled": updated_count,
            "imported": imported_count,
            "failed": failed_count,
            "removed": removed_count,
        }

    async def _import_completed_download(
        self, download: dict[str, Any], settings: Settings
    ) -> bool:
        # Filesystem work (hardlinks, renames, and multi-GB copy fallbacks) runs in a worker
        # thread so it never blocks the event loop serving the UI, API, and /health.
        media = await asyncio.to_thread(self._import_completed_download_sync, download, settings)
        if media is None:
            return False

        # Trigger Jellyfin library scan without failing a succeeded import
        jf = self.get_jellyfin_client()
        if jf.is_configured:
            try:
                await jf.refresh_library(media.get("jellyfin_item_id"))
            except JellyfinError as exc:
                logger.warning(
                    "Jellyfin library refresh failed after import; will reconcile on next sync",
                    extra={"media_id": int(media["id"]), "error": str(exc)},
                )

        return True

    def _import_completed_download_sync(
        self, download: dict[str, Any], settings: Settings
    ) -> dict[str, Any] | None:
        """Import a completed download's files. Returns the media row on success, else None."""
        download_id = int(download["id"])
        media_id = int(download["media_item_id"])
        media = self.repo.get_media_item(media_id)
        if media is None:
            self.repo.update_download(
                download_id, state="failed", error_message="Linked media item not found"
            )
            return None

        self.repo.update_download(download_id, state="importing", error_message="")
        downloads_root = Path(settings.downloads_root)
        raw_content = str(download.get("content_path") or download.get("save_path") or "")
        min_bytes = int(settings.min_video_size_mb) * 1024 * 1024

        try:
            src_path = self.importer.translate_source_path(
                raw_content,
                downloads_root,
                settings.qbittorrent_remote_path_prefix,
            )
            video_files = self.importer.discover_video_files(
                src_path, downloads_root, min_size_bytes=min_bytes
            )
            if not video_files:
                raise ImportErrorBase(f"No importable video files found in {src_path}")

            if media["media_type"] == "movie":
                primary = max(video_files, key=lambda p: p.stat().st_size)
                quality = str(download.get("quality") or "").strip() or extract_quality(
                    primary.name, str(media["quality_profile"])
                )
                rel_path = render_movie_relative_path(
                    settings.movie_naming_template,
                    str(media["title"]),
                    media.get("year"),
                    quality=quality,
                    extension=primary.suffix,
                )
                target_root = Path(media.get("root_folder") or settings.movies_root)
                dest_path = self.importer.validate_destination_path(rel_path, target_root)
                self.importer.import_file(
                    primary,
                    dest_path,
                    downloads_root=downloads_root,
                    target_root=target_root,
                    is_seeding=bool(download["is_seeding"]),
                    strategy=settings.import_strategy,
                    allow_overwrite=settings.allow_overwrite_imports,
                    repo=self.repo,
                    download_id=download_id,
                    media_item_id=media_id,
                )
                try:
                    self.importer.import_sidecar_subtitles(
                        primary,
                        dest_path,
                        downloads_root=downloads_root,
                        target_root=target_root,
                        is_seeding=bool(download["is_seeding"]),
                        strategy=settings.import_strategy,
                        allow_overwrite=settings.allow_overwrite_imports,
                    )
                except Exception as exc:
                    logger.warning(
                        "Sidecar subtitle import failed (non-fatal)",
                        extra={"video": str(primary), "error": str(exc)},
                    )
                self.repo.update_media_item(
                    media_id, status="available", file_path=str(dest_path)
                )
            else:
                target_root = Path(media.get("root_folder") or settings.tv_root)
                imported_eps = 0
                for vfile in video_files:
                    parsed = parse_episode_numbers(vfile.name)
                    if parsed is None and download.get("episode_id") and len(video_files) == 1:
                        linked_ep = self.repo.get_episode_by_id(int(download["episode_id"]))
                        if linked_ep is not None:
                            parsed = (
                                int(linked_ep["season_number"]),
                                int(linked_ep["episode_number"]),
                            )
                    if parsed is None:
                        logger.warning(
                            "Skipping TV file without recognizable SxxExx pattern",
                            extra={"file": str(vfile), "download_id": download_id},
                        )
                        continue

                    s_num, e_num = parsed
                    ep_row = self.repo.get_episode(media_id, s_num, e_num)
                    if ep_row is None:
                        ep_row = self.repo.upsert_episode(
                            media_item_id=media_id,
                            season_number=s_num,
                            episode_number=e_num,
                        )
                    ep_id = int(ep_row["id"])
                    ep_title = str(ep_row.get("title") or "")
                    quality = str(download.get("quality") or "").strip() or extract_quality(
                        vfile.name, str(media["quality_profile"])
                    )
                    rel_path = render_tv_relative_path(
                        settings.tv_naming_template,
                        str(media["title"]),
                        s_num,
                        e_num,
                        episode_title=ep_title,
                        quality=quality,
                        extension=vfile.suffix,
                    )
                    dest_path = self.importer.validate_destination_path(rel_path, target_root)
                    self.importer.import_file(
                        vfile,
                        dest_path,
                        downloads_root=downloads_root,
                        target_root=target_root,
                        is_seeding=bool(download["is_seeding"]),
                        strategy=settings.import_strategy,
                        allow_overwrite=settings.allow_overwrite_imports,
                        repo=self.repo,
                        download_id=download_id,
                        media_item_id=media_id,
                        episode_id=ep_id,
                    )
                    try:
                        self.importer.import_sidecar_subtitles(
                            vfile,
                            dest_path,
                            downloads_root=downloads_root,
                            target_root=target_root,
                            is_seeding=bool(download["is_seeding"]),
                            strategy=settings.import_strategy,
                            allow_overwrite=settings.allow_overwrite_imports,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Sidecar subtitle import failed (non-fatal)",
                            extra={"video": str(vfile), "error": str(exc)},
                        )
                    self.repo.update_episode(ep_id, status="available", file_path=str(dest_path))
                    imported_eps += 1

                if imported_eps == 0:
                    raise ImportErrorBase(
                        f"No TV episodes matched SxxExx patterns inside {src_path}"
                    )
                self.repo.recompute_tv_status(media_id)

            self.repo.update_download(download_id, state="imported", error_message="")
            self._reconcile_request_after_import(download.get("request_id"), media_id)

        except Exception as exc:
            # Expected failures (path safety, missing files, I/O) log concisely; anything
            # else gets a traceback. Either way the download must leave 'importing'.
            if isinstance(exc, (PathSafetyError, ImportErrorBase, OSError, ValueError)):
                logger.error(
                    "Post-download import failed",
                    extra={"download_id": download_id, "error": str(exc)},
                )
            else:
                logger.exception(
                    "Unexpected error during post-download import",
                    extra={"download_id": download_id},
                )
            self.repo.update_download(
                download_id,
                state="failed",
                retry_count=int(download.get("retry_count") or 0) + 1,
                error_message=str(exc),
            )
            self.repo.record_import(
                download_id=download_id,
                media_item_id=media_id,
                episode_id=download.get("episode_id"),
                source_path=raw_content or f"download:{download_id}",
                destination_path=f"failed:download:{download_id}",
                import_mode="move",
                status="failed",
                error_message=str(exc),
            )
            return None

        return media

    def _reconcile_request_after_import(
        self, request_id: int | None, media_id: int
    ) -> None:
        if request_id is None:
            return
        req = self.repo.get_request(int(request_id))
        if req is None or req["status"] in ("completed", "rejected"):
            return

        remaining_dls = [
            d
            for d in self.repo.list_downloads(
                states=["queued", "downloading", "stalled", "completed", "importing"],
                media_item_id=media_id,
            )
            if d.get("request_id") == request_id
        ]
        if not remaining_dls:
            self.repo.update_request(
                int(request_id),
                status="completed",
                notes="Imported to media library",
            )

    async def retry_download(self, download_id: int) -> DownloadResponse:
        dl = self.repo.get_download(download_id)
        if dl is None:
            raise ResourceNotFoundError(f"Download {download_id} not found")

        settings = self.get_settings()
        async with self._poll_lock:
            await self._retry_download_locked(download_id, dl, settings)

        latest = self.repo.get_download(download_id)
        assert latest is not None
        return self.to_download_response(latest)

    async def _retry_download_locked(
        self, download_id: int, dl: dict[str, Any], settings: Settings
    ) -> None:
        if float(dl.get("progress") or 0.0) >= 0.9999 or dl.get("content_path"):
            update_fields: dict[str, Any] = {"state": "completed", "error_message": ""}
            if dl.get("state") == "removed" and dl.get("content_path"):
                matched_raw, _ = self._find_disk_import_source(dl, settings)
                if matched_raw is not None:
                    update_fields["content_path"] = matched_raw
            updated = self.repo.update_download(download_id, **update_fields)
            assert updated is not None
            await self._import_completed_download(updated, settings)
        else:
            self.repo.update_download(download_id, state="queued", error_message="")
            await self._poll_downloads_locked()

    def delete_download(self, download_id: int) -> bool:
        if not self.repo.delete_download(download_id):
            raise ResourceNotFoundError(f"Download {download_id} not found")
        return True
