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
    """Check that SQLite can be opened and passes a quick integrity check."""
    try:
        connection = sqlite3.connect(database_path(), timeout=2)
        try:
            row = connection.execute("PRAGMA quick_check").fetchone()
            ok = bool(row and row[0] == "ok")
        finally:
            connection.close()
        return ok, "ok" if ok else "quick_check_failed"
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
