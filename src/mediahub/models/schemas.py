"""Domain schemas and API DTOs for MediaHub."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

MediaType = Literal["movie", "tv"]
AvailabilityStatus = Literal["available", "requested", "downloading", "missing"]
RequestStatus = Literal[
    "pending",
    "approved",
    "rejected",
    "searching",
    "downloading",
    "completed",
    "failed",
]
DownloadState = Literal[
    "queued",
    "downloading",
    "stalled",
    "completed",
    "importing",
    "imported",
    "failed",
    "removed",
]
ImportMode = Literal["hardlink", "move", "copy", "skipped_existing"]


# ------------------------------------------------------------------
# Discovery DTOs
# ------------------------------------------------------------------


class MediaSearchResult(BaseModel):
    media_type: MediaType
    tmdb_id: int
    title: str
    year: int | None = None
    overview: str = ""
    poster_path: str | None = None
    backdrop_path: str | None = None
    vote_average: float = 0.0
    availability: AvailabilityStatus = "missing"
    media_item_id: int | None = None
    jellyfin_item_id: str | None = None


class SeasonSummary(BaseModel):
    season_number: int
    name: str = ""
    episode_count: int = 0
    air_date: str | None = None
    overview: str = ""
    poster_path: str | None = None


class EpisodeSummary(BaseModel):
    season_number: int
    episode_number: int
    title: str = ""
    air_date: str | None = None
    overview: str = ""
    availability: AvailabilityStatus = "missing"


class MediaDetails(BaseModel):
    media_type: MediaType
    tmdb_id: int
    imdb_id: str | None = None
    tvdb_id: int | None = None
    title: str
    year: int | None = None
    overview: str = ""
    poster_path: str | None = None
    backdrop_path: str | None = None
    vote_average: float = 0.0
    status: str = ""
    tagline: str = ""
    release_date: str | None = None
    runtime_minutes: int | None = None
    director_or_creator: str = ""
    cast: list[str] = Field(default_factory=list)
    genres: list[str] = Field(default_factory=list)
    seasons: list[SeasonSummary] = Field(default_factory=list)
    availability: AvailabilityStatus = "missing"
    media_item_id: int | None = None
    jellyfin_item_id: str | None = None


# ------------------------------------------------------------------
# Library DTOs
# ------------------------------------------------------------------


class MediaItemResponse(BaseModel):
    id: int
    media_type: MediaType
    tmdb_id: int
    imdb_id: str | None = None
    tvdb_id: int | None = None
    jellyfin_item_id: str | None = None
    title: str
    year: int | None = None
    overview: str = ""
    poster_path: str | None = None
    backdrop_path: str | None = None
    status: AvailabilityStatus = "missing"
    monitored: bool = True
    quality_profile: str = "1080p"
    root_folder: str = ""
    file_path: str | None = None
    created_at: str
    updated_at: str


class MediaItemUpdate(BaseModel):
    monitored: bool | None = None
    quality_profile: str | None = None
    root_folder: str | None = None


class TVEpisodeResponse(BaseModel):
    id: int
    media_item_id: int
    season_id: int
    season_number: int
    episode_number: int
    title: str = ""
    air_date: str | None = None
    jellyfin_item_id: str | None = None
    monitored: bool = True
    status: AvailabilityStatus = "missing"
    file_path: str | None = None
    updated_at: str


class TVSeasonResponse(BaseModel):
    id: int
    media_item_id: int
    season_number: int
    monitored: bool = True
    status: AvailabilityStatus = "missing"
    episodes: list[TVEpisodeResponse] = Field(default_factory=list)


class MediaItemDetailResponse(MediaItemResponse):
    seasons: list[TVSeasonResponse] = Field(default_factory=list)


# ------------------------------------------------------------------
# Request DTOs
# ------------------------------------------------------------------


class EpisodeRef(BaseModel):
    season_number: int = Field(ge=0)
    episode_number: int = Field(ge=1)


class CreateRequestPayload(BaseModel):
    media_type: MediaType
    tmdb_id: int = Field(gt=0)
    title: str | None = None
    year: int | None = None
    overview: str = ""
    poster_path: str | None = None
    backdrop_path: str | None = None
    quality_profile: str | None = None
    root_folder: str | None = None
    requested_by: str = "user"
    seasons: list[int] | None = None
    episodes: list[EpisodeRef] | None = None


class RequestActionPayload(BaseModel):
    approved_by: str = "admin"
    notes: str = ""


class MediaRequestResponse(BaseModel):
    id: int
    media_item_id: int
    media_title: str = ""
    media_type: MediaType = "movie"
    tmdb_id: int = 0
    year: int | None = None
    poster_path: str | None = None
    media_status: AvailabilityStatus = "missing"
    requested_by: str
    scope: str
    requested_seasons: list[int] = Field(default_factory=list)
    requested_episodes: list[EpisodeRef] = Field(default_factory=list)
    quality_profile: str
    status: RequestStatus
    approved_by: str | None = None
    notes: str = ""
    created_at: str
    updated_at: str


# ------------------------------------------------------------------
# Indexer / Download / Import DTOs
# ------------------------------------------------------------------


class ReleaseCandidate(BaseModel):
    title: str
    download_uri: str
    indexer: str
    size_bytes: int = 0
    seeders: int = 0
    quality: str = "1080p"
    info_hash: str | None = None
    score: float = 0.0


class DownloadResponse(BaseModel):
    id: int
    request_id: int | None = None
    media_item_id: int
    media_title: str = ""
    media_type: MediaType = "movie"
    episode_id: int | None = None
    season_number: int | None = None
    torrent_hash: str
    title: str
    category: str
    indexer: str
    quality: str
    state: DownloadState
    progress: float
    is_seeding: bool
    content_path: str
    save_path: str
    retry_count: int
    error_message: str
    created_at: str
    updated_at: str


class ImportRecordResponse(BaseModel):
    id: int
    download_id: int | None = None
    media_item_id: int
    media_title: str = ""
    media_type: MediaType = "movie"
    episode_id: int | None = None
    source_path: str
    source_inode: str
    source_size: int
    destination_path: str
    import_mode: ImportMode
    status: Literal["succeeded", "failed", "skipped"]
    error_message: str
    created_at: str


# ------------------------------------------------------------------
# Settings & Operations DTOs
# ------------------------------------------------------------------


class SettingsResponse(BaseModel):
    downloads_root: str
    movies_root: str
    tv_root: str
    extra_movie_roots: str = ""
    extra_tv_roots: str = ""
    qbittorrent_remote_path_prefix: str
    jellyfin_url: str
    jellyfin_public_url: str = ""
    jellyfin_api_key: str
    jellyfin_api_key_configured: bool
    jellyfin_timeout_seconds: float
    qbittorrent_url: str
    qbittorrent_username: str
    qbittorrent_password: str
    qbittorrent_password_configured: bool
    qbittorrent_movie_category: str
    qbittorrent_tv_category: str
    qbittorrent_tag: str
    qbittorrent_timeout_seconds: float
    metadata_provider: Literal["tmdb", "mock"]
    tmdb_api_key: str
    tmdb_api_key_configured: bool
    tmdb_cache_ttl_seconds: int
    tmdb_details_cache_ttl_seconds: int
    indexer_provider: Literal["prowlarr", "torznab", "mock"]
    indexer_url: str
    indexer_api_key: str
    indexer_api_key_configured: bool
    indexer_min_seeders: int
    default_quality_profile: str
    max_movie_size_gb: float
    max_episode_size_gb: float
    max_season_pack_size_gb: float
    reject_remux: bool
    prefer_x265: bool
    auto_approve_requests: bool
    movie_naming_template: str
    tv_naming_template: str
    import_strategy: Literal["auto", "hardlink", "move", "copy"]
    min_video_size_mb: int
    allow_overwrite_imports: bool
    jellyfin_sync_interval_seconds: int
    download_poll_interval_seconds: int
    request_process_interval_seconds: int


class SettingsUpdatePayload(BaseModel):
    downloads_root: str | None = None
    movies_root: str | None = None
    tv_root: str | None = None
    extra_movie_roots: str | None = None
    extra_tv_roots: str | None = None
    qbittorrent_remote_path_prefix: str | None = None
    jellyfin_url: str | None = None
    jellyfin_public_url: str | None = None
    jellyfin_api_key: str | None = None
    clear_jellyfin_api_key: bool = False
    jellyfin_timeout_seconds: float | None = None
    qbittorrent_url: str | None = None
    qbittorrent_username: str | None = None
    qbittorrent_password: str | None = None
    clear_qbittorrent_password: bool = False
    qbittorrent_movie_category: str | None = None
    qbittorrent_tv_category: str | None = None
    qbittorrent_tag: str | None = None
    qbittorrent_timeout_seconds: float | None = None
    metadata_provider: Literal["tmdb", "mock"] | None = None
    tmdb_api_key: str | None = None
    clear_tmdb_api_key: bool = False
    tmdb_cache_ttl_seconds: int | None = None
    tmdb_details_cache_ttl_seconds: int | None = None
    indexer_provider: Literal["prowlarr", "torznab", "mock"] | None = None
    indexer_url: str | None = None
    indexer_api_key: str | None = None
    clear_indexer_api_key: bool = False
    indexer_min_seeders: int | None = None
    default_quality_profile: str | None = None
    max_movie_size_gb: float | None = Field(default=None, ge=0.0)
    max_episode_size_gb: float | None = Field(default=None, ge=0.0)
    max_season_pack_size_gb: float | None = Field(default=None, ge=0.0)
    reject_remux: bool | None = None
    prefer_x265: bool | None = None
    auto_approve_requests: bool | None = None
    movie_naming_template: str | None = None
    tv_naming_template: str | None = None
    import_strategy: Literal["auto", "hardlink", "move", "copy"] | None = None
    min_video_size_mb: int | None = None
    allow_overwrite_imports: bool | None = None
    jellyfin_sync_interval_seconds: int | None = None
    download_poll_interval_seconds: int | None = None
    request_process_interval_seconds: int | None = None


class NamingPreviewRequest(BaseModel):
    movie_naming_template: str | None = None
    tv_naming_template: str | None = None


class NamingPreviewResponse(BaseModel):
    movie_example: str
    tv_example: str


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    database: Literal["ok", "error"]
    database_backend: str
    workers: dict[str, Any] = Field(default_factory=dict)
    integrations: dict[str, Any] = Field(default_factory=dict)


class ConnectionTestResponse(BaseModel):
    ok: bool
    service: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class SyncSummaryResponse(BaseModel):
    action: str
    details: dict[str, Any] = Field(default_factory=dict)


class AuthLoginPayload(BaseModel):
    username: str
    password: str


class AuthStatusResponse(BaseModel):
    auth_enabled: bool
    authenticated: bool
    username: str | None = None


class RootFolderOption(BaseModel):
    name: str
    path: str
    is_default: bool = False


class RootFoldersResponse(BaseModel):
    movie: list[RootFolderOption] = Field(default_factory=list)
    tv: list[RootFolderOption] = Field(default_factory=list)


class DeleteMediaResponse(BaseModel):
    deleted: bool
    deleted_files: list[str] = Field(default_factory=list)
    deleted_dirs: list[str] = Field(default_factory=list)
    deleted_torrents: int = 0
    jellyfin_refreshed: bool = False
    warnings: list[str] = Field(default_factory=list)
