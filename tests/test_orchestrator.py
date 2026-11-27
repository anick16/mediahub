"""End-to-end vertical-slice orchestrator tests with mocked Jellyfin and qBittorrent."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from mediahub.config import RuntimeConfigManager, Settings
from mediahub.db.repository import MediaRepository
from mediahub.integrations.jellyfin import JellyfinError
from mediahub.integrations.qbittorrent import extract_magnet_hash
from mediahub.models.schemas import CreateRequestPayload
from mediahub.providers.indexers import MockIndexer
from mediahub.providers.metadata import MockMetadataProvider
from mediahub.services.orchestrator import MediaOrchestrator


class FakeJellyfin:
    def __init__(self) -> None:
        self.movies: list[dict[str, Any]] = []
        self.series: list[dict[str, Any]] = []
        self.episodes: list[dict[str, Any]] = []
        self.refresh_calls: list[str | None] = []
        self.fail_refresh = False

    @property
    def is_configured(self) -> bool:
        return True

    async def ping(self) -> dict[str, Any]:
        return {"ServerName": "FakeJF", "Version": "10.9"}

    async def list_movies(self) -> list[dict[str, Any]]:
        return list(self.movies)

    async def list_series(self) -> list[dict[str, Any]]:
        return list(self.series)

    async def list_episodes(self, series_id: str | None = None) -> list[dict[str, Any]]:
        return list(self.episodes)

    async def refresh_library(self, item_id: str | None = None) -> None:
        self.refresh_calls.append(item_id)
        if self.fail_refresh:
            raise JellyfinError("Simulated Jellyfin timeout")

    @staticmethod
    def extract_tmdb_id(item: dict[str, Any]) -> int | None:
        val = (item.get("ProviderIds") or {}).get("Tmdb")
        return int(val) if val is not None and str(val).isdigit() else None

    @staticmethod
    def extract_imdb_id(item: dict[str, Any]) -> str | None:
        return (item.get("ProviderIds") or {}).get("Imdb")

    @staticmethod
    def extract_tvdb_id(item: dict[str, Any]) -> int | None:
        val = (item.get("ProviderIds") or {}).get("Tvdb")
        return int(val) if val is not None and str(val).isdigit() else None


class FakeQBittorrent:
    def __init__(self) -> None:
        self.categories: set[str] = set()
        self.torrents: dict[str, dict[str, Any]] = {}
        self.deleted_torrents: list[tuple[str, bool]] = []

    @property
    def is_configured(self) -> bool:
        return True

    async def ping(self) -> dict[str, Any]:
        return {"version": "v4.6"}

    async def ensure_category(self, category: str, save_path: str | None = None) -> None:
        self.categories.add(category)

    async def add_torrent(
        self,
        url_or_magnet: str,
        category: str,
        tags: list[str] | None = None,
        save_path: str | None = None,
    ) -> None:
        thash = extract_magnet_hash(url_or_magnet) or "deadbeef" * 5
        self.torrents[thash] = {
            "hash": thash,
            "name": url_or_magnet,
            "category": category,
            "state": "downloading",
            "progress": 0.25,
            "amount_left": 1000,
            "content_path": "",
            "save_path": "",
        }

    async def list_torrents(
        self,
        *,
        category: str | None = None,
        tag: str | None = None,
        hashes: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        items = list(self.torrents.values())
        if category:
            items = [i for i in items if i["category"] == category]
        if hashes:
            wanted = {h.lower() for h in hashes}
            items = [i for i in items if i["hash"].lower() in wanted]
        return items

    async def delete_torrent(self, torrent_hash: str, delete_files: bool = False) -> None:
        self.deleted_torrents.append((torrent_hash.lower(), delete_files))  # type: ignore[attr-defined]
        self.torrents.pop(torrent_hash.lower(), None)


@pytest.mark.asyncio
async def test_movie_vertical_slice_hardlink_and_idempotency(
    media_dirs: dict[str, Path],
    test_settings: Settings,
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    jf = FakeJellyfin()
    qbit = FakeQBittorrent()
    orch = MediaOrchestrator(
        repo,
        config_manager,
        metadata_provider=MockMetadataProvider(),
        indexer_provider=MockIndexer(),
        jellyfin_client=jf,  # type: ignore[arg-type]
        qbit_client=qbit,  # type: ignore[arg-type]
    )

    # 1. Discover & create request (manual approval first)
    search_hits = await orch.discover_search("Dune", media_type="movie")
    assert search_hits[0].availability == "missing"

    req = await orch.create_request(
        CreateRequestPayload(media_type="movie", tmdb_id=693134, quality_profile="1080p")
    )
    assert req.status == "pending"

    # 2. Approve -> searches MockIndexer & sends to qBittorrent
    approved = await orch.approve_request(req.id, approved_by="tester")
    assert approved.status == "downloading"
    assert len(qbit.torrents) == 1
    thash = next(iter(qbit.torrents))
    assert "mediahub-movies" in qbit.categories

    # 3. Poll while still downloading
    poll1 = await orch.poll_downloads_and_import()
    assert poll1["polled"] == 1
    assert poll1["imported"] == 0

    # 4. Complete download while actively seeding ('uploading')
    dl_dir = media_dirs["downloads"] / "Dune.Part.Two.2024.1080p"
    dl_dir.mkdir(parents=True)
    src_video = dl_dir / "Dune.Part.Two.2024.1080p.WEB-DL.mkv"
    src_video.write_bytes(b"dune-part-two-video-stream")

    qbit.torrents[thash].update(
        {
            "state": "uploading",
            "progress": 1.0,
            "amount_left": 0,
            "content_path": str(dl_dir),
            "save_path": str(media_dirs["downloads"]),
        }
    )

    poll2 = await orch.poll_downloads_and_import()
    assert poll2["imported"] == 1
    assert len(jf.refresh_calls) == 1

    expected_dest = (
        media_dirs["movies"]
        / "Dune - Part Two (2024)"
        / "Dune - Part Two (2024) - 1080p.mkv"
    )
    assert expected_dest.exists()
    assert src_video.exists()
    assert os.stat(src_video).st_ino == os.stat(expected_dest).st_ino

    # 5. Second poll is idempotent (already imported)
    poll3 = await orch.poll_downloads_and_import()
    assert poll3["imported"] == 0
    assert len(repo.list_import_records()) == 1

    # 6. Jellyfin sync reflects available in Discover
    jf.movies.append(
        {
            "Id": "jf-dune2",
            "Name": "Dune: Part Two",
            "ProductionYear": 2024,
            "ProviderIds": {"Tmdb": "693134"},
            "Path": str(expected_dest),
        }
    )
    await orch.sync_jellyfin_library()
    refreshed_hits = await orch.discover_search("Dune", media_type="movie")
    assert refreshed_hits[0].availability == "available"


@pytest.mark.asyncio
async def test_tv_season_pack_atomic_move_and_jellyfin_failure_resilience(
    media_dirs: dict[str, Path],
    test_settings: Settings,
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    # Enable auto-approve
    config_manager.update({"auto_approve_requests": True})

    jf = FakeJellyfin()
    jf.fail_refresh = True  # Jellyfin refresh errors must NOT fail import
    qbit = FakeQBittorrent()
    orch = MediaOrchestrator(
        repo,
        config_manager,
        metadata_provider=MockMetadataProvider(),
        indexer_provider=MockIndexer(),
        jellyfin_client=jf,  # type: ignore[arg-type]
        qbit_client=qbit,  # type: ignore[arg-type]
    )

    # Request Season 1 of Severance (tmdb 95396, 3 episodes in mock catalog)
    req = await orch.create_request(
        CreateRequestPayload(
            media_type="tv",
            tmdb_id=95396,
            seasons=[1],
            quality_profile="1080p",
        )
    )
    assert req.status == "downloading"
    assert len(qbit.torrents) == 1
    thash = next(iter(qbit.torrents))

    # Populate season pack files and mark torrent stopped/completed ('pausedUP', non-seeding)
    pack_dir = media_dirs["downloads"] / "Severance.S01.1080p"
    pack_dir.mkdir(parents=True)
    ep1 = pack_dir / "Severance.S01E01.1080p.mkv"
    ep2 = pack_dir / "Severance.S01E02.1080p.mkv"
    ep3 = pack_dir / "Severance.S01E03.1080p.mkv"
    for f in (ep1, ep2, ep3):
        f.write_bytes(b"episode-bytes-" + f.name.encode())

    qbit.torrents[thash].update(
        {
            "state": "pausedUP",
            "progress": 1.0,
            "amount_left": 0,
            "content_path": str(pack_dir),
            "save_path": str(media_dirs["downloads"]),
        }
    )

    poll_res = await orch.poll_downloads_and_import()
    assert poll_res["imported"] == 1
    assert poll_res["failed"] == 0
    assert len(jf.refresh_calls) == 1

    # Verify files were atomically moved (not seeding -> source deleted) into TV library structure
    for idx in (1, 2, 3):
        dest = (
            media_dirs["tv"]
            / "Severance"
            / "Season 01"
            / f"Severance - S01E0{idx}.mkv"
        )
        assert dest.exists()
    assert not ep1.exists()
    assert not ep2.exists()
    assert not ep3.exists()

    detail = orch.get_library_detail(req.media_item_id)
    s1 = [s for s in detail.seasons if s.season_number == 1][0]
    assert s1.status == "available"
    assert all(ep.status == "available" for ep in s1.episodes)
    req_after = repo.get_request(req.id)
    assert req_after is not None and req_after["status"] == "completed"


@pytest.mark.asyncio
async def test_jellyfin_sync_marks_existing_media_available(
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    jf = FakeJellyfin()
    jf.movies.append(
        {
            "Id": "jf-inception",
            "Name": "Inception",
            "ProductionYear": 2010,
            "ProviderIds": {"Tmdb": "27205"},
            "Path": "/data/media/movies/Inception (2010)/Inception (2010) - 1080p.mkv",
        }
    )
    jf.series.append(
        {
            "Id": "jf-andor",
            "Name": "Andor",
            "ProductionYear": 2022,
            "ProviderIds": {"Tmdb": "83867"},
        }
    )
    jf.episodes.append(
        {
            "Id": "jf-andor-s1e1",
            "SeriesId": "jf-andor",
            "ParentIndexNumber": 1,
            "IndexNumber": 1,
            "Name": "Kassa",
            "Path": "/data/media/tv/Andor/Season 01/Andor - S01E01.mkv",
        }
    )

    orch = MediaOrchestrator(
        repo,
        config_manager,
        metadata_provider=MockMetadataProvider(),
        indexer_provider=MockIndexer(),
        jellyfin_client=jf,  # type: ignore[arg-type]
    )

    summary = await orch.sync_jellyfin_library()
    assert summary["movies_synced"] == 1
    assert summary["episodes_synced"] == 1

    trending = await orch.discover_trending("all")
    by_tmdb = {(item.media_type, item.tmdb_id): item for item in trending}
    assert by_tmdb[("movie", 27205)].availability == "available"
    assert by_tmdb[("movie", 693134)].availability == "missing"

    eps = await orch.discover_season(83867, 1)
    ep1 = [e for e in eps if e.episode_number == 1][0]
    ep2 = [e for e in eps if e.episode_number == 2][0]
    assert ep1.availability == "available"
    assert ep2.availability == "missing"


@pytest.mark.asyncio
async def test_jellyfin_sync_completes_active_requests_and_matches_original_title(
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    media = repo.upsert_media_item(
        media_type="movie",
        tmdb_id=496243,
        title="Parasite",
        year=2019,
        status="downloading",
    )
    req = repo.create_request(
        media_item_id=int(media["id"]),
        requested_by="admin",
        scope="movie",
        quality_profile="1080p",
        status="downloading",
        notes="Sent to qBittorrent",
    )

    jf = FakeJellyfin()
    jf.movies.append(
        {
            "Id": "jf-parasite",
            "Name": "기생충",
            "OriginalTitle": "Parasite",
            "ProductionYear": 2019,
            "ProviderIds": {},
            "Path": "/media/Movies/mediahub-movies/Parasite (2019)/Parasite.mp4",
        }
    )

    orch = MediaOrchestrator(
        repo,
        config_manager,
        metadata_provider=MockMetadataProvider(),
        indexer_provider=MockIndexer(),
        jellyfin_client=jf,  # type: ignore[arg-type]
    )

    summary = await orch.sync_jellyfin_library()
    assert summary["movies_synced"] == 1

    refreshed_media = repo.get_media_item(int(media["id"]))
    assert refreshed_media is not None
    assert refreshed_media["status"] == "available"
    assert refreshed_media["jellyfin_item_id"] == "jf-parasite"

    refreshed_req = repo.get_request(int(req["id"]))
    assert refreshed_req is not None
    assert refreshed_req["status"] == "completed"
    assert refreshed_req["notes"] == "Available in Jellyfin"


@pytest.mark.asyncio
async def test_poll_downloads_rebinds_hash_via_media_tag(
    media_dirs: dict[str, Path],
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    media = repo.upsert_media_item(
        media_type="movie",
        tmdb_id=496243,
        title="Parasite",
        year=2019,
        status="downloading",
        root_folder=str(media_dirs["movies"]),
    )
    media_id = int(media["id"])
    req = repo.create_request(
        media_item_id=media_id,
        requested_by="admin",
        scope="movie",
        quality_profile="1080p",
        status="downloading",
        notes="Sent to qBittorrent",
    )
    synthetic_hash = "0" * 40
    dl = repo.upsert_download(
        request_id=int(req["id"]),
        media_item_id=media_id,
        torrent_hash=synthetic_hash,
        title="Parasite.2019.1080p.BluRay",
        category="mediahub-movies",
        indexer="Prowlarr",
        quality="1080p",
        state="queued",
    )

    dl_dir = media_dirs["downloads"] / "Parasite (2019) [BluRay] [1080p]"
    dl_dir.mkdir(parents=True)
    src_video = dl_dir / "Parasite.2019.1080p.BluRay.mp4"
    src_video.write_bytes(b"parasite-video-bytes")

    real_hash = "a1b2c3d4" * 5
    qbit = FakeQBittorrent()
    qbit.torrents[real_hash] = {
        "hash": real_hash,
        "name": "Parasite (2019) [BluRay] [1080p]",
        "category": "mediahub-movies",
        "tags": f"mediahub, media-{media_id}",
        "state": "uploading",
        "progress": 1.0,
        "amount_left": 0,
        "content_path": str(dl_dir),
        "save_path": str(media_dirs["downloads"]),
    }

    jf = FakeJellyfin()
    orch = MediaOrchestrator(
        repo,
        config_manager,
        metadata_provider=MockMetadataProvider(),
        indexer_provider=MockIndexer(),
        jellyfin_client=jf,  # type: ignore[arg-type]
        qbit_client=qbit,  # type: ignore[arg-type]
    )

    poll = await orch.poll_downloads_and_import()
    assert poll["polled"] == 1
    assert poll["imported"] == 1

    rebound_dl = repo.get_download(int(dl["id"]))
    assert rebound_dl is not None
    assert rebound_dl["torrent_hash"] == real_hash
    assert rebound_dl["state"] == "imported"

    refreshed_media = repo.get_media_item(media_id)
    assert refreshed_media is not None
    assert refreshed_media["status"] == "available"

    refreshed_req = repo.get_request(int(req["id"]))
    assert refreshed_req is not None
    assert refreshed_req["status"] == "completed"


@pytest.mark.asyncio
async def test_poll_downloads_marks_disappeared_torrent_removed(
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    avail_movie = repo.upsert_media_item(
        media_type="movie",
        tmdb_id=496243,
        title="Parasite",
        year=2019,
        status="available",
    )
    avail_req = repo.create_request(
        media_item_id=int(avail_movie["id"]),
        requested_by="admin",
        scope="movie",
        quality_profile="1080p",
        status="downloading",
    )
    dl_avail = repo.upsert_download(
        request_id=int(avail_req["id"]),
        media_item_id=int(avail_movie["id"]),
        torrent_hash="1" * 40,
        title="Parasite.2019.1080p.BRRip",
        category="mediahub-movies",
        quality="1080p",
        state="downloading",
        progress=0.99,
    )

    pending_movie = repo.upsert_media_item(
        media_type="movie",
        tmdb_id=111,
        title="Scarface",
        year=1983,
        status="downloading",
    )
    dl_stalled = repo.upsert_download(
        media_item_id=int(pending_movie["id"]),
        torrent_hash="2" * 40,
        title="Scarface.1983.1080p.REMUX",
        category="mediahub-movies",
        quality="1080p",
        state="stalled",
        progress=0.0,
    )

    orch = MediaOrchestrator(
        repo,
        config_manager,
        metadata_provider=MockMetadataProvider(),
        indexer_provider=MockIndexer(),
        jellyfin_client=FakeJellyfin(),  # type: ignore[arg-type]
        qbit_client=FakeQBittorrent(),  # type: ignore[arg-type]
    )

    # Inside grace period, freshly queued/active rows stay untouched
    grace_res = await orch.poll_downloads_and_import(missing_grace_seconds=60.0)
    assert grace_res["removed"] == 0

    # Once past grace period, torrents absent from qBittorrent become 'removed'
    poll_res = await orch.poll_downloads_and_import(missing_grace_seconds=0.0)
    assert poll_res["removed"] == 2

    row1 = repo.get_download(int(dl_avail["id"]))
    assert row1 is not None
    assert row1["state"] == "removed"
    assert row1["error_message"] == "Removed from qBittorrent (available in library)"

    row2 = repo.get_download(int(dl_stalled["id"]))
    assert row2 is not None
    assert row2["state"] == "removed"
    assert row2["error_message"] == "Removed from qBittorrent before import"

    done_req = repo.get_request(int(avail_req["id"]))
    assert done_req is not None
    assert done_req["status"] == "completed"


@pytest.mark.asyncio
async def test_poll_downloads_imports_auto_removed_torrent_from_disk(
    media_dirs: dict[str, Path],
    tmp_path: Path,
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    downloads = media_dirs["downloads"]
    movies = media_dirs["movies"]

    orch = MediaOrchestrator(
        repo,
        config_manager,
        metadata_provider=MockMetadataProvider(),
        indexer_provider=MockIndexer(),
        jellyfin_client=FakeJellyfin(),  # type: ignore[arg-type]
        qbit_client=FakeQBittorrent(),  # type: ignore[arg-type]
    )

    # (a) Auto-removed at 98% after finishing on disk inside downloads_root -> auto-imports via move
    m_ok = repo.upsert_media_item(
        media_type="movie",
        tmdb_id=501,
        title="AutoRemovedOk",
        year=2025,
        status="downloading",
        root_folder=str(movies),
    )
    req_ok = repo.create_request(
        media_item_id=int(m_ok["id"]),
        requested_by="admin",
        scope="movie",
        quality_profile="1080p",
        status="downloading",
    )
    dir_ok = downloads / "AutoRemovedOk.2025.1080p"
    dir_ok.mkdir(parents=True)
    vid_ok = dir_ok / "AutoRemovedOk.2025.1080p.mkv"
    vid_ok.write_bytes(b"finished-video-data")
    dl_ok = repo.upsert_download(
        request_id=int(req_ok["id"]),
        media_item_id=int(m_ok["id"]),
        torrent_hash="a" * 40,
        title="AutoRemovedOk.2025.1080p",
        category="mediahub-movies",
        quality="1080p",
        state="downloading",
        progress=0.98,
        content_path=str(dir_ok),
        save_path=str(downloads),
    )

    # (b) Moved from incomplete subdir into save_path/<name> before disappearing from qBittorrent
    m_moved = repo.upsert_media_item(
        media_type="movie",
        tmdb_id=502,
        title="MovedOnComplete",
        year=2024,
        status="downloading",
        root_folder=str(movies),
    )
    req_moved = repo.create_request(
        media_item_id=int(m_moved["id"]),
        requested_by="admin",
        scope="movie",
        quality_profile="1080p",
        status="downloading",
    )
    incomplete_dir = downloads / "incomplete" / "MovedOnComplete.2024.1080p"
    complete_dir = downloads / "MovedOnComplete.2024.1080p"
    complete_dir.mkdir(parents=True)
    vid_moved = complete_dir / "MovedOnComplete.2024.1080p.mp4"
    vid_moved.write_bytes(b"moved-video-data")
    dl_moved = repo.upsert_download(
        request_id=int(req_moved["id"]),
        media_item_id=int(m_moved["id"]),
        torrent_hash="b" * 40,
        title="MovedOnComplete.2024.1080p",
        category="mediahub-movies",
        quality="1080p",
        state="downloading",
        progress=0.97,
        content_path=str(incomplete_dir),
        save_path=str(downloads),
    )

    # (c) Partial .!qB file still present -> do not import, record diagnostic
    m_partial = repo.upsert_media_item(
        media_type="movie",
        tmdb_id=503,
        title="StillPartial",
        year=2025,
        status="downloading",
        root_folder=str(movies),
    )
    dir_partial = downloads / "StillPartial.2025.1080p"
    dir_partial.mkdir(parents=True)
    (dir_partial / "StillPartial.2025.1080p.mkv.!qB").write_bytes(b"partial-bytes")
    dl_partial = repo.upsert_download(
        media_item_id=int(m_partial["id"]),
        torrent_hash="c" * 40,
        title="StillPartial.2025.1080p",
        category="mediahub-movies",
        quality="1080p",
        state="downloading",
        progress=0.98,
        content_path=str(dir_partial),
        save_path=str(downloads),
    )

    # (d) Content path outside downloads_root -> do not import, surface actionable message
    m_outside = repo.upsert_media_item(
        media_type="movie",
        tmdb_id=504,
        title="OutsideRoot",
        year=2023,
        status="downloading",
        root_folder=str(movies),
    )
    outside_dir = tmp_path / "elsewhere" / "OutsideRoot.2023.1080p"
    outside_dir.mkdir(parents=True)
    (outside_dir / "OutsideRoot.2023.1080p.mkv").write_bytes(b"outside-data")
    dl_outside = repo.upsert_download(
        media_item_id=int(m_outside["id"]),
        torrent_hash="d" * 40,
        title="OutsideRoot.2023.1080p",
        category="mediahub-movies",
        quality="1080p",
        state="downloading",
        progress=0.98,
        content_path=str(outside_dir),
        save_path=str(outside_dir.parent),
    )

    # Run with default 60s grace period: high-progress items with content_path don't wait
    poll = await orch.poll_downloads_and_import()
    assert poll["imported"] == 2
    assert poll["removed"] == 2

    # Check (a)
    row_ok = repo.get_download(int(dl_ok["id"]))
    assert row_ok is not None and row_ok["state"] == "imported"
    assert not vid_ok.exists()
    dest_ok = movies / "AutoRemovedOk (2025)" / "AutoRemovedOk (2025) - 1080p.mkv"
    assert dest_ok.exists()
    assert repo.get_media_item(int(m_ok["id"]))["status"] == "available"  # type: ignore[index]
    assert repo.get_request(int(req_ok["id"]))["status"] == "completed"  # type: ignore[index]

    # Check (b)
    row_moved = repo.get_download(int(dl_moved["id"]))
    assert row_moved is not None and row_moved["state"] == "imported"
    assert not vid_moved.exists()
    dest_moved = movies / "MovedOnComplete (2024)" / "MovedOnComplete (2024) - 1080p.mp4"
    assert dest_moved.exists()
    assert repo.get_media_item(int(m_moved["id"]))["status"] == "available"  # type: ignore[index]
    assert repo.get_request(int(req_moved["id"]))["status"] == "completed"  # type: ignore[index]

    assert len(repo.list_import_records()) == 2

    # Check (c)
    row_partial = repo.get_download(int(dl_partial["id"]))
    assert row_partial is not None and row_partial["state"] == "removed"
    assert ".!qB" in row_partial["error_message"]

    # Check (d)
    row_outside = repo.get_download(int(dl_outside["id"]))
    assert row_outside is not None and row_outside["state"] == "removed"
    assert "outside downloads_root" in row_outside["error_message"]


@pytest.mark.asyncio
async def test_multi_root_folders_request_import_sync_and_safe_delete(
    media_dirs: dict[str, Path],
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    kids_movies = media_dirs["root"] / "media" / "kids_movies"
    kids_movies.mkdir(parents=True, exist_ok=True)
    config_manager.update(
        {
            "auto_approve_requests": True,
            "extra_movie_roots": f"Kids Movies={kids_movies}",
        }
    )

    jf = FakeJellyfin()
    qbit = FakeQBittorrent()
    orch = MediaOrchestrator(
        repo,
        config_manager,
        metadata_provider=MockMetadataProvider(),
        indexer_provider=MockIndexer(),
        jellyfin_client=jf,  # type: ignore[arg-type]
        qbit_client=qbit,  # type: ignore[arg-type]
    )

    # 1. Request Dune into extra 'Kids Movies' root folder -> downloads & imports there
    req = await orch.create_request(
        CreateRequestPayload(
            media_type="movie",
            tmdb_id=693134,
            quality_profile="1080p",
            root_folder=str(kids_movies),
        )
    )
    assert req.status == "downloading"
    media = repo.get_media_item(req.media_item_id)
    assert media is not None and media["root_folder"] == str(kids_movies)

    thash = next(iter(qbit.torrents))
    dl_dir = media_dirs["downloads"] / "Dune.Part.Two.2024.1080p"
    dl_dir.mkdir(parents=True)
    src_video = dl_dir / "Dune.Part.Two.2024.1080p.mkv"
    src_sub = dl_dir / "Dune.Part.Two.2024.1080p.en.srt"
    src_video.write_bytes(b"dune-kids-root")
    src_sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")

    qbit.torrents[thash].update(
        {
            "state": "uploading",
            "progress": 1.0,
            "amount_left": 0,
            "content_path": str(dl_dir),
            "save_path": str(media_dirs["downloads"]),
        }
    )

    poll = await orch.poll_downloads_and_import()
    assert poll["imported"] == 1

    expected_dir = kids_movies / "Dune - Part Two (2024)"
    expected_vid = expected_dir / "Dune - Part Two (2024) - 1080p.mkv"
    expected_sub = expected_dir / "Dune - Part Two (2024) - 1080p.en.srt"
    assert expected_vid.exists()
    assert expected_sub.exists()

    # 2. Jellyfin sync assigns matching extra root folder for pre-existing Jellyfin movies
    jf.movies.append(
        {
            "Id": "jf-inception-kids",
            "Name": "Inception",
            "ProductionYear": 2010,
            "ProviderIds": {"Tmdb": "27205"},
            "Path": str(kids_movies / "Inception (2010)" / "Inception (2010).mkv"),
        }
    )
    await orch.sync_jellyfin_library()
    synced_inc = repo.get_media_by_tmdb("movie", 27205)
    assert synced_inc is not None
    assert synced_inc["root_folder"] == str(kids_movies)

    # 3. Safe delete removes video + sidecar + empty folder + qBittorrent torrent + refreshes JF
    jf.refresh_calls.clear()
    del_res = await orch.delete_library_item(
        req.media_item_id,
        delete_files=True,
        delete_torrents=True,
        delete_torrent_files=False,
    )
    assert del_res.deleted is True
    assert set(del_res.deleted_files) == {str(expected_vid), str(expected_sub)}
    assert del_res.deleted_dirs == [str(expected_dir)]
    assert del_res.deleted_torrents == 1
    assert del_res.jellyfin_refreshed is True
    assert not expected_vid.exists()
    assert not expected_dir.exists()
    assert repo.get_media_item(req.media_item_id) is None
    assert (thash, False) in qbit.deleted_torrents
    assert len(jf.refresh_calls) == 1
