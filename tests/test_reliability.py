"""Regression tests for background-job concurrency, event-loop blocking, and crash recovery."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from test_orchestrator import FakeJellyfin, FakeQBittorrent

from mediahub.config import RuntimeConfigManager, Settings
from mediahub.db.repository import MediaRepository
from mediahub.models.schemas import CreateRequestPayload, ReleaseCandidate
from mediahub.providers.indexers import MockIndexer
from mediahub.providers.metadata import MockMetadataProvider
from mediahub.services.orchestrator import MediaOrchestrator


class SlowIndexer(MockIndexer):
    """Mock indexer that yields to the event loop and can fail for chosen titles."""

    def __init__(self, delay: float = 0.05, fail_titles: set[str] | None = None) -> None:
        self.delay = delay
        self.fail_titles = fail_titles or set()
        self.searched: list[str] = []

    async def search_movie(
        self,
        title: str,
        year: int | None = None,
        tmdb_id: int | None = None,
        imdb_id: str | None = None,
    ) -> list[ReleaseCandidate]:
        self.searched.append(title)
        await asyncio.sleep(self.delay)
        if title in self.fail_titles:
            raise RuntimeError(f"boom for {title}")
        return await super().search_movie(title, year=year, tmdb_id=tmdb_id, imdb_id=imdb_id)


def _make_orch(
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
    *,
    indexer: MockIndexer | None = None,
) -> tuple[MediaOrchestrator, FakeQBittorrent]:
    qbit = FakeQBittorrent()
    orch = MediaOrchestrator(
        repo,
        config_manager,
        metadata_provider=MockMetadataProvider(),
        indexer_provider=indexer or MockIndexer(),
        jellyfin_client=FakeJellyfin(),  # type: ignore[arg-type]
        qbit_client=qbit,  # type: ignore[arg-type]
    )
    return orch, qbit


async def _completed_movie_download(
    orch: MediaOrchestrator, qbit: FakeQBittorrent, media_dirs: dict[str, Path]
) -> int:
    """Request, grab, and finish downloading a movie; returns the download id."""
    req = await orch.create_request(CreateRequestPayload(media_type="movie", tmdb_id=693134))
    approved = await orch.approve_request(req.id)
    assert approved.status == "downloading"
    thash = next(iter(qbit.torrents))

    dl_dir = media_dirs["downloads"] / "Dune.Part.Two.2024.1080p"
    dl_dir.mkdir(parents=True)
    (dl_dir / "Dune.Part.Two.2024.1080p.WEB-DL.mkv").write_bytes(b"video")
    qbit.torrents[thash].update(
        {
            "state": "uploading",
            "progress": 1.0,
            "amount_left": 0,
            "content_path": str(dl_dir),
            "save_path": str(media_dirs["downloads"]),
        }
    )
    return int(orch.repo.list_downloads()[0]["id"])


def _slow_import_file(orch: MediaOrchestrator, delay: float) -> list[str]:
    """Wrap importer.import_file with a blocking sleep; returns the list of calling threads."""
    original = orch.importer.import_file
    threads: list[str] = []

    def slow(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.current_thread().name)
        time.sleep(delay)  # simulates a multi-GB cross-filesystem copy
        return original(*args, **kwargs)

    orch.importer.import_file = slow  # type: ignore[method-assign]
    return threads


@pytest.mark.asyncio
async def test_import_does_not_block_event_loop(
    media_dirs: dict[str, Path],
    test_settings: Settings,
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    orch, qbit = _make_orch(repo, config_manager)
    await _completed_movie_download(orch, qbit, media_dirs)
    threads = _slow_import_file(orch, delay=0.5)

    ticks = 0
    stop = asyncio.Event()

    async def ticker() -> None:
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    tick_task = asyncio.create_task(ticker())
    result = await orch.poll_downloads_and_import()
    stop.set()
    await tick_task

    assert result["imported"] == 1
    assert threads and threads[0] != threading.main_thread().name
    # With the import on the loop thread the ticker would be frozen for the full 0.5s.
    assert ticks >= 20


@pytest.mark.asyncio
async def test_concurrent_polls_import_once(
    media_dirs: dict[str, Path],
    test_settings: Settings,
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    orch, qbit = _make_orch(repo, config_manager)
    await _completed_movie_download(orch, qbit, media_dirs)
    threads = _slow_import_file(orch, delay=0.2)

    # Background worker tick and manual "poll downloads" button at the same time
    first, second = await asyncio.gather(
        orch.poll_downloads_and_import(), orch.poll_downloads_and_import()
    )

    assert len(threads) == 1
    assert first["imported"] + second["imported"] == 1
    assert repo.list_downloads()[0]["state"] == "imported"


@pytest.mark.asyncio
async def test_batch_skips_request_rejected_mid_batch(
    test_settings: Settings,
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    indexer = SlowIndexer(delay=0.1)
    orch, qbit = _make_orch(repo, config_manager, indexer=indexer)
    first = await orch.create_request(CreateRequestPayload(media_type="movie", tmdb_id=693134))
    second = await orch.create_request(CreateRequestPayload(media_type="movie", tmdb_id=27205))
    for req in (first, second):
        repo.update_request(req.id, status="approved")

    # The batch processes newest first: 'second' is searching, 'first' is still queued
    # in the batch's stale snapshot when the user rejects it.
    async def reject_queued_request() -> None:
        await asyncio.sleep(0.02)
        assert repo.get_request(second.id)["status"] == "searching"  # type: ignore[index]
        await orch.reject_request(first.id, notes="changed my mind")

    summary, _ = await asyncio.gather(orch.process_approved_requests(), reject_queued_request())

    assert summary["downloading"] == 1
    assert len(qbit.torrents) == 1
    assert repo.get_request(first.id)["status"] == "rejected"  # type: ignore[index]
    assert indexer.searched == ["Inception"]


@pytest.mark.asyncio
async def test_reject_during_search_is_not_overwritten(
    test_settings: Settings,
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    orch, _ = _make_orch(repo, config_manager, indexer=SlowIndexer(delay=0.1))
    req = await orch.create_request(CreateRequestPayload(media_type="movie", tmdb_id=693134))
    repo.update_request(req.id, status="approved")

    async def reject_mid_search() -> None:
        await asyncio.sleep(0.02)
        await orch.reject_request(req.id, notes="no thanks")

    await asyncio.gather(orch.process_approved_requests(), reject_mid_search())

    assert repo.get_request(req.id)["status"] == "rejected"  # type: ignore[index]


@pytest.mark.asyncio
async def test_batch_continues_after_unexpected_error(
    test_settings: Settings,
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    indexer = SlowIndexer(delay=0.0, fail_titles={"Dune: Part Two"})
    orch, qbit = _make_orch(repo, config_manager, indexer=indexer)
    bad = await orch.create_request(CreateRequestPayload(media_type="movie", tmdb_id=693134))
    good = await orch.create_request(CreateRequestPayload(media_type="movie", tmdb_id=27205))
    for req in (bad, good):
        repo.update_request(req.id, status="approved")

    summary = await orch.process_approved_requests()

    assert summary["errors"] == 1
    assert summary["downloading"] == 1
    bad_row = repo.get_request(bad.id)
    assert bad_row is not None
    assert bad_row["status"] == "approved"  # not stranded in 'searching'
    assert "boom" in bad_row["notes"]
    assert repo.get_request(good.id)["status"] == "downloading"  # type: ignore[index]


@pytest.mark.asyncio
async def test_unexpected_import_error_marks_download_failed(
    media_dirs: dict[str, Path],
    test_settings: Settings,
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    orch, qbit = _make_orch(repo, config_manager)
    await _completed_movie_download(orch, qbit, media_dirs)

    def explode(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("unexpected importer bug")

    orch.importer.import_file = explode  # type: ignore[method-assign]
    result = await orch.poll_downloads_and_import()

    assert result["failed"] == 1
    dl = repo.list_downloads()[0]
    assert dl["state"] == "failed"
    assert "unexpected importer bug" in dl["error_message"]


@pytest.mark.asyncio
async def test_recover_interrupted_work_after_restart(
    media_dirs: dict[str, Path],
    test_settings: Settings,
    repo: MediaRepository,
    config_manager: RuntimeConfigManager,
) -> None:
    orch, qbit = _make_orch(repo, config_manager)
    download_id = await _completed_movie_download(orch, qbit, media_dirs)
    other = await orch.create_request(CreateRequestPayload(media_type="movie", tmdb_id=27205))

    # Simulate a crash mid-import and mid-search
    repo.update_download(download_id, state="importing")
    repo.update_request(other.id, status="searching")

    restarted, _ = _make_orch(repo, config_manager)
    restarted._override_qbit = qbit  # same qBittorrent instance survives the restart
    assert restarted.recover_interrupted_work() == {"downloads_reset": 1, "requests_reset": 1}
    assert repo.get_download(download_id)["state"] == "completed"  # type: ignore[index]
    assert repo.get_request(other.id)["status"] == "approved"  # type: ignore[index]

    poll = await restarted.poll_downloads_and_import()
    assert poll["imported"] == 1
    processed = await restarted.process_approved_requests()
    assert processed["downloading"] == 1
