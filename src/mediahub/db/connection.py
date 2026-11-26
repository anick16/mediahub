"""Database connection manager supporting SQLite (WAL) and PostgreSQL."""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Sequence

from mediahub.db.migrations import MIGRATIONS

logger = logging.getLogger(__name__)


def utcnow_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _translate_qmarks_to_percent(sql: str) -> str:
    """Translate DB-API qmark (?) placeholders to psycopg (%s) outside string literals."""
    out: list[str] = []
    in_single_quote = False
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_single_quote and i + 1 < length and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_single_quote = not in_single_quote
        elif ch == "?" and not in_single_quote:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _split_statements(sql_script: str) -> list[str]:
    return [stmt.strip() for stmt in sql_script.split(";") if stmt.strip()]


class Database:
    """Thread-safe database abstraction for SQLite WAL and PostgreSQL."""

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self.backend: Literal["sqlite", "postgres"]
        if database_url.startswith("sqlite:"):
            self.backend = "sqlite"
        elif database_url.startswith(("postgresql://", "postgres://")):
            self.backend = "postgres"
        else:
            raise ValueError(f"Unsupported database URL scheme: {database_url}")

        self._lock = threading.RLock()
        self._sqlite_conn: sqlite3.Connection | None = None
        self._pg_conn: Any = None

    def _connect_sqlite(self) -> sqlite3.Connection:
        if self._sqlite_conn is not None:
            return self._sqlite_conn

        raw_path = self.database_url
        if raw_path.startswith("sqlite:///"):
            db_path = raw_path[len("sqlite:///") :]
        elif raw_path.startswith("sqlite://"):
            db_path = raw_path[len("sqlite://") :]
        else:
            db_path = ":memory:"

        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        conn = sqlite3.connect(db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        self._sqlite_conn = conn
        return conn

    def _connect_postgres(self) -> Any:
        if self._pg_conn is not None and not getattr(self._pg_conn, "closed", False):
            return self._pg_conn

        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError(
                "PostgreSQL database_url configured, but psycopg is not installed. "
                "Install with: pip install 'mediahub[postgres]'"
            ) from exc

        conn = psycopg.connect(self.database_url, row_factory=dict_row, autocommit=False)
        self._pg_conn = conn
        return conn

    def _get_conn(self) -> Any:
        if self.backend == "sqlite":
            return self._connect_sqlite()
        return self._connect_postgres()

    def initialize(self) -> None:
        """Create schema tables and apply pending migrations idempotently."""
        with self._lock:
            conn = self._get_conn()
            if self.backend == "sqlite":
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations "
                    "(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
                )
                conn.commit()
                rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
                applied = {str(r["version"]) for r in rows}

                for version, sqlite_sql, _ in MIGRATIONS:
                    if version in applied:
                        continue
                    try:
                        with conn:
                            for stmt in _split_statements(sqlite_sql):
                                conn.execute(stmt)
                            conn.execute(
                                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                                (version, utcnow_iso()),
                            )
                    except Exception:
                        conn.rollback()
                        raise
            else:
                with conn.cursor() as cur:
                    cur.execute(
                        "CREATE TABLE IF NOT EXISTS schema_migrations "
                        "(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
                    )
                    conn.commit()
                    cur.execute("SELECT version FROM schema_migrations")
                    applied = {str(r["version"]) for r in cur.fetchall()}

                    for version, _, postgres_sql in MIGRATIONS:
                        if version in applied:
                            continue
                        try:
                            for stmt in _split_statements(postgres_sql):
                                cur.execute(stmt)
                            cur.execute(
                                "INSERT INTO schema_migrations (version, applied_at) VALUES (%s, %s)",
                                (version, utcnow_iso()),
                            )
                            conn.commit()
                        except Exception:
                            conn.rollback()
                            raise

            logger.info("Database initialized", extra={"backend": self.backend})

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._lock:
            conn = self._get_conn()
            if self.backend == "sqlite":
                with conn:
                    cur = conn.execute(sql, tuple(params))
                    return cur.rowcount
            pg_sql = _translate_qmarks_to_percent(sql)
            try:
                with conn.cursor() as cur:
                    cur.execute(pg_sql, tuple(params))
                    rowcount = cur.rowcount
                conn.commit()
                return rowcount
            except Exception:
                conn.rollback()
                raise

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        with self._lock:
            conn = self._get_conn()
            if self.backend == "sqlite":
                row = conn.execute(sql, tuple(params)).fetchone()
                return dict(row) if row is not None else None
            pg_sql = _translate_qmarks_to_percent(sql)
            with conn.cursor() as cur:
                cur.execute(pg_sql, tuple(params))
                row = cur.fetchone()
                return dict(row) if row is not None else None

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._get_conn()
            if self.backend == "sqlite":
                rows = conn.execute(sql, tuple(params)).fetchall()
                return [dict(r) for r in rows]
            pg_sql = _translate_qmarks_to_percent(sql)
            with conn.cursor() as cur:
                cur.execute(pg_sql, tuple(params))
                rows = cur.fetchall()
                return [dict(r) for r in rows]

    def insert_returning_id(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._lock:
            conn = self._get_conn()
            if self.backend == "sqlite":
                with conn:
                    cur = conn.execute(sql, tuple(params))
                    if cur.lastrowid is None:
                        raise RuntimeError("Insert statement did not yield a lastrowid")
                    return int(cur.lastrowid)

            pg_sql = _translate_qmarks_to_percent(sql.rstrip().rstrip(";"))
            if "RETURNING" not in pg_sql.upper():
                pg_sql = f"{pg_sql} RETURNING id"
            try:
                with conn.cursor() as cur:
                    cur.execute(pg_sql, tuple(params))
                    row = cur.fetchone()
                conn.commit()
                if not row or "id" not in row:
                    raise RuntimeError("Insert statement did not return id")
                return int(row["id"])
            except Exception:
                conn.rollback()
                raise

    def ping(self) -> bool:
        try:
            row = self.fetchone("SELECT 1 AS ok")
            return bool(row and row.get("ok") == 1)
        except Exception:
            logger.exception("Database ping failed")
            return False

    def close(self) -> None:
        with self._lock:
            if self._sqlite_conn is not None:
                self._sqlite_conn.close()
                self._sqlite_conn = None
            if self._pg_conn is not None:
                self._pg_conn.close()
                self._pg_conn = None
