"""PostgreSQL connection adapter, SQL translator, and tenant schema helpers."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Iterator, Sequence

from tenants.slugs import validate_tenant_id

try:
    import psycopg
except ImportError:  # pragma: no cover - psycopg[binary] is installed in project env
    psycopg = None  # type: ignore[assignment]

if psycopg is not None:
    DATABASE_INTEGRITY_ERRORS: tuple[type[BaseException], ...] = (
        sqlite3.IntegrityError,
        psycopg.IntegrityError,
    )
    DATABASE_OPERATIONAL_ERRORS: tuple[type[BaseException], ...] = (
        sqlite3.OperationalError,
        psycopg.OperationalError,
        psycopg.ProgrammingError,
    )
else:  # pragma: no cover
    DATABASE_INTEGRITY_ERRORS = (sqlite3.IntegrityError,)
    DATABASE_OPERATIONAL_ERRORS = (sqlite3.OperationalError,)

# Transaction-scoped PostgreSQL advisory lock key used to serialize critical
# check-then-write control transactions (analogous to SQLite BEGIN IMMEDIATE).
CONTROL_ADVISORY_LOCK_KEY = 7839201451

_POSTGRES_SCHEMES = ("postgresql://", "postgres://", "postgresql+psycopg://")
_PG_IDENTIFIER_PATTERN = re.compile(r"\A[a-z][a-z0-9_]{0,62}\Z")
_PG_TENANT_SCHEMA_PATTERN = re.compile(r"\A[a-z][a-z0-9_]{1,62}\Z")

_PG_UTC_ISO_EXPR = (
    "(to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"'))"
)
_PG_UTC_DATETIME_EXPR = (
    "(to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'))"
)

_BEGIN_IMMEDIATE_RE = re.compile(r"\A\s*BEGIN\s+IMMEDIATE\s*;?\s*\Z", re.IGNORECASE)
_INSERT_OR_IGNORE_RE = re.compile(r"INSERT\s+OR\s+IGNORE\s+INTO\b", re.IGNORECASE)
_STRFTIME_NOW_RE = re.compile(
    r"strftime\s*\(\s*'%Y-%m-%dT%H:%M:%fZ'\s*,\s*'now'\s*\)",
    re.IGNORECASE,
)
_DATETIME_NOW_RE = re.compile(r"datetime\s*\(\s*'now'\s*\)", re.IGNORECASE)
_ON_CONFLICT_RE = re.compile(r"\bON\s+CONFLICT\b", re.IGNORECASE)

# Injectable raw DB-API connection factory for deterministic unit/integration tests.
_connect_factory: Callable[[str], Any] | None = None


def set_connect_factory(factory: Callable[[str], Any] | None) -> None:
    """Set or clear an injectable connection factory (used by tests)."""
    global _connect_factory
    _connect_factory = factory


def is_postgres_url(url: str | None) -> bool:
    """Return True when ``url`` targets PostgreSQL (including Neon/Heroku schemes)."""
    value = (url or "").strip().lower()
    return any(value.startswith(prefix) for prefix in _POSTGRES_SCHEMES)


def normalize_postgres_url(url: str) -> str:
    """Normalize ``postgres://`` and ``postgresql+psycopg://`` URLs for psycopg3."""
    raw = (url or "").strip()
    lower = raw.lower()
    if lower.startswith("postgresql+psycopg://"):
        return "postgresql://" + raw[len("postgresql+psycopg://") :]
    if lower.startswith("postgres://"):
        return "postgresql://" + raw[len("postgres://") :]
    if lower.startswith("postgresql://"):
        return "postgresql://" + raw[len("postgresql://") :]
    raise ValueError(f"Unsupported PostgreSQL database URL: {url!r}")


def postgres_tenant_schema(tenant_id: str) -> str:
    """Derive a strictly injective, validated PostgreSQL schema name for a tenant ID."""
    validated = validate_tenant_id(tenant_id)
    digest = hashlib.sha256(validated.encode("utf-8")).hexdigest()[:16]
    safe_prefix = re.sub(r"[^a-z0-9_]", "_", validated.lower())[:32].strip("_") or "t"
    schema = f"tenant_{safe_prefix}_{digest}"
    if not _PG_TENANT_SCHEMA_PATTERN.fullmatch(schema):
        raise ValueError(
            f"Derived PostgreSQL tenant schema is invalid or exceeds 63 chars: {schema!r}"
        )
    return schema


def postgres_archived_tenant_schema(
    schema: str,
    *,
    stamp: str | None = None,
) -> str:
    """Derive a valid <=63-char archived PostgreSQL schema name for a tenant schema."""
    if not isinstance(schema, str) or not _PG_IDENTIFIER_PATTERN.fullmatch(schema):
        raise ValueError(f"Unsafe PostgreSQL schema identifier: {schema!r}")
    ts = (
        stamp.lower()
        if stamp is not None
        else datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%Sz")
    )
    if not re.fullmatch(r"[a-z0-9_]{1,20}", ts):
        raise ValueError(f"Unsafe archive timestamp suffix: {ts!r}")
    # "archived_" (9) + "_" (1) + len(ts) leaves budget for schema_truncated within 63 chars.
    max_schema_len = 63 - 10 - len(ts)
    if len(schema) <= max_schema_len:
        schema_truncated = schema
    elif max_schema_len >= 18 and len(schema) > 16:
        # Preserve the unique 16-char hash suffix when truncating long schema names.
        prefix_len = max_schema_len - 17
        prefix = schema[:prefix_len].rstrip("_") or "t"
        schema_truncated = f"{prefix}_{schema[-16:]}"
    else:
        schema_truncated = schema[:max_schema_len].rstrip("_") or "t"
    archived = f"archived_{schema_truncated}_{ts}"
    if not _PG_TENANT_SCHEMA_PATTERN.fullmatch(archived):
        raise ValueError(
            f"Derived archived PostgreSQL schema is invalid: {archived!r}"
        )
    return archived


def quote_pg_identifier(identifier: str) -> str:
    """Validate and double-quote a PostgreSQL schema/table identifier safely."""
    if not isinstance(identifier, str) or not _PG_IDENTIFIER_PATTERN.fullmatch(identifier):
        raise ValueError(f"Unsafe PostgreSQL identifier: {identifier!r}")
    return f'"{identifier}"'


class HybridRow(dict):
    """Row mapping supporting both column-name (``row['col']``) and index (``row[0]``) access."""

    __slots__ = ("_columns", "_values")

    def __init__(self, columns: Sequence[str], values: Sequence[Any]) -> None:
        cols = tuple(columns)
        vals = tuple(values)
        super().__init__(zip(cols, vals))
        self._columns = cols
        self._values = vals

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, (int, slice)):
            return self._values[key]
        return super().__getitem__(key)

    def __len__(self) -> int:
        return len(self._values)


def _is_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def translate_sql_for_postgres(sql: str) -> str:
    """Translate SQLite-style SQL statements into PostgreSQL/psycopg3-compatible SQL.

    Walks the SQL token-by-token respecting single-quoted string literals,
    double-quoted identifiers, ``--`` line comments, and ``/* ... */`` block comments.
    """
    if _BEGIN_IMMEDIATE_RE.fullmatch(sql):
        return f"SELECT pg_advisory_xact_lock({CONTROL_ADVISORY_LOCK_KEY})"

    out: list[str] = []
    code_only: list[str] = []
    needs_on_conflict = False

    i = 0
    length = len(sql)

    while i < length:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < length else ""

        # Line comment: -- ... \n
        if ch == "-" and nxt == "-":
            out.append("--")
            i += 2
            while i < length:
                c = sql[i]
                out.append("%%" if c == "%" else c)
                i += 1
                if c == "\n":
                    break
            continue

        # Block comment: /* ... */
        if ch == "/" and nxt == "*":
            out.append("/*")
            i += 2
            while i < length:
                c = sql[i]
                if c == "*" and i + 1 < length and sql[i + 1] == "/":
                    out.append("*/")
                    i += 2
                    break
                out.append("%%" if c == "%" else c)
                i += 1
            continue

        # Single-quoted string literal: '...' with '' escapes
        if ch == "'":
            out.append("'")
            i += 1
            while i < length:
                c = sql[i]
                if c == "'":
                    if i + 1 < length and sql[i + 1] == "'":
                        out.append("''")
                        i += 2
                        continue
                    out.append("'")
                    i += 1
                    break
                out.append("%%" if c == "%" else c)
                i += 1
            continue

        # Double-quoted identifier: "..." with "" escapes
        if ch == '"':
            out.append('"')
            i += 1
            while i < length:
                c = sql[i]
                if c == '"':
                    if i + 1 < length and sql[i + 1] == '"':
                        out.append('""')
                        i += 2
                        continue
                    out.append('"')
                    i += 1
                    break
                out.append("%%" if c == "%" else c)
                i += 1
            continue

        # Outside literals and comments: check keyword/function patterns at word boundaries.
        at_word_start = i == 0 or not _is_ident_char(sql[i - 1])
        if at_word_start:
            match = _INSERT_OR_IGNORE_RE.match(sql, i)
            if match is not None:
                out.append("INSERT INTO")
                code_only.append("INSERT INTO")
                needs_on_conflict = True
                i = match.end()
                continue

            match = _STRFTIME_NOW_RE.match(sql, i)
            if match is not None:
                out.append(_PG_UTC_ISO_EXPR)
                code_only.append(_PG_UTC_ISO_EXPR)
                i = match.end()
                continue

            match = _DATETIME_NOW_RE.match(sql, i)
            if match is not None:
                out.append(_PG_UTC_DATETIME_EXPR)
                code_only.append(_PG_UTC_DATETIME_EXPR)
                i = match.end()
                continue

        if ch == "%":
            out.append("%%")
            code_only.append("%%")
            i += 1
            continue

        if ch == "?":
            out.append("%s")
            code_only.append("%s")
            i += 1
            continue

        out.append(ch)
        code_only.append(ch)
        i += 1

    result = "".join(out)
    if needs_on_conflict and not _ON_CONFLICT_RE.search("".join(code_only)):
        stripped = result.rstrip()
        trailing_ws = result[len(stripped) :]
        if stripped.endswith(";"):
            result = stripped[:-1].rstrip() + " ON CONFLICT DO NOTHING;" + trailing_ws
        else:
            result = stripped + " ON CONFLICT DO NOTHING" + trailing_ws

    return result


def _split_script_statements(sql: str) -> Iterator[str]:
    """Split a multi-statement SQL script into individual executable statements."""
    buf: list[str] = []
    i = 0
    length = len(sql)
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False

    while i < length:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < length else ""

        if in_line_comment:
            buf.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue

        if in_block_comment:
            buf.append(ch)
            if ch == "*" and nxt == "/":
                buf.append(nxt)
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue

        if in_single:
            buf.append(ch)
            if ch == "'" and nxt == "'":
                buf.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue

        if in_double:
            buf.append(ch)
            if ch == '"' and nxt == '"':
                buf.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue

        if ch == "-" and nxt == "-":
            buf.append("--")
            in_line_comment = True
            i += 2
            continue

        if ch == "/" and nxt == "*":
            buf.append("/*")
            in_block_comment = True
            i += 2
            continue

        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue

        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue

        buf.append(ch)
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt and not _is_comment_only(stmt):
                yield stmt
            buf = []
        i += 1

    remainder = "".join(buf).strip()
    if remainder and not _is_comment_only(remainder):
        yield remainder


def _is_comment_only(statement: str) -> bool:
    for line in statement.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("--"):
            return False
    return True


class PostgresCursorAdapter:
    """DB-API cursor wrapper returning ``HybridRow`` instances."""

    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor

    @property
    def rowcount(self) -> int:
        return int(self._cursor.rowcount)

    @property
    def description(self) -> Any:
        return self._cursor.description

    @property
    def lastrowid(self) -> Any:
        return getattr(self._cursor, "lastrowid", None)

    def _column_names(self) -> tuple[str, ...]:
        desc = self._cursor.description
        if not desc:
            return ()
        return tuple(getattr(col, "name", col[0]) for col in desc)

    def _wrap_row(self, row: Any) -> HybridRow | None:
        if row is None:
            return None
        if isinstance(row, HybridRow):
            return row
        if isinstance(row, dict):
            return HybridRow(tuple(row.keys()), tuple(row.values()))
        cols = self._column_names()
        if cols:
            return HybridRow(cols, row)
        if isinstance(row, sqlite3.Row):
            return HybridRow(tuple(row.keys()), tuple(row))
        return HybridRow(tuple(str(idx) for idx in range(len(row))), row)

    def fetchone(self) -> HybridRow | None:
        return self._wrap_row(self._cursor.fetchone())

    def fetchall(self) -> list[HybridRow]:
        rows = self._cursor.fetchall()
        cols = self._column_names()
        result: list[HybridRow] = []
        for row in rows:
            if isinstance(row, HybridRow):
                result.append(row)
            elif isinstance(row, dict):
                result.append(HybridRow(tuple(row.keys()), tuple(row.values())))
            elif cols:
                result.append(HybridRow(cols, row))
            elif isinstance(row, sqlite3.Row):
                result.append(HybridRow(tuple(row.keys()), tuple(row)))
            else:
                result.append(
                    HybridRow(tuple(str(idx) for idx in range(len(row))), row)
                )
        return result

    def fetchmany(self, size: int | None = None) -> list[HybridRow]:
        rows = (
            self._cursor.fetchmany()
            if size is None
            else self._cursor.fetchmany(size)
        )
        return [wrapped for row in rows if (wrapped := self._wrap_row(row)) is not None]

    def __iter__(self) -> Iterator[HybridRow]:
        return iter(self.fetchall())

    def close(self) -> None:
        close_fn = getattr(self._cursor, "close", None)
        if callable(close_fn):
            close_fn()


class PostgresConnectionAdapter:
    """Connection adapter presenting a SQLite-compatible API over psycopg3."""

    def __init__(self, raw_conn: Any) -> None:
        self._conn = raw_conn

    def execute(self, sql: str, params: Any = ()) -> PostgresCursorAdapter:
        """Translate SQLite-style SQL and execute it against PostgreSQL."""
        translated = translate_sql_for_postgres(sql)
        cur = self._conn.cursor()
        has_params = params is not None and (
            not isinstance(params, (tuple, list, dict)) or len(params) > 0
        )
        if has_params:
            cur.execute(translated, params)
        elif "%%" in translated:
            cur.execute(translated, ())
        else:
            cur.execute(translated)
        return PostgresCursorAdapter(cur)

    def execute_raw(self, sql: str, params: Any = None) -> PostgresCursorAdapter:
        """Execute native PostgreSQL SQL without SQLite translation."""
        cur = self._conn.cursor()
        if params is None:
            cur.execute(sql)
        else:
            cur.execute(sql, params)
        return PostgresCursorAdapter(cur)

    def executemany(
        self,
        sql: str,
        seq_of_params: Iterable[Any],
    ) -> PostgresCursorAdapter:
        """Translate SQLite-style SQL and run ``executemany`` against PostgreSQL."""
        translated = translate_sql_for_postgres(sql)
        cur = self._conn.cursor()
        cur.executemany(translated, seq_of_params)
        return PostgresCursorAdapter(cur)

    def executescript(self, sql_script: str) -> None:
        """Execute each statement in a multi-statement SQL script sequentially."""
        for statement in _split_script_statements(sql_script):
            self.execute(statement)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> PostgresConnectionAdapter:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is not None:
            self.rollback()
        else:
            self.commit()


def open_postgres_connection(
    url: str,
    *,
    connect_timeout: int | None = None,
) -> PostgresConnectionAdapter:
    """Open a wrapped PostgreSQL connection for ``url``."""
    normalized = normalize_postgres_url(url)
    if _connect_factory is not None:
        raw_conn = _connect_factory(normalized)
    else:
        if psycopg is None:  # pragma: no cover
            raise RuntimeError(
                "psycopg is not installed; install psycopg[binary] for PostgreSQL support"
            )
        connect_kwargs: dict[str, Any] = {"autocommit": False}
        if connect_timeout is not None:
            connect_kwargs["connect_timeout"] = max(1, int(connect_timeout))
        raw_conn = psycopg.connect(normalized, **connect_kwargs)
    return PostgresConnectionAdapter(raw_conn)


__all__ = [
    "CONTROL_ADVISORY_LOCK_KEY",
    "DATABASE_INTEGRITY_ERRORS",
    "DATABASE_OPERATIONAL_ERRORS",
    "HybridRow",
    "PostgresConnectionAdapter",
    "PostgresCursorAdapter",
    "is_postgres_url",
    "normalize_postgres_url",
    "open_postgres_connection",
    "postgres_archived_tenant_schema",
    "postgres_tenant_schema",
    "quote_pg_identifier",
    "set_connect_factory",
    "translate_sql_for_postgres",
]
