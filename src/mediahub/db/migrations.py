"""Idempotent schema migrations for SQLite and PostgreSQL."""

from __future__ import annotations

_COMMON_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_media_items_status ON media_items(status);
CREATE INDEX IF NOT EXISTS idx_media_items_jellyfin ON media_items(jellyfin_item_id);
CREATE INDEX IF NOT EXISTS idx_tv_episodes_media_status ON tv_episodes(media_item_id, status);
CREATE INDEX IF NOT EXISTS idx_media_requests_status ON media_requests(status);
CREATE INDEX IF NOT EXISTS idx_downloads_state ON downloads(state);
CREATE INDEX IF NOT EXISTS idx_import_records_download ON import_records(download_id);
"""


def _build_initial_schema(pk_def: str) -> str:
    return f"""
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media_items (
    id {pk_def},
    media_type TEXT NOT NULL CHECK (media_type IN ('movie', 'tv')),
    tmdb_id INTEGER NOT NULL,
    imdb_id TEXT,
    tvdb_id INTEGER,
    jellyfin_item_id TEXT,
    title TEXT NOT NULL,
    year INTEGER,
    overview TEXT NOT NULL DEFAULT '',
    poster_path TEXT,
    backdrop_path TEXT,
    status TEXT NOT NULL DEFAULT 'missing' CHECK (status IN ('available', 'requested', 'downloading', 'missing')),
    monitored INTEGER NOT NULL DEFAULT 1,
    quality_profile TEXT NOT NULL DEFAULT '1080p',
    root_folder TEXT NOT NULL DEFAULT '',
    file_path TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(media_type, tmdb_id)
);

CREATE TABLE IF NOT EXISTS tv_seasons (
    id {pk_def},
    media_item_id INTEGER NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    season_number INTEGER NOT NULL,
    monitored INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'missing' CHECK (status IN ('available', 'requested', 'downloading', 'missing')),
    UNIQUE(media_item_id, season_number)
);

CREATE TABLE IF NOT EXISTS tv_episodes (
    id {pk_def},
    media_item_id INTEGER NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    season_id INTEGER NOT NULL REFERENCES tv_seasons(id) ON DELETE CASCADE,
    season_number INTEGER NOT NULL,
    episode_number INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    air_date TEXT,
    jellyfin_item_id TEXT,
    monitored INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'missing' CHECK (status IN ('available', 'requested', 'downloading', 'missing')),
    file_path TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(media_item_id, season_number, episode_number)
);

CREATE TABLE IF NOT EXISTS media_requests (
    id {pk_def},
    media_item_id INTEGER NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    requested_by TEXT NOT NULL DEFAULT 'user',
    scope TEXT NOT NULL DEFAULT 'movie',
    requested_seasons_json TEXT NOT NULL DEFAULT '[]',
    requested_episodes_json TEXT NOT NULL DEFAULT '[]',
    quality_profile TEXT NOT NULL DEFAULT '1080p',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'searching', 'downloading', 'completed', 'failed')),
    approved_by TEXT,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS downloads (
    id {pk_def},
    request_id INTEGER REFERENCES media_requests(id) ON DELETE SET NULL,
    media_item_id INTEGER NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    episode_id INTEGER REFERENCES tv_episodes(id) ON DELETE SET NULL,
    season_number INTEGER,
    torrent_hash TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    indexer TEXT NOT NULL DEFAULT '',
    quality TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'downloading', 'stalled', 'completed', 'importing', 'imported', 'failed', 'removed')),
    progress REAL NOT NULL DEFAULT 0.0,
    is_seeding INTEGER NOT NULL DEFAULT 0,
    content_path TEXT NOT NULL DEFAULT '',
    save_path TEXT NOT NULL DEFAULT '',
    retry_count INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS import_records (
    id {pk_def},
    download_id INTEGER REFERENCES downloads(id) ON DELETE SET NULL,
    media_item_id INTEGER NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    episode_id INTEGER REFERENCES tv_episodes(id) ON DELETE SET NULL,
    source_path TEXT NOT NULL,
    source_inode TEXT NOT NULL DEFAULT '',
    source_size INTEGER NOT NULL DEFAULT 0,
    destination_path TEXT NOT NULL,
    import_mode TEXT NOT NULL CHECK (import_mode IN ('hardlink', 'move', 'copy', 'skipped_existing')),
    status TEXT NOT NULL CHECK (status IN ('succeeded', 'failed', 'skipped')),
    error_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(source_path, destination_path)
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS metadata_cache (
    cache_key TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
{_COMMON_INDEXES}
"""


MIGRATIONS: list[tuple[str, str, str]] = [
    (
        "001_initial",
        _build_initial_schema("INTEGER PRIMARY KEY AUTOINCREMENT"),
        _build_initial_schema("INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"),
    )
]
