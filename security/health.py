"""Readiness checks for the deployed application."""

import os
import shutil
import sqlite3
from pathlib import Path

from config import settings


def database_path() -> Path:
    """Return the configured SQLite path."""
    return Path(settings.DATABASE_URL.replace("sqlite:///", ""))


def check_database() -> tuple[bool, str]:
    """Check SQLite integrity and the required application schema."""
    path = database_path()
    if not path.exists():
        return False, "missing"

    try:
        connection = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro",
            uri=True,
            timeout=2,
        )
        try:
            row = connection.execute("PRAGMA quick_check").fetchone()
            if not row or row[0] != "ok":
                return False, "quick_check_failed"

            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            required = {"incidents", "ticket_reviews", "review_actions"}
            if not required.issubset(tables):
                return False, "schema_missing"
        finally:
            connection.close()
        return True, "ok"
    except Exception as exc:
        return False, exc.__class__.__name__


def check_data_directory() -> tuple[bool, str]:
    """Check that the database directory exists and is writable."""
    try:
        directory = database_path().parent
        directory.mkdir(parents=True, exist_ok=True)
        ok = os.access(directory, os.W_OK)
        return ok, "ok" if ok else "not_writable"
    except Exception as exc:
        return False, exc.__class__.__name__


def check_disk_space() -> tuple[bool, str]:
    """Check that enough free disk space remains for the database directory."""
    try:
        free_bytes = shutil.disk_usage(database_path().parent).free
        ok = free_bytes >= settings.READY_MIN_FREE_BYTES
        return ok, f"{free_bytes // (1024 * 1024)} MB free"
    except Exception as exc:
        return False, exc.__class__.__name__
