"""Shared pytest fixtures for MediaHub unit and integration tests."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

import pytest

from mediahub.config import RuntimeConfigManager, Settings
from mediahub.db.connection import Database
from mediahub.db.repository import MediaRepository


@pytest.fixture()
def media_dirs(tmp_path: Path) -> dict[str, Path]:
    downloads = tmp_path / "downloads"
    movies = tmp_path / "media" / "movies"
    tv = tmp_path / "media" / "tv"
    config = tmp_path / "config"
    for d in (downloads, movies, tv, config):
        d.mkdir(parents=True, exist_ok=True)
    return {
        "root": tmp_path,
        "downloads": downloads,
        "movies": movies,
        "tv": tv,
        "config": config,
    }


# Set to a throwaway PostgreSQL database URL to run the shared-fixture tests against
# PostgreSQL instead of SQLite. Its public schema is dropped and recreated per test.
POSTGRES_TEST_URL = os.environ.get("MEDIAHUB_TEST_POSTGRES_URL", "").strip()


def reset_postgres_schema(url: str) -> None:
    import psycopg

    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")


@pytest.fixture()
def test_settings(media_dirs: dict[str, Path]) -> Settings:
    if POSTGRES_TEST_URL:
        reset_postgres_schema(POSTGRES_TEST_URL)
        database_url = POSTGRES_TEST_URL
    else:
        database_url = f"sqlite:///{media_dirs['config'] / 'mediahub.db'}"
    return Settings(
        enable_workers=False,
        database_url=database_url,
        downloads_root=str(media_dirs["downloads"]),
        movies_root=str(media_dirs["movies"]),
        tv_root=str(media_dirs["tv"]),
        metadata_provider="mock",
        indexer_provider="mock",
        min_video_size_mb=0,
        log_level="WARNING",
    )


@pytest.fixture()
def db(test_settings: Settings) -> Iterator[Database]:
    database = Database(test_settings.database_url)
    database.initialize()
    try:
        yield database
    finally:
        database.close()


@pytest.fixture()
def repo(db: Database) -> MediaRepository:
    return MediaRepository(db)


@pytest.fixture()
def config_manager(test_settings: Settings, repo: MediaRepository) -> RuntimeConfigManager:
    return RuntimeConfigManager(test_settings, repository=repo)
