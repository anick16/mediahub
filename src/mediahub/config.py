"""Application configuration and runtime settings management."""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

if TYPE_CHECKING:
    from mediahub.db.repository import MediaRepository

SECRET_MASK = "********"

SECRET_FIELDS: frozenset[str] = frozenset(
    {
        "jellyfin_api_key",
        "qbittorrent_password",
        "tmdb_api_key",
        "indexer_api_key",
        "auth_password",
        "auth_secret_key",
    }
)

RUNTIME_EDITABLE_FIELDS: frozenset[str] = frozenset(
    {
        "downloads_root",
        "movies_root",
        "tv_root",
        "extra_movie_roots",
        "extra_tv_roots",
        "qbittorrent_remote_path_prefix",
        "jellyfin_url",
        "jellyfin_public_url",
        "jellyfin_api_key",
        "jellyfin_timeout_seconds",
        "qbittorrent_url",
        "qbittorrent_username",
        "qbittorrent_password",
        "qbittorrent_movie_category",
        "qbittorrent_tv_category",
        "qbittorrent_tag",
        "qbittorrent_timeout_seconds",
        "metadata_provider",
        "tmdb_api_key",
        "tmdb_cache_ttl_seconds",
        "tmdb_details_cache_ttl_seconds",
        "indexer_provider",
        "indexer_url",
        "indexer_api_key",
        "indexer_min_seeders",
        "default_quality_profile",
        "max_movie_size_gb",
        "max_episode_size_gb",
        "max_season_pack_size_gb",
        "reject_remux",
        "prefer_x265",
        "auto_approve_requests",
        "movie_naming_template",
        "tv_naming_template",
        "import_strategy",
        "min_video_size_mb",
        "allow_overwrite_imports",
        "jellyfin_sync_interval_seconds",
        "download_poll_interval_seconds",
        "request_process_interval_seconds",
    }
)


class Settings(BaseSettings):
    """Typed application settings populated from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # App / Server
    app_host: str = "0.0.0.0"
    app_port: int = Field(default=8080, ge=1, le=65535)
    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"
    shutdown_grace_seconds: int = Field(default=15, ge=1, le=120)
    enable_workers: bool = True

    # Database
    database_url: str = "sqlite:////config/mediahub.db"

    # Media Paths
    downloads_root: str = "/media/downloads"
    movies_root: str = "/media/movies"
    tv_root: str = "/media/tv"
    extra_movie_roots: str = ""
    extra_tv_roots: str = ""
    qbittorrent_remote_path_prefix: str = ""

    # Jellyfin
    jellyfin_url: str = ""
    jellyfin_public_url: str = ""
    jellyfin_api_key: str = ""
    jellyfin_timeout_seconds: float = Field(default=15.0, gt=0.5, le=120.0)

    # qBittorrent
    qbittorrent_url: str = ""
    qbittorrent_username: str = ""
    qbittorrent_password: str = ""
    qbittorrent_movie_category: str = "mediahub-movies"
    qbittorrent_tv_category: str = "mediahub-tv"
    qbittorrent_tag: str = "mediahub"
    qbittorrent_timeout_seconds: float = Field(default=15.0, gt=0.5, le=120.0)

    # Metadata
    metadata_provider: Literal["tmdb", "mock"] = "tmdb"
    tmdb_api_key: str = ""
    tmdb_cache_ttl_seconds: int = Field(default=1800, ge=30)
    tmdb_details_cache_ttl_seconds: int = Field(default=21600, ge=60)

    # Indexer
    indexer_provider: Literal["prowlarr", "torznab", "mock"] = "torznab"
    indexer_url: str = ""
    indexer_api_key: str = ""
    indexer_min_seeders: int = Field(default=1, ge=0)

    # Library & Automation
    default_quality_profile: str = "1080p"
    max_movie_size_gb: float = Field(default=8.0, ge=0.0)
    max_episode_size_gb: float = Field(default=2.0, ge=0.0)
    max_season_pack_size_gb: float = Field(default=20.0, ge=0.0)
    reject_remux: bool = True
    prefer_x265: bool = False
    auto_approve_requests: bool = False
    movie_naming_template: str = "{Title} ({Year})/{Title} ({Year}) - {Quality}"
    tv_naming_template: str = "{Series Title}/Season {00}/{Series Title} - S{00}E{00}"
    import_strategy: Literal["auto", "hardlink", "move", "copy"] = "auto"
    min_video_size_mb: int = Field(default=50, ge=0)
    allow_overwrite_imports: bool = False

    # Worker Intervals
    jellyfin_sync_interval_seconds: int = Field(default=300, ge=5)
    download_poll_interval_seconds: int = Field(default=30, ge=2)
    request_process_interval_seconds: int = Field(default=45, ge=5)

    # Optional Web/API Authentication (env-only)
    auth_username: str = ""
    auth_password: str = ""
    auth_secret_key: str = ""
    auth_session_ttl_hours: int = Field(default=168, ge=1, le=8760)
    auth_cookie_secure: bool = False
    # Comma/space-separated IPs or CIDRs of reverse proxies allowed to set X-Forwarded-For.
    # Empty (default) keeps the original behaviour: the first X-Forwarded-For entry is
    # trusted as-is. Set it on internet-facing deployments so clients cannot spoof it.
    trusted_proxies: str = ""

    def get_root_folders(self, media_type: str) -> list[dict[str, Any]]:
        if media_type == "movie":
            return parse_named_roots(self.movies_root, "Movies", self.extra_movie_roots)
        return parse_named_roots(self.tv_root, "TV Shows", self.extra_tv_roots)


def parse_named_roots(
    default_path: str, default_label: str, extra_raw: str
) -> list[dict[str, Any]]:
    """Parse primary root folder plus comma/newline-separated 'Name=/path' extra folders."""

    def _norm(raw: str) -> str:
        cleaned = raw.strip()
        if not cleaned:
            return ""
        return cleaned.rstrip("/") or "/"

    results: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    primary = _norm(default_path)
    if primary:
        results.append({"name": default_label, "path": primary, "is_default": True})
        seen_paths.add(primary)

    for chunk in re.split(r"[\r\n,]+", extra_raw or ""):
        entry = chunk.strip()
        if not entry:
            continue
        if "=" in entry:
            label_part, path_part = entry.split("=", 1)
            label = label_part.strip()
            path = _norm(path_part)
        else:
            path = _norm(entry)
            label = ""
        if not path or ".." in Path(path).parts or path in seen_paths:
            continue
        if not label:
            label = Path(path).name or path
        results.append({"name": label, "path": path, "is_default": False})
        seen_paths.add(path)

    return results


class RuntimeConfigManager:
    """Layers DB-persisted runtime overrides over base environment Settings."""

    def __init__(self, base_settings: Settings, repository: MediaRepository | None = None) -> None:
        self._base = base_settings
        self._repository = repository
        self._lock = threading.RLock()
        self._overrides: dict[str, Any] = {}
        if repository is not None:
            self.reload_from_db()

    def attach_repository(self, repository: MediaRepository) -> None:
        with self._lock:
            self._repository = repository
            self.reload_from_db()

    def reload_from_db(self) -> None:
        with self._lock:
            if self._repository is None:
                return
            stored = self._repository.get_all_settings()
            parsed: dict[str, Any] = {}
            for key, raw_val in stored.items():
                if key in RUNTIME_EDITABLE_FIELDS:
                    parsed[key] = raw_val
            self._overrides = parsed

    def get_effective(self) -> Settings:
        with self._lock:
            merged = self._base.model_dump()
            for key, value in self._overrides.items():
                if key in RUNTIME_EDITABLE_FIELDS:
                    merged[key] = value
            return Settings.model_validate(merged)

    def get_public_dict(self) -> dict[str, Any]:
        effective = self.get_effective()
        data = effective.model_dump()
        for secret_key in SECRET_FIELDS:
            val = str(data.get(secret_key) or "")
            data[f"{secret_key}_configured"] = bool(val)
            data[secret_key] = SECRET_MASK if val else ""
        return data

    def update(self, updates: dict[str, Any]) -> Settings:
        with self._lock:
            current_merged = self.get_effective().model_dump()
            to_persist: dict[str, str] = {}

            clear_keys = {f"clear_{secret_key}" for secret_key in SECRET_FIELDS}

            for key, val in updates.items():
                if key in clear_keys:
                    continue
                if key not in RUNTIME_EDITABLE_FIELDS:
                    raise ValueError(f"Setting '{key}' is not runtime-editable")
                if key in SECRET_FIELDS:
                    if val is None or val == SECRET_MASK:
                        continue
                    str_val = str(val).strip()
                    if str_val == "":
                        # Ignore blank secret submission unless explicitly cleared via clear_<secret>
                        continue
                    current_merged[key] = str_val
                    to_persist[key] = str_val
                else:
                    if val is None:
                        continue
                    current_merged[key] = val
                    to_persist[key] = _serialize_setting_value(val)

            # Handle explicit secret clear flags, e.g. clear_tmdb_api_key=True
            for secret_key in SECRET_FIELDS:
                if updates.get(f"clear_{secret_key}") is True:
                    current_merged[secret_key] = ""
                    to_persist[secret_key] = ""

            # Validate full merged Settings before persisting
            validated = Settings.model_validate(current_merged)

            if self._repository is not None:
                for key, serialized in to_persist.items():
                    self._repository.set_setting(key, serialized)

            for key in to_persist:
                self._overrides[key] = getattr(validated, key)

            return validated


def _serialize_setting_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)
