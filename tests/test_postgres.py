"""PostgreSQL-specific connection behaviour (skipped unless MEDIAHUB_TEST_POSTGRES_URL is set)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from conftest import POSTGRES_TEST_URL, reset_postgres_schema

from mediahub.db.connection import Database

pytestmark = pytest.mark.skipif(
    not POSTGRES_TEST_URL, reason="MEDIAHUB_TEST_POSTGRES_URL not set"
)


@pytest.fixture()
def pg_db() -> Iterator[Database]:
    reset_postgres_schema(POSTGRES_TEST_URL)
    database = Database(POSTGRES_TEST_URL)
    database.initialize()
    try:
        yield database
    finally:
        database.close()


def _other_session_states() -> list[str]:
    import psycopg

    with psycopg.connect(POSTGRES_TEST_URL, autocommit=True) as mon:
        rows = mon.execute(
            "SELECT state FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid()"
        ).fetchall()
    return [str(r[0]) for r in rows]


def test_reads_do_not_leave_session_idle_in_transaction(pg_db: Database) -> None:
    assert pg_db.fetchone("SELECT 1 AS ok") == {"ok": 1}
    pg_db.fetchall("SELECT key FROM app_settings")

    states = _other_session_states()
    assert states, "expected the Database connection to be visible"
    assert "idle in transaction" not in states


def test_failed_statement_does_not_poison_later_queries(pg_db: Database) -> None:
    with pytest.raises(Exception):
        pg_db.fetchone("SELECT * FROM no_such_table")

    # Before autocommit this raised InFailedSqlTransaction until a write rolled back
    assert pg_db.fetchone("SELECT 1 AS ok") == {"ok": 1}

    with pytest.raises(Exception):
        pg_db.execute("INSERT INTO no_such_table VALUES (1)")
    pg_db.execute(
        "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
        ("k", "v", "now"),
    )
    assert pg_db.fetchone("SELECT value FROM app_settings WHERE key = ?", ("k",)) == {
        "value": "v"
    }


def test_writes_are_visible_to_other_connections(pg_db: Database) -> None:
    import psycopg

    pg_db.execute(
        "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
        ("visible", "yes", "now"),
    )
    with psycopg.connect(POSTGRES_TEST_URL, autocommit=True) as other:
        row = other.execute("SELECT value FROM app_settings WHERE key = 'visible'").fetchone()
    assert row == ("yes",)


def test_initialize_is_idempotent(pg_db: Database) -> None:
    pg_db.initialize()
    rows = pg_db.fetchall("SELECT version FROM schema_migrations")
    assert [r["version"] for r in rows] == ["001_initial"]
