"""Control database connection management supporting SQLite and PostgreSQL."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Generator

from config import settings
from db.postgres import (
    CONTROL_ADVISORY_LOCK_KEY,
    DATABASE_INTEGRITY_ERRORS,
    DATABASE_OPERATIONAL_ERRORS,
    is_postgres_url,
    open_postgres_connection,
)


def is_postgres_control_db() -> bool:
    """Return True when CONTROL_DATABASE_URL points to PostgreSQL."""
    return is_postgres_url(settings.CONTROL_DATABASE_URL)


def is_postgres_tenant_db() -> bool:
    """Return True when per-tenant storage runs on PostgreSQL schemas."""
    return is_postgres_url(settings.CONTROL_DATABASE_URL) or is_postgres_url(
        settings.DATABASE_URL
    )


def postgres_tenant_database_url() -> str:
    """Return the PostgreSQL URL used for per-tenant schemas."""
    if is_postgres_url(settings.DATABASE_URL):
        return settings.DATABASE_URL
    if is_postgres_url(settings.CONTROL_DATABASE_URL):
        return settings.CONTROL_DATABASE_URL
    raise ValueError("No PostgreSQL database URL is configured")


def sqlite_path_from_url(url: str) -> Path:
    """Resolve a SQLite URL or filesystem path to a Path object.

    Handles both relative URLs (`sqlite:///data/control.db`) and absolute URLs
    (`sqlite:////data/control.db`).
    """
    value = (url or "").strip()
    if value.startswith("sqlite:///"):
        raw = value[len("sqlite:///") :]
    elif value.startswith("sqlite://"):
        raw = value[len("sqlite://") :]
    else:
        raw = value

    if not raw or raw == ":memory:":
        raise ValueError(f"Unsupported SQLite database URL: {url!r}")

    return Path(raw)


def control_database_path() -> Path:
    """Return the configured control SQLite database filesystem path."""
    return sqlite_path_from_url(settings.CONTROL_DATABASE_URL)


def control_db_exists() -> bool:
    """Return True when the control database is available (always True on Postgres)."""
    if is_postgres_control_db():
        return True
    return control_database_path().exists()


def init_control_db():
    """Ensure the control database exists and all ordered migrations are applied."""
    from db.migrations import migrate_control_db

    if is_postgres_control_db():
        return migrate_control_db()
    return migrate_control_db(control_database_path())


@contextmanager
def get_control_session(*, immediate: bool = False) -> Generator[Any, None, None]:
    """Open a transactional connection to the global control database.

    Pass ``immediate=True`` to serialize check-then-write transitions via SQLite
    ``BEGIN IMMEDIATE`` or PostgreSQL ``pg_advisory_xact_lock``.
    """
    if is_postgres_control_db():
        conn = open_postgres_connection(settings.CONTROL_DATABASE_URL)
        try:
            conn.execute_raw("SET LOCAL search_path TO public")
            if immediate:
                conn.execute_raw(
                    f"SELECT pg_advisory_xact_lock({CONTROL_ADVISORY_LOCK_KEY})"
                )
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return

    path = control_database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None if immediate else "")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    if immediate:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        if immediate:
            conn.execute("COMMIT")
        else:
            conn.commit()
    except Exception:
        if immediate:
            conn.execute("ROLLBACK")
        else:
            conn.rollback()
        raise
    finally:
        conn.close()


__all__ = [
    "DATABASE_INTEGRITY_ERRORS",
    "DATABASE_OPERATIONAL_ERRORS",
    "control_database_path",
    "control_db_exists",
    "get_control_session",
    "init_control_db",
    "is_postgres_control_db",
    "is_postgres_tenant_db",
    "postgres_tenant_database_url",
    "sqlite_path_from_url",
]
