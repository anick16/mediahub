"""Repository providing normalized persistence operations over Database."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from mediahub.db.connection import Database, utcnow_iso

_MEDIA_ITEM_UPDATE_FIELDS = frozenset(
    {
        "imdb_id",
        "tvdb_id",
        "jellyfin_item_id",
        "title",
        "year",
        "overview",
        "poster_path",
        "backdrop_path",
        "status",
        "monitored",
        "quality_profile",
        "root_folder",
        "file_path",
    }
)

_EPISODE_UPDATE_FIELDS = frozenset(
    {
        "title",
        "air_date",
        "jellyfin_item_id",
        "monitored",
        "status",
        "file_path",
    }
)

_REQUEST_UPDATE_FIELDS = frozenset(
    {
        "scope",
        "requested_seasons_json",
        "requested_episodes_json",
        "quality_profile",
        "status",
        "approved_by",
        "notes",
    }
)

_DOWNLOAD_UPDATE_FIELDS = frozenset(
    {
        "request_id",
        "episode_id",
        "season_number",
        "torrent_hash",
        "title",
        "category",
        "indexer",
        "quality",
        "state",
        "progress",
        "is_seeding",
        "content_path",
        "save_path",
        "retry_count",
        "error_message",
    }
)


class MediaRepository:
    """Data-access layer for MediaHub domain entities."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # Media Items
    # ------------------------------------------------------------------

    def upsert_media_item(
        self,
        *,
        media_type: str,
        tmdb_id: int,
        title: str,
        year: int | None = None,
        imdb_id: str | None = None,
        tvdb_id: int | None = None,
        jellyfin_item_id: str | None = None,
        overview: str = "",
        poster_path: str | None = None,
        backdrop_path: str | None = None,
        status: str = "missing",
        monitored: bool = True,
        quality_profile: str = "1080p",
        root_folder: str = "",
        file_path: str | None = None,
    ) -> dict[str, Any]:
        existing = self.get_media_by_tmdb(media_type, tmdb_id)
        now = utcnow_iso()
        if existing is None:
            media_id = self.db.insert_returning_id(
                """
                INSERT INTO media_items (
                    media_type, tmdb_id, imdb_id, tvdb_id, jellyfin_item_id,
                    title, year, overview, poster_path, backdrop_path,
                    status, monitored, quality_profile, root_folder, file_path,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    media_type,
                    tmdb_id,
                    imdb_id,
                    tvdb_id,
                    jellyfin_item_id,
                    title,
                    year,
                    overview,
                    poster_path,
                    backdrop_path,
                    status,
                    1 if monitored else 0,
                    quality_profile,
                    root_folder,
                    file_path,
                    now,
                    now,
                ),
            )
            created = self.get_media_item(media_id)
            assert created is not None
            return created

        updates: dict[str, Any] = {
            "title": title,
            "year": year if year is not None else existing["year"],
            "overview": overview or existing["overview"],
            "poster_path": poster_path if poster_path is not None else existing["poster_path"],
            "backdrop_path": backdrop_path if backdrop_path is not None else existing["backdrop_path"],
        }
        if imdb_id is not None:
            updates["imdb_id"] = imdb_id
        if tvdb_id is not None:
            updates["tvdb_id"] = tvdb_id
        if jellyfin_item_id is not None:
            updates["jellyfin_item_id"] = jellyfin_item_id
        if file_path is not None:
            updates["file_path"] = file_path
        if root_folder:
            updates["root_folder"] = root_folder
        if status == "available" or existing["status"] == "missing":
            updates["status"] = status

        return self.update_media_item(int(existing["id"]), **updates) or existing

    def get_media_item(self, media_id: int) -> dict[str, Any] | None:
        return self.db.fetchone("SELECT * FROM media_items WHERE id = ?", (media_id,))

    def get_media_by_tmdb(self, media_type: str, tmdb_id: int) -> dict[str, Any] | None:
        return self.db.fetchone(
            "SELECT * FROM media_items WHERE media_type = ? AND tmdb_id = ?",
            (media_type, tmdb_id),
        )

    def get_media_by_jellyfin_id(self, jellyfin_item_id: str) -> dict[str, Any] | None:
        return self.db.fetchone(
            "SELECT * FROM media_items WHERE jellyfin_item_id = ?",
            (jellyfin_item_id,),
        )

    def find_media_by_title_year(
        self, media_type: str, title: str, year: int | None = None
    ) -> dict[str, Any] | None:
        normalized_title = title.strip().lower()
        if year is not None:
            row = self.db.fetchone(
                "SELECT * FROM media_items WHERE media_type = ? AND LOWER(title) = ? AND year = ?",
                (media_type, normalized_title, year),
            )
            if row is not None:
                return row
        return self.db.fetchone(
            "SELECT * FROM media_items WHERE media_type = ? AND LOWER(title) = ?",
            (media_type, normalized_title),
        )

    def list_media_items(
        self,
        *,
        media_type: str | None = None,
        status: str | None = None,
        monitored: bool | None = None,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if media_type:
            clauses.append("media_type = ?")
            params.append(media_type)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if monitored is not None:
            clauses.append("monitored = ?")
            params.append(1 if monitored else 0)
        if search:
            clauses.append("LOWER(title) LIKE ?")
            params.append(f"%{search.strip().lower()}%")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return self.db.fetchall(
            f"SELECT * FROM media_items {where_sql} ORDER BY updated_at DESC, id DESC",
            tuple(params),
        )

    def update_media_item(self, media_id: int, **fields: Any) -> dict[str, Any] | None:
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in _MEDIA_ITEM_UPDATE_FIELDS:
                raise ValueError(f"Invalid media_items update field: {key}")
            if key == "monitored":
                value = 1 if value else 0
            assignments.append(f"{key} = ?")
            params.append(value)

        if not assignments:
            return self.get_media_item(media_id)

        assignments.append("updated_at = ?")
        params.append(utcnow_iso())
        params.append(media_id)

        self.db.execute(
            f"UPDATE media_items SET {', '.join(assignments)} WHERE id = ?",
            tuple(params),
        )
        return self.get_media_item(media_id)

    def delete_media_item(self, media_id: int) -> bool:
        return self.db.execute("DELETE FROM media_items WHERE id = ?", (media_id,)) > 0

    # ------------------------------------------------------------------
    # TV Seasons & Episodes
    # ------------------------------------------------------------------

    def upsert_season(
        self,
        *,
        media_item_id: int,
        season_number: int,
        monitored: bool = True,
        status: str = "missing",
    ) -> dict[str, Any]:
        existing = self.db.fetchone(
            "SELECT * FROM tv_seasons WHERE media_item_id = ? AND season_number = ?",
            (media_item_id, season_number),
        )
        if existing is None:
            season_id = self.db.insert_returning_id(
                """
                INSERT INTO tv_seasons (media_item_id, season_number, monitored, status)
                VALUES (?, ?, ?, ?)
                """,
                (media_item_id, season_number, 1 if monitored else 0, status),
            )
            created = self.db.fetchone("SELECT * FROM tv_seasons WHERE id = ?", (season_id,))
            assert created is not None
            return created
        return existing

    def list_seasons(self, media_item_id: int) -> list[dict[str, Any]]:
        return self.db.fetchall(
            "SELECT * FROM tv_seasons WHERE media_item_id = ? ORDER BY season_number ASC",
            (media_item_id,),
        )

    def upsert_episode(
        self,
        *,
        media_item_id: int,
        season_number: int,
        episode_number: int,
        title: str = "",
        air_date: str | None = None,
        jellyfin_item_id: str | None = None,
        monitored: bool = True,
        status: str = "missing",
        file_path: str | None = None,
    ) -> dict[str, Any]:
        season = self.upsert_season(
            media_item_id=media_item_id,
            season_number=season_number,
            monitored=monitored,
        )
        existing = self.get_episode(media_item_id, season_number, episode_number)
        now = utcnow_iso()
        if existing is None:
            episode_id = self.db.insert_returning_id(
                """
                INSERT INTO tv_episodes (
                    media_item_id, season_id, season_number, episode_number,
                    title, air_date, jellyfin_item_id, monitored, status, file_path, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    media_item_id,
                    int(season["id"]),
                    season_number,
                    episode_number,
                    title,
                    air_date,
                    jellyfin_item_id,
                    1 if monitored else 0,
                    status,
                    file_path,
                    now,
                ),
            )
            created = self.get_episode_by_id(episode_id)
            assert created is not None
            return created

        updates: dict[str, Any] = {}
        if title and not existing["title"]:
            updates["title"] = title
        if air_date and not existing["air_date"]:
            updates["air_date"] = air_date
        if jellyfin_item_id is not None:
            updates["jellyfin_item_id"] = jellyfin_item_id
        if file_path is not None:
            updates["file_path"] = file_path
        if status == "available" or existing["status"] == "missing":
            updates["status"] = status

        if updates:
            return self.update_episode(int(existing["id"]), **updates) or existing
        return existing

    def get_episode_by_id(self, episode_id: int) -> dict[str, Any] | None:
        return self.db.fetchone("SELECT * FROM tv_episodes WHERE id = ?", (episode_id,))

    def get_episode(
        self, media_item_id: int, season_number: int, episode_number: int
    ) -> dict[str, Any] | None:
        return self.db.fetchone(
            """
            SELECT * FROM tv_episodes
            WHERE media_item_id = ? AND season_number = ? AND episode_number = ?
            """,
            (media_item_id, season_number, episode_number),
        )

    def list_episodes(
        self, media_item_id: int, season_number: int | None = None
    ) -> list[dict[str, Any]]:
        if season_number is not None:
            return self.db.fetchall(
                """
                SELECT * FROM tv_episodes
                WHERE media_item_id = ? AND season_number = ?
                ORDER BY season_number ASC, episode_number ASC
                """,
                (media_item_id, season_number),
            )
        return self.db.fetchall(
            """
            SELECT * FROM tv_episodes
            WHERE media_item_id = ?
            ORDER BY season_number ASC, episode_number ASC
            """,
            (media_item_id,),
        )

    def update_episode(self, episode_id: int, **fields: Any) -> dict[str, Any] | None:
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in _EPISODE_UPDATE_FIELDS:
                raise ValueError(f"Invalid tv_episodes update field: {key}")
            if key == "monitored":
                value = 1 if value else 0
            assignments.append(f"{key} = ?")
            params.append(value)

        if not assignments:
            return self.get_episode_by_id(episode_id)

        assignments.append("updated_at = ?")
        params.append(utcnow_iso())
        params.append(episode_id)

        self.db.execute(
            f"UPDATE tv_episodes SET {', '.join(assignments)} WHERE id = ?",
            tuple(params),
        )
        return self.get_episode_by_id(episode_id)

    def recompute_tv_status(self, media_item_id: int) -> str:
        """Recompute season and series availability without clobbering active downloads/requests."""
        seasons = self.list_seasons(media_item_id)
        episodes = self.list_episodes(media_item_id)
        if not episodes:
            item = self.get_media_item(media_item_id)
            return str(item["status"]) if item else "missing"

        by_season: dict[int, list[dict[str, Any]]] = {}
        for ep in episodes:
            by_season.setdefault(int(ep["season_number"]), []).append(ep)

        for season in seasons:
            s_num = int(season["season_number"])
            s_eps = by_season.get(s_num, [])
            if not s_eps:
                continue
            statuses = {str(e["status"]) for e in s_eps}
            if statuses == {"available"}:
                s_status = "available"
            elif "downloading" in statuses:
                s_status = "downloading"
            elif "requested" in statuses:
                s_status = "requested"
            elif "available" in statuses:
                # Partially available season retains missing unless active download/request exists
                s_status = "missing"
            else:
                s_status = "missing"
            self.db.execute(
                "UPDATE tv_seasons SET status = ? WHERE id = ?",
                (s_status, int(season["id"])),
            )

        # Series status: consider non-specials (season > 0) when available, else all episodes
        regular_eps = [e for e in episodes if int(e["season_number"]) > 0] or episodes
        all_statuses = {str(e["status"]) for e in regular_eps}
        active_downloads = self.db.fetchone(
            """
            SELECT COUNT(*) AS cnt FROM downloads
            WHERE media_item_id = ? AND state IN ('queued', 'downloading', 'stalled', 'completed', 'importing')
            """,
            (media_item_id,),
        )
        has_active_download = bool(active_downloads and int(active_downloads["cnt"]) > 0)

        active_requests = self.db.fetchone(
            """
            SELECT COUNT(*) AS cnt FROM media_requests
            WHERE media_item_id = ? AND status IN ('pending', 'approved', 'searching', 'downloading')
            """,
            (media_item_id,),
        )
        has_active_request = bool(active_requests and int(active_requests["cnt"]) > 0)

        if all_statuses == {"available"}:
            series_status = "available"
        elif "downloading" in all_statuses or has_active_download:
            series_status = "downloading"
        elif "requested" in all_statuses or has_active_request:
            series_status = "requested"
        else:
            series_status = "missing"

        self.update_media_item(media_item_id, status=series_status)
        return series_status

    # ------------------------------------------------------------------
    # Media Requests
    # ------------------------------------------------------------------

    def create_request(
        self,
        *,
        media_item_id: int,
        requested_by: str = "user",
        scope: str = "movie",
        requested_seasons: list[int] | None = None,
        requested_episodes: list[dict[str, int]] | None = None,
        quality_profile: str = "1080p",
        status: str = "pending",
        approved_by: str | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        now = utcnow_iso()
        request_id = self.db.insert_returning_id(
            """
            INSERT INTO media_requests (
                media_item_id, requested_by, scope,
                requested_seasons_json, requested_episodes_json,
                quality_profile, status, approved_by, notes,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                media_item_id,
                requested_by,
                scope,
                json.dumps(requested_seasons or []),
                json.dumps(requested_episodes or []),
                quality_profile,
                status,
                approved_by,
                notes,
                now,
                now,
            ),
        )
        created = self.get_request(request_id)
        assert created is not None
        return created

    def get_request(self, request_id: int) -> dict[str, Any] | None:
        return self.db.fetchone(
            """
            SELECT r.*, m.title AS media_title, m.media_type, m.tmdb_id, m.year, m.poster_path, m.status AS media_status
            FROM media_requests r
            JOIN media_items m ON m.id = r.media_item_id
            WHERE r.id = ?
            """,
            (request_id,),
        )

    def list_requests(
        self, *, status: str | None = None, media_item_id: int | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("r.status = ?")
            params.append(status)
        if media_item_id is not None:
            clauses.append("r.media_item_id = ?")
            params.append(media_item_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return self.db.fetchall(
            f"""
            SELECT r.*, m.title AS media_title, m.media_type, m.tmdb_id, m.year, m.poster_path, m.status AS media_status
            FROM media_requests r
            JOIN media_items m ON m.id = r.media_item_id
            {where_sql}
            ORDER BY r.created_at DESC, r.id DESC
            """,
            tuple(params),
        )

    def update_request(self, request_id: int, **fields: Any) -> dict[str, Any] | None:
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in _REQUEST_UPDATE_FIELDS:
                raise ValueError(f"Invalid media_requests update field: {key}")
            assignments.append(f"{key} = ?")
            params.append(value)

        if not assignments:
            return self.get_request(request_id)

        assignments.append("updated_at = ?")
        params.append(utcnow_iso())
        params.append(request_id)

        self.db.execute(
            f"UPDATE media_requests SET {', '.join(assignments)} WHERE id = ?",
            tuple(params),
        )
        return self.get_request(request_id)

    def delete_request(self, request_id: int) -> bool:
        return self.db.execute("DELETE FROM media_requests WHERE id = ?", (request_id,)) > 0

    # ------------------------------------------------------------------
    # Downloads
    # ------------------------------------------------------------------

    def upsert_download(
        self,
        *,
        torrent_hash: str,
        media_item_id: int,
        title: str,
        request_id: int | None = None,
        episode_id: int | None = None,
        season_number: int | None = None,
        category: str = "",
        indexer: str = "",
        quality: str = "",
        state: str = "queued",
        progress: float = 0.0,
        is_seeding: bool = False,
        content_path: str = "",
        save_path: str = "",
        error_message: str = "",
    ) -> dict[str, Any]:
        normalized_hash = torrent_hash.strip().lower()
        existing = self.get_download_by_hash(normalized_hash)
        now = utcnow_iso()
        if existing is None:
            download_id = self.db.insert_returning_id(
                """
                INSERT INTO downloads (
                    request_id, media_item_id, episode_id, season_number,
                    torrent_hash, title, category, indexer, quality,
                    state, progress, is_seeding, content_path, save_path,
                    retry_count, error_message, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    request_id,
                    media_item_id,
                    episode_id,
                    season_number,
                    normalized_hash,
                    title,
                    category,
                    indexer,
                    quality,
                    state,
                    float(progress),
                    1 if is_seeding else 0,
                    content_path,
                    save_path,
                    error_message,
                    now,
                    now,
                ),
            )
            created = self.get_download(download_id)
            assert created is not None
            return created

        return (
            self.update_download(
                int(existing["id"]),
                state=state,
                progress=float(progress),
                is_seeding=is_seeding,
                content_path=content_path or existing["content_path"],
                save_path=save_path or existing["save_path"],
                error_message=error_message,
            )
            or existing
        )

    def get_download(self, download_id: int) -> dict[str, Any] | None:
        return self.db.fetchone(
            """
            SELECT d.*, m.title AS media_title, m.media_type
            FROM downloads d
            JOIN media_items m ON m.id = d.media_item_id
            WHERE d.id = ?
            """,
            (download_id,),
        )

    def get_download_by_hash(self, torrent_hash: str) -> dict[str, Any] | None:
        return self.db.fetchone(
            """
            SELECT d.*, m.title AS media_title, m.media_type
            FROM downloads d
            JOIN media_items m ON m.id = d.media_item_id
            WHERE d.torrent_hash = ?
            """,
            (torrent_hash.strip().lower(),),
        )

    def list_downloads(
        self, *, states: list[str] | None = None, media_item_id: int | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if states:
            placeholders = ", ".join(["?"] * len(states))
            clauses.append(f"d.state IN ({placeholders})")
            params.extend(states)
        if media_item_id is not None:
            clauses.append("d.media_item_id = ?")
            params.append(media_item_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return self.db.fetchall(
            f"""
            SELECT d.*, m.title AS media_title, m.media_type
            FROM downloads d
            JOIN media_items m ON m.id = d.media_item_id
            {where_sql}
            ORDER BY d.updated_at DESC, d.id DESC
            """,
            tuple(params),
        )

    def update_download(self, download_id: int, **fields: Any) -> dict[str, Any] | None:
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in _DOWNLOAD_UPDATE_FIELDS:
                raise ValueError(f"Invalid downloads update field: {key}")
            if key == "is_seeding":
                value = 1 if value else 0
            assignments.append(f"{key} = ?")
            params.append(value)

        if not assignments:
            return self.get_download(download_id)

        assignments.append("updated_at = ?")
        params.append(utcnow_iso())
        params.append(download_id)

        self.db.execute(
            f"UPDATE downloads SET {', '.join(assignments)} WHERE id = ?",
            tuple(params),
        )
        return self.get_download(download_id)

    def rebind_download_hash(self, download_id: int, new_hash: str) -> dict[str, Any] | None:
        normalized = new_hash.strip().lower()
        if not normalized:
            return self.get_download(download_id)
        existing = self.get_download_by_hash(normalized)
        if existing is not None and int(existing["id"]) != download_id:
            return existing
        return self.update_download(download_id, torrent_hash=normalized)

    def delete_download(self, download_id: int) -> bool:
        return self.db.execute("DELETE FROM downloads WHERE id = ?", (download_id,)) > 0

    # ------------------------------------------------------------------
    # Import Records
    # ------------------------------------------------------------------

    def record_import(
        self,
        *,
        media_item_id: int,
        source_path: str,
        destination_path: str,
        import_mode: str,
        status: str,
        download_id: int | None = None,
        episode_id: int | None = None,
        source_inode: str = "",
        source_size: int = 0,
        error_message: str = "",
    ) -> dict[str, Any]:
        existing = self.db.fetchone(
            "SELECT * FROM import_records WHERE source_path = ? AND destination_path = ?",
            (source_path, destination_path),
        )
        now = utcnow_iso()
        if existing is None:
            record_id = self.db.insert_returning_id(
                """
                INSERT INTO import_records (
                    download_id, media_item_id, episode_id,
                    source_path, source_inode, source_size, destination_path,
                    import_mode, status, error_message, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    download_id,
                    media_item_id,
                    episode_id,
                    source_path,
                    source_inode,
                    source_size,
                    destination_path,
                    import_mode,
                    status,
                    error_message,
                    now,
                ),
            )
            row = self.db.fetchone("SELECT * FROM import_records WHERE id = ?", (record_id,))
            assert row is not None
            return row

        self.db.execute(
            """
            UPDATE import_records
            SET download_id = COALESCE(?, download_id),
                episode_id = COALESCE(?, episode_id),
                source_inode = ?,
                source_size = ?,
                import_mode = ?,
                status = ?,
                error_message = ?
            WHERE id = ?
            """,
            (
                download_id,
                episode_id,
                source_inode,
                source_size,
                import_mode,
                status,
                error_message,
                int(existing["id"]),
            ),
        )
        updated = self.db.fetchone(
            "SELECT * FROM import_records WHERE id = ?", (int(existing["id"]),)
        )
        assert updated is not None
        return updated

    def find_successful_import(
        self, source_path: str, destination_path: str
    ) -> dict[str, Any] | None:
        return self.db.fetchone(
            """
            SELECT * FROM import_records
            WHERE source_path = ? AND destination_path = ? AND status IN ('succeeded', 'skipped')
            """,
            (source_path, destination_path),
        )

    def find_successful_import_by_inode(
        self, source_inode: str, destination_path: str
    ) -> dict[str, Any] | None:
        if not source_inode:
            return None
        return self.db.fetchone(
            """
            SELECT * FROM import_records
            WHERE source_inode = ? AND destination_path = ? AND status IN ('succeeded', 'skipped')
            """,
            (source_inode, destination_path),
        )

    def list_import_records(
        self, *, limit: int = 100, download_id: int | None = None
    ) -> list[dict[str, Any]]:
        if download_id is not None:
            return self.db.fetchall(
                """
                SELECT r.*, m.title AS media_title, m.media_type
                FROM import_records r
                JOIN media_items m ON m.id = r.media_item_id
                WHERE r.download_id = ?
                ORDER BY r.created_at DESC, r.id DESC
                LIMIT ?
                """,
                (download_id, limit),
            )
        return self.db.fetchall(
            """
            SELECT r.*, m.title AS media_title, m.media_type
            FROM import_records r
            JOIN media_items m ON m.id = r.media_item_id
            ORDER BY r.created_at DESC, r.id DESC
            LIMIT ?
            """,
            (limit,),
        )

    # ------------------------------------------------------------------
    # Settings & Metadata Cache
    # ------------------------------------------------------------------

    def get_all_settings(self) -> dict[str, str]:
        rows = self.db.fetchall("SELECT key, value FROM app_settings")
        return {str(r["key"]): str(r["value"]) for r in rows}

    def set_setting(self, key: str, value: str) -> None:
        now = utcnow_iso()
        existing = self.db.fetchone("SELECT key FROM app_settings WHERE key = ?", (key,))
        if existing is None:
            self.db.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
                (key, value, now),
            )
        else:
            self.db.execute(
                "UPDATE app_settings SET value = ?, updated_at = ? WHERE key = ?",
                (value, now, key),
            )

    def get_cache(self, cache_key: str) -> dict[str, Any] | list[Any] | None:
        row = self.db.fetchone(
            "SELECT payload_json, expires_at FROM metadata_cache WHERE cache_key = ?",
            (cache_key,),
        )
        if row is None:
            return None
        try:
            expires_at = datetime.fromisoformat(str(row["expires_at"]))
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) >= expires_at:
                self.db.execute("DELETE FROM metadata_cache WHERE cache_key = ?", (cache_key,))
                return None
            return json.loads(str(row["payload_json"]))
        except Exception:
            return None

    def purge_expired_cache(self) -> int:
        """Delete expired metadata_cache rows; returns how many were removed.

        expires_at is always written by set_cache as a UTC isoformat() string, which
        sorts chronologically as text, so a string comparison works on both backends.
        """
        now = datetime.now(timezone.utc).isoformat()
        return self.db.execute("DELETE FROM metadata_cache WHERE expires_at <= ?", (now,))

    def set_cache(self, cache_key: str, payload: Any, ttl_seconds: int) -> None:
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat()
        payload_json = json.dumps(payload)
        existing = self.db.fetchone(
            "SELECT cache_key FROM metadata_cache WHERE cache_key = ?",
            (cache_key,),
        )
        if existing is None:
            self.db.execute(
                "INSERT INTO metadata_cache (cache_key, payload_json, expires_at) VALUES (?, ?, ?)",
                (cache_key, payload_json, expires_at),
            )
        else:
            self.db.execute(
                "UPDATE metadata_cache SET payload_json = ?, expires_at = ? WHERE cache_key = ?",
                (payload_json, expires_at, cache_key),
            )
