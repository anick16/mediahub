"""Bounded TMDB caching: expired DB rows are purged and the in-memory cache is capped."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from mediahub.config import RuntimeConfigManager
from mediahub.db.repository import MediaRepository
from mediahub.providers.metadata import MockMetadataProvider, TMDBClient
from mediahub.services.orchestrator import MediaOrchestrator


def _cache_keys(repo: MediaRepository) -> set[str]:
    return {r["cache_key"] for r in repo.db.fetchall("SELECT cache_key FROM metadata_cache")}


def test_purge_expired_cache_removes_only_expired_rows(repo: MediaRepository) -> None:
    repo.set_cache("fresh", {"v": 1}, ttl_seconds=3600)
    repo.set_cache("stale", {"v": 2}, ttl_seconds=3600)
    past = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    repo.db.execute("UPDATE metadata_cache SET expires_at = ? WHERE cache_key = ?", (past, "stale"))

    assert repo.purge_expired_cache() == 1
    assert _cache_keys(repo) == {"fresh"}
    assert repo.get_cache("fresh") == {"v": 1}
    assert repo.purge_expired_cache() == 0


def test_purge_handles_timestamps_without_microseconds(repo: MediaRepository) -> None:
    # isoformat() omits microseconds when they are zero; text ordering must still hold
    now = datetime.now(timezone.utc)
    whole_second_past = (now - timedelta(seconds=2)).replace(microsecond=0).isoformat()
    whole_second_future = (now + timedelta(seconds=2)).replace(microsecond=0).isoformat()
    for key, expires in (("old", whole_second_past), ("new", whole_second_future)):
        repo.db.execute(
            "INSERT INTO metadata_cache (cache_key, payload_json, expires_at) VALUES (?, ?, ?)",
            (key, "{}", expires),
        )

    assert repo.purge_expired_cache() == 1
    assert _cache_keys(repo) == {"new"}


@pytest.mark.asyncio
async def test_orchestrator_purge_expired_cache(
    repo: MediaRepository, config_manager: RuntimeConfigManager
) -> None:
    orch = MediaOrchestrator(repo, config_manager, metadata_provider=MockMetadataProvider())
    repo.set_cache("stale", {"v": 1}, ttl_seconds=3600)
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    repo.db.execute("UPDATE metadata_cache SET expires_at = ?", (past,))

    assert await orch.purge_expired_cache() == {"removed": 1}
    assert _cache_keys(repo) == set()


def test_in_memory_cache_is_bounded() -> None:
    client = TMDBClient("dummy-key", mem_cache_max_entries=3)
    for i in range(10):
        client._set_cached(f"search-{i}", {"i": i}, ttl_seconds=3600)

    assert len(client._mem_cache) == 3
    # Oldest insertions are evicted first; the most recent ones survive
    assert list(client._mem_cache) == ["search-7", "search-8", "search-9"]
    assert client._get_cached("search-9") == {"i": 9}
    assert client._get_cached("search-0") is None


def test_in_memory_cache_evicts_expired_before_live_entries() -> None:
    client = TMDBClient("dummy-key", mem_cache_max_entries=3)
    client._set_cached("live-old", {"v": 1}, ttl_seconds=3600)
    client._set_cached("expired", {"v": 2}, ttl_seconds=3600)
    client._set_cached("live-new", {"v": 3}, ttl_seconds=3600)
    expires_at, payload = client._mem_cache["expired"]
    client._mem_cache["expired"] = (0.0, payload)

    client._set_cached("incoming", {"v": 4}, ttl_seconds=3600)

    assert set(client._mem_cache) == {"live-old", "live-new", "incoming"}
