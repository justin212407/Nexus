"""Readiness checks for the deployed application."""

import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

from config import settings
from db.control import (
    control_database_path,
    is_postgres_control_db,
    is_postgres_tenant_db,
)
from db.models import CONTROL_REQUIRED_TABLES
from db.postgres import open_postgres_connection
from tenants.service import tenants_data_dir


def database_path() -> Path:
    """Return the configured control SQLite path."""
    return control_database_path()


def _local_storage_directories() -> list[Path]:
    """Return only the local SQLite directories actively used by the configured backends."""
    directories: list[Path] = []
    if not is_postgres_control_db():
        directories.append(database_path().parent)
    if not is_postgres_tenant_db():
        directories.append(tenants_data_dir())
    return directories


def check_database() -> tuple[bool, str]:
    """Check control database connectivity and required control schema."""
    if is_postgres_control_db():
        try:
            conn = open_postgres_connection(
                settings.CONTROL_DATABASE_URL,
                connect_timeout=2,
            )
            try:
                conn.execute_raw("SET LOCAL search_path TO public")
                conn.execute_raw("SET LOCAL statement_timeout = '2000'")
                ping = conn.execute_raw("SELECT 1").fetchone()
                if not ping or ping[0] != 1:
                    return False, "ping_failed"

                rows = conn.execute_raw(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()"
                ).fetchall()
                tables = {row[0] for row in rows}
                if not CONTROL_REQUIRED_TABLES.issubset(tables):
                    return False, "schema_missing"
                conn.rollback()
            finally:
                conn.close()
            return True, "ok"
        except Exception as exc:
            return False, exc.__class__.__name__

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
    """Check that active local SQLite storage directories exist and are writable."""
    try:
        directories = _local_storage_directories()
        if not directories:
            return True, "postgres_managed"
        for directory in directories:
            directory.mkdir(parents=True, exist_ok=True)
            if not os.access(directory, os.W_OK):
                return False, "not_writable"
        return True, "ok"
    except Exception as exc:
        return False, exc.__class__.__name__


def check_disk_space() -> tuple[bool, str]:
    """Check that enough free disk space remains for active local storage (or /tmp on Postgres)."""
    try:
        directories = _local_storage_directories()
        if not directories:
            tmp_dir = Path("/tmp") if Path("/tmp").exists() else Path(tempfile.gettempdir())
            free_bytes = shutil.disk_usage(tmp_dir).free
            ok = free_bytes >= settings.READY_MIN_FREE_BYTES
            return ok, f"{free_bytes // (1024 * 1024)} MB free"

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
