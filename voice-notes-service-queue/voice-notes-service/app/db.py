"""Tiny database layer with two backends sharing one SQL dialect subset.

* SQLite (WAL) -- default; correct for any number of processes on ONE host sharing the data directory.
* PostgreSQL   -- for several hosts. Requires ``psycopg`` + ``psycopg_pool`` (already in constraints.txt).

All writes happen inside ``Database.tx()``. Transactions that decide *which job to hand out* pass
``lock=True``: SQLite takes the write lock up-front (BEGIN IMMEDIATE, used for every write tx), PostgreSQL takes a
transaction-scoped advisory lock, so two workers can never claim the same job or exceed the global cap.
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

_ADVISORY_LOCK_KEY = 7_331_001

_TABLES = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    state TEXT NOT NULL,
    filename TEXT NOT NULL,
    ext TEXT NOT NULL,
    size_bytes BIGINT NOT NULL,
    sha256 TEXT NOT NULL,
    duration_seconds REAL,
    title TEXT NOT NULL DEFAULT '',
    course_name TEXT NOT NULL DEFAULT '',
    professor_name TEXT NOT NULL DEFAULT '',
    make_pdf INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT,
    request_id TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    outage_requeues INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL,
    created_at REAL NOT NULL,
    queued_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    next_attempt_at REAL NOT NULL,
    lease_owner TEXT,
    lease_expires_at REAL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    dead_letter INTEGER NOT NULL DEFAULT 0,
    error_stage TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    audio_path TEXT,
    result_dir TEXT,
    result_json TEXT,
    files_purged INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_jobs_state_next ON jobs (state, next_attempt_at);
CREATE INDEX IF NOT EXISTS ix_jobs_user_state ON jobs (user_id, state);
CREATE INDEX IF NOT EXISTS ix_jobs_user_created ON jobs (user_id, created_at);
CREATE INDEX IF NOT EXISTS ix_jobs_user_sha ON jobs (user_id, sha256);
CREATE INDEX IF NOT EXISTS ix_jobs_finished ON jobs (finished_at);
CREATE UNIQUE INDEX IF NOT EXISTS ux_jobs_idem ON jobs (user_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS workers (
    worker_id TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    pid INTEGER NOT NULL,
    started_at REAL NOT NULL,
    heartbeat_at REAL NOT NULL,
    current_job TEXT,
    rss_mb REAL
);
CREATE TABLE IF NOT EXISTS counters (
    name TEXT PRIMARY KEY,
    value REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS breaker (
    id INTEGER PRIMARY KEY,
    state TEXT NOT NULL,
    consecutive_failures INTEGER NOT NULL,
    open_until REAL NOT NULL,
    trips INTEGER NOT NULL,
    probe_started_at REAL NOT NULL,
    last_error TEXT NOT NULL DEFAULT ''
);
"""
_EVENTS_SQLITE = """CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, ts REAL NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS ix_events_job ON job_events (job_id, id);"""
_EVENTS_PG = """CREATE TABLE IF NOT EXISTS job_events (
    id BIGSERIAL PRIMARY KEY, job_id TEXT NOT NULL, ts DOUBLE PRECISION NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS ix_events_job ON job_events (job_id, id);"""
_SEED_BREAKER = "INSERT INTO breaker (id, state, consecutive_failures, open_until, trips, probe_started_at) VALUES (1, 'closed', 0, 0, 0, 0) ON CONFLICT (id) DO NOTHING"


class Conn:
    """Thin wrapper: ``?`` placeholders, dict rows, rowcount."""

    def __init__(self, raw: Any, dialect: str):
        self._raw, self._dialect = raw, dialect

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self._dialect == "postgres" else sql

    def execute(self, sql: str, params: Sequence = ()) -> int:
        cur = self._raw.execute(self._sql(sql), tuple(params))
        return cur.rowcount

    def one(self, sql: str, params: Sequence = ()) -> dict | None:
        row = self._raw.execute(self._sql(sql), tuple(params)).fetchone()
        return dict(row) if row is not None else None

    def all(self, sql: str, params: Sequence = ()) -> list[dict]:
        return [dict(r) for r in self._raw.execute(self._sql(sql), tuple(params)).fetchall()]


class Database:
    dialect = "sqlite"

    def init_schema(self) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    @contextmanager
    def tx(self, *, lock: bool = False) -> Iterator[Conn]:  # pragma: no cover - abstract
        raise NotImplementedError
        yield

    @contextmanager
    def read(self) -> Iterator[Conn]:  # pragma: no cover - abstract
        raise NotImplementedError
        yield

    def ping(self) -> None:
        with self.read() as c:
            c.one("SELECT 1 AS ok")

    def close(self) -> None:
        pass


class SqliteDatabase(Database):
    dialect = "sqlite"

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=60, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=60000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def init_schema(self) -> None:
        with self._init_lock:
            conn = self._connect()
            try:
                conn.executescript(_TABLES + _EVENTS_SQLITE)
                conn.execute(_SEED_BREAKER)
            finally:
                conn.close()

    @contextmanager
    def tx(self, *, lock: bool = False) -> Iterator[Conn]:
        raw = self._connect()
        try:
            raw.execute("BEGIN IMMEDIATE")
            try:
                yield Conn(raw, "sqlite")
            except BaseException:
                raw.execute("ROLLBACK")
                raise
            else:
                raw.execute("COMMIT")
        finally:
            raw.close()

    @contextmanager
    def read(self) -> Iterator[Conn]:
        raw = self._connect()
        try:
            yield Conn(raw, "sqlite")
        finally:
            raw.close()


class PostgresDatabase(Database):
    dialect = "postgres"

    def __init__(self, url: str, max_size: int = 10):
        try:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("PostgreSQL support needs psycopg and psycopg_pool (see constraints.txt)") from exc
        self._pool = ConnectionPool(url, min_size=1, max_size=max_size, kwargs={"row_factory": dict_row}, open=True)

    def init_schema(self) -> None:
        with self._pool.connection() as raw:
            raw.execute("SELECT pg_advisory_xact_lock(%s)", (_ADVISORY_LOCK_KEY + 1,))
            for stmt in (_TABLES + _EVENTS_PG).split(";"):
                if stmt.strip():
                    raw.execute(stmt)
            raw.execute(_SEED_BREAKER)

    @contextmanager
    def tx(self, *, lock: bool = False) -> Iterator[Conn]:
        with self._pool.connection() as raw:  # commits on success, rolls back on exception
            if lock:
                raw.execute("SELECT pg_advisory_xact_lock(%s)", (_ADVISORY_LOCK_KEY,))
            yield Conn(raw, "postgres")

    @contextmanager
    def read(self) -> Iterator[Conn]:
        with self._pool.connection() as raw:
            yield Conn(raw, "postgres")

    def close(self) -> None:
        self._pool.close()


def open_database(settings) -> Database:
    db: Database = PostgresDatabase(settings.database_url) if settings.is_postgres else SqliteDatabase(settings.sqlite_path)
    db.init_schema()
    return db
