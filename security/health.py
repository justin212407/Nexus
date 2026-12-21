"""Readiness checks for the deployed application."""

import os
import shutil
import sqlite3
from pathlib import Path

from config import settings
from db.control import control_database_path
from db.models import CONTROL_REQUIRED_TABLES
from tenants.service import tenants_data_dir


def database_path() -> Path:
    """Return the configured control SQLite path."""
    return control_database_path()


def check_database() -> tuple[bool, str]:
    """Check control SQLite integrity and required control schema."""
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
            if not CONTROL_REQUIRED_TABLES.issubset(tables):
                return False, "schema_missing"
        finally:
            connection.close()
        return True, "ok"
    except Exception as exc:
        return False, exc.__class__.__name__


def check_data_directory() -> tuple[bool, str]:
    """Check that the control and tenant database directories exist and are writable."""
    try:
        directories = (database_path().parent, tenants_data_dir())
        for directory in directories:
            directory.mkdir(parents=True, exist_ok=True)
            if not os.access(directory, os.W_OK):
                return False, "not_writable"
        return True, "ok"
    except Exception as exc:
        return False, exc.__class__.__name__


def check_disk_space() -> tuple[bool, str]:
    """Check that enough free disk space remains for both control and tenant storage."""
    try:
        directories = (database_path().parent, tenants_data_dir())
        min_free_bytes: int | None = None
        for directory in directories:
            directory.mkdir(parents=True, exist_ok=True)
            free_bytes = shutil.disk_usage(directory).free
            if min_free_bytes is None or free_bytes < min_free_bytes:
                min_free_bytes = free_bytes
        assert min_free_bytes is not None
        ok = min_free_bytes >= settings.READY_MIN_FREE_BYTES
        return ok, f"{min_free_bytes // (1024 * 1024)} MB free"
    except Exception as exc:
        return False, exc.__class__.__name__
