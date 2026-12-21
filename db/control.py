"""Control database connection management, separate from per-tenant SQLite."""

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Generator

from config import settings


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
    """Return the configured control database filesystem path."""
    return sqlite_path_from_url(settings.CONTROL_DATABASE_URL)


def init_control_db():
    """Ensure the control database exists and all ordered migrations are applied."""
    from db.migrations import migrate_control_db

    return migrate_control_db(control_database_path())


@contextmanager
def get_control_session(*, immediate: bool = False) -> Generator[sqlite3.Connection, None, None]:
    """Open a transactional SQLite connection to the global control database.

    Pass ``immediate=True`` to acquire a SQLite write lock before reading
    (``BEGIN IMMEDIATE``) for race-safe check-then-write transitions.
    """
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
