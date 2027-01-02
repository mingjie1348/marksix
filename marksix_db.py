#!/usr/bin/env python3
"""Parquet storage layer queried directly by DuckDB ``read_parquet``.

All five tables are persisted as Parquet files in one directory (default
``parquet_data/``). On connect, DuckDB creates in-memory tables by reading
those Parquet files with ``read_parquet``; ``commit()`` writes every changed
table back to Parquet atomically (temp file + ``os.replace``) and updates a
small ``manifest.json`` with the schema version and monotonic revision.

The connection exposes a sqlite3-like surface (``execute``, ``executemany``,
``executescript``, ``commit``, ``rollback``, ``close``, context manager) so the
CLI, dashboard and diagnostics can share the same SQL statements. There is no
``.duckdb`` database file, CSV fallback, or legacy SQLite shim.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence
from uuid import uuid4

import duckdb

try:  # POSIX-only advisory lock; falls back to the in-process lock elsewhere.
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platform
    fcntl = None  # type: ignore[assignment]

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = str(SCRIPT_DIR / "parquet_data")
SCHEMA_VERSION = 2
SCHEMA_VERSION_KEY = "_schema_version"
DB_REVISION_KEY = "_db_revision"
MANIFEST_FILE = "manifest.json"
TABLES = (
    "draws",
    "prediction_runs",
    "prediction_picks",
    "prediction_pools",
    "model_state",
)

_ID_TABLES = ("prediction_runs", "prediction_picks", "prediction_pools")
_WRITE_TARGET_RE = re.compile(
    r"^\s*(?:INSERT\s+(?:OR\s+[A-Za-z]+\s+)?INTO|UPDATE|DELETE\s+FROM)\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)",
    re.I,
)
_READ_ONLY_PREFIXES = (
    "SELECT", "WITH", "DESCRIBE", "EXPLAIN", "SHOW", "SUMMARIZE", "VALUES", "PRAGMA",
)


def _sql_literal(path: Path) -> str:
    """Quote a filesystem path for safe embedding in DuckDB SQL."""
    return "'" + str(path).replace("'", "''") + "'"


_INSERT_VALUES_RE = re.compile(
    r"^(?P<prefix>INSERT\s+(?:OR\s+\w+\s+)?INTO\s+[A-Za-z_][A-Za-z0-9_]*\s*(?:\([^)]*\))?)"
    r"\s+VALUES\s*(?P<tuple>\([^()]*\))\s*;?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_BULK_INSERT_MAX_PARAMS = 2000

_CREATE_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS draws (
        issue_no VARCHAR PRIMARY KEY,
        draw_date VARCHAR NOT NULL,
        numbers_json VARCHAR NOT NULL,
        special_number INTEGER NOT NULL,
        source VARCHAR,
        created_at VARCHAR NOT NULL,
        updated_at VARCHAR NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS prediction_runs (
        id BIGINT PRIMARY KEY,
        issue_no VARCHAR NOT NULL,
        strategy VARCHAR NOT NULL,
        status VARCHAR NOT NULL DEFAULT 'PENDING',
        hit_count INTEGER,
        hit_rate DOUBLE,
        hit_count_10 INTEGER,
        hit_rate_10 DOUBLE,
        hit_count_14 INTEGER,
        hit_rate_14 DOUBLE,
        hit_count_20 INTEGER,
        hit_rate_20 DOUBLE,
        special_hit INTEGER,
        created_at VARCHAR NOT NULL,
        reviewed_at VARCHAR
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS prediction_picks (
        id BIGINT PRIMARY KEY,
        run_id BIGINT NOT NULL,
        pick_type VARCHAR NOT NULL DEFAULT 'MAIN',
        number INTEGER NOT NULL,
        rank INTEGER NOT NULL,
        score DOUBLE NOT NULL,
        reason VARCHAR NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS prediction_pools (
        id BIGINT PRIMARY KEY,
        run_id BIGINT NOT NULL,
        pool_size INTEGER NOT NULL,
        numbers_json VARCHAR NOT NULL,
        created_at VARCHAR NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS model_state (
        key VARCHAR PRIMARY KEY,
        value VARCHAR NOT NULL,
        updated_at VARCHAR NOT NULL
    )
    """,
)


class DatabaseConnection(Protocol):
    """Minimal SQL surface implemented by :class:`DuckDBDatabase`.

    Service/query helpers are annotated with this protocol instead of
    ``sqlite3.Connection``; the rows they read are mapping-like
    :class:`CompatRow` objects.
    """

    def execute(self, sql: str, params: Any = ()) -> Any: ...

    def executemany(self, sql: str, seq_of_params: Sequence[Any]) -> Any: ...

    def executescript(self, script: str) -> Any: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def close(self) -> None: ...


class DuckDBAuditError(RuntimeError):
    """Raised when a database invariant is violated."""


class CompatRow:
    """Minimal sqlite3.Row-compatible row supporting both index and key access."""

    __slots__ = ("_keys", "_values", "_index")

    def __init__(self, keys: Sequence[str], values: Sequence[Any]) -> None:
        self._keys = tuple(str(k) for k in keys)
        self._values = tuple(values)
        self._index = {k: i for i, k in enumerate(self._keys)}

    def keys(self) -> tuple:
        return self._keys

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return self._values[key]
        try:
            return self._values[self._index[key]]
        except KeyError:
            raise IndexError(f"No item with key: {key}") from None

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"CompatRow({dict(zip(self._keys, self._values))!r})"


class DuckCursor:
    """sqlite3.Cursor-like wrapper around a DuckDB result."""

    def __init__(
        self,
        cursor=None,
        *,
        columns: Optional[Sequence[str]] = None,
        preset_rows: Optional[Sequence[Sequence[Any]]] = None,
        lastrowid: Optional[int] = None,
        rowcount: Optional[int] = None,
        has_result: bool = True,
    ) -> None:
        self._cursor = cursor
        self._preset_rows: Optional[List[CompatRow]] = None
        self._lastrowid = lastrowid
        self._rowcount = rowcount
        self._has_result = has_result
        if columns is not None:
            self.description = [(str(c), None, None, None, None, None, None) for c in columns]
            keys = [str(c) for c in columns]
            self._preset_rows = [CompatRow(keys, r) for r in (preset_rows or [])]
        elif cursor is not None:
            self.description = getattr(cursor, "description", None)
        else:
            self.description = None

    @property
    def lastrowid(self) -> Optional[int]:
        if callable(self._lastrowid):
            self._lastrowid = self._lastrowid()
        return self._lastrowid

    @property
    def rowcount(self) -> int:
        if self._rowcount is not None:
            return int(self._rowcount)
        return -1

    def _keys(self) -> List[str]:
        return [d[0] for d in (self.description or [])]

    def fetchall(self) -> List[CompatRow]:
        if self._preset_rows is not None:
            return list(self._preset_rows)
        if not self._has_result or self._cursor is None:
            return []
        keys = self._keys()
        return [CompatRow(keys, row) for row in self._cursor.fetchall()]

    def fetchone(self) -> Optional[CompatRow]:
        if self._preset_rows is not None:
            return self._preset_rows[0] if self._preset_rows else None
        if not self._has_result or self._cursor is None:
            return None
        row = self._cursor.fetchone()
        return None if row is None else CompatRow(self._keys(), row)

    def fetchmany(self, size: int = 1) -> List[CompatRow]:
        if self._preset_rows is not None:
            return list(self._preset_rows[:size])
        if not self._has_result or self._cursor is None:
            return []
        keys = self._keys()
        return [CompatRow(keys, row) for row in self._cursor.fetchmany(size)]

    def __iter__(self):
        return iter(self.fetchall())


def _empty_cursor(
    columns: Sequence[str] = (),
    rows: Sequence[Sequence[Any]] = (),
    *,
    lastrowid=None,
    rowcount=None,
) -> DuckCursor:
    return DuckCursor(
        columns=columns, preset_rows=rows, lastrowid=lastrowid, rowcount=rowcount
    )


def _first_keyword(sql: str) -> str:
    stripped = sql
    while True:
        stripped = stripped.lstrip()
        if stripped.startswith("--"):
            nl = stripped.find("\n")
            stripped = "" if nl < 0 else stripped[nl + 1 :]
            continue
        if stripped.startswith("/*"):
            end = stripped.find("*/")
            if end < 0:
                return ""
            stripped = stripped[end + 2 :]
            continue
        break
    return stripped.split(None, 1)[0].upper() if stripped else ""


def _legacy_audit_queries(strict: bool) -> List[str]:
    queries: List[str] = [
        """
        SELECT 'draw ' || COALESCE(issue_no, '<null>') || ': invalid issue/date/numbers'
        FROM draws
        WHERE issue_no IS NULL
           OR NOT regexp_matches(issue_no, '^([0-9]{2}|[0-9]{4})/[0-9]{3}$')
           OR try_cast(split_part(issue_no, '/', 2) AS INTEGER) NOT BETWEEN 1 AND 366
           OR draw_date IS NULL
           OR try_cast(draw_date AS DATE) IS NULL
           OR strftime(try_cast(draw_date AS DATE), '%Y-%m-%d') <> draw_date
           OR numbers_json IS NULL
           OR try_cast(numbers_json AS UTINYINT[]) IS NULL
           OR len(try_cast(numbers_json AS UTINYINT[])) <> 6
           OR len(list_distinct(try_cast(numbers_json AS UTINYINT[]))) <> 6
           OR len(list_filter(try_cast(numbers_json AS UTINYINT[]), lambda x: x >= 1 AND x <= 49)) <> 6
           OR special_number IS NULL OR special_number < 1 OR special_number > 49
           OR list_contains(try_cast(numbers_json AS UTINYINT[]), special_number)
        LIMIT {limit}
        """,
        """
        SELECT 'draw ' || COALESCE(issue_no, '<null>') || ': duplicate issue'
        FROM draws GROUP BY issue_no HAVING count(*) > 1 LIMIT {limit}
        """,
        """
        SELECT 'run ' || COALESCE(CAST(id AS VARCHAR), '<null>') || ' (' || COALESCE(strategy, '')
               || '): invalid issue/strategy/status or metrics'
        FROM prediction_runs
        WHERE issue_no IS NULL
           OR NOT regexp_matches(issue_no, '^([0-9]{2}|[0-9]{4})/[0-9]{3}$')
           OR try_cast(split_part(issue_no, '/', 2) AS INTEGER) NOT BETWEEN 1 AND 366
           OR strategy IS NULL OR trim(strategy) = ''
           OR status IS NULL OR status NOT IN ('PENDING', 'REVIEWED')
           OR (status = 'PENDING' AND (
                hit_count IS NOT NULL OR hit_rate IS NOT NULL
                OR hit_count_10 IS NOT NULL OR hit_rate_10 IS NOT NULL
                OR hit_count_14 IS NOT NULL OR hit_rate_14 IS NOT NULL
                OR hit_count_20 IS NOT NULL OR hit_rate_20 IS NOT NULL
                OR special_hit IS NOT NULL OR reviewed_at IS NOT NULL
           ))
           OR (status = 'REVIEWED' AND (
                hit_count IS NULL OR hit_rate IS NULL
                OR hit_count_10 IS NULL OR hit_rate_10 IS NULL
                OR hit_count_14 IS NULL OR hit_rate_14 IS NULL
                OR hit_count_20 IS NULL OR hit_rate_20 IS NULL
                OR special_hit IS NULL OR reviewed_at IS NULL OR trim(reviewed_at) = ''
                OR hit_count < 0 OR hit_count > 6
                OR hit_rate < 0 OR hit_rate > 1
                OR abs(hit_rate - hit_count / 6.0) > 0.00011
                OR hit_count_10 < 0 OR hit_count_10 > 6
                OR hit_rate_10 < 0 OR hit_rate_10 > 1
                OR abs(hit_rate_10 - hit_count_10 / 6.0) > 0.00011
                OR hit_count_14 < 0 OR hit_count_14 > 6
                OR hit_rate_14 < 0 OR hit_rate_14 > 1
                OR abs(hit_rate_14 - hit_count_14 / 6.0) > 0.00011
                OR hit_count_20 < 0 OR hit_count_20 > 6
                OR hit_rate_20 < 0 OR hit_rate_20 > 1
                OR abs(hit_rate_20 - hit_count_20 / 6.0) > 0.00011
                OR special_hit NOT IN (0, 1)
           ))
           {reviewed_draw_check}
        LIMIT {limit}
        """,
        """
        SELECT 'run ' || COALESCE(issue_no, '<null>') || '/' || COALESCE(strategy, '')
               || ': duplicate issue+strategy'
        FROM prediction_runs GROUP BY issue_no, strategy HAVING count(*) > 1 LIMIT {limit}
        """,
        """
        SELECT 'pick ' || COALESCE(CAST(id AS VARCHAR), '<null>') || ': invalid type/number/rank/score/reason'
        FROM prediction_picks
        WHERE pick_type IS NULL OR pick_type NOT IN ('MAIN', 'SPECIAL')
           OR number IS NULL OR number < 1 OR number > 49
           OR rank IS NULL OR rank < 1 OR rank > 49
           OR score IS NULL
           OR reason IS NULL OR trim(reason) = ''
        LIMIT {limit}
        """,
        """
        SELECT 'pick ' || CAST(p.id AS VARCHAR) || ': orphan run_id ' || CAST(p.run_id AS VARCHAR)
        FROM prediction_picks p
        LEFT JOIN prediction_runs r ON r.id = p.run_id
        WHERE r.id IS NULL
        LIMIT {limit}
        """,
        """
        SELECT 'pool ' || CAST(p.id AS VARCHAR) || ': orphan run_id ' || CAST(p.run_id AS VARCHAR)
        FROM prediction_pools p
        LEFT JOIN prediction_runs r ON r.id = p.run_id
        WHERE r.id IS NULL
        LIMIT {limit}
        """,
        """
        SELECT 'pool ' || COALESCE(CAST(id AS VARCHAR), '<null>') || ': invalid size/numbers'
        FROM prediction_pools
        WHERE pool_size IS NULL OR pool_size NOT IN (6, 10, 14, 20)
           OR numbers_json IS NULL
           OR try_cast(numbers_json AS UTINYINT[]) IS NULL
           OR len(try_cast(numbers_json AS UTINYINT[])) <> pool_size
           OR len(list_distinct(try_cast(numbers_json AS UTINYINT[]))) <> pool_size
           OR len(list_filter(try_cast(numbers_json AS UTINYINT[]), lambda x: x >= 1 AND x <= 49)) <> pool_size
        LIMIT {limit}
        """,
        """
        SELECT 'run ' || CAST(run_id AS VARCHAR) || ': duplicate pick number ' || CAST(number AS VARCHAR)
        FROM prediction_picks GROUP BY run_id, number HAVING count(*) > 1 LIMIT {limit}
        """,
        """
        SELECT 'run ' || CAST(run_id AS VARCHAR) || '/' || COALESCE(pick_type, '')
               || '/' || CAST(rank AS VARCHAR) || ': duplicate pick rank'
        FROM prediction_picks GROUP BY run_id, pick_type, rank HAVING count(*) > 1 LIMIT {limit}
        """,
        """
        SELECT 'run ' || CAST(run_id AS VARCHAR) || ': too many picks'
        FROM (
          SELECT run_id,
                 sum(CASE WHEN pick_type = 'MAIN' THEN 1 ELSE 0 END) AS mains,
                 sum(CASE WHEN pick_type = 'SPECIAL' THEN 1 ELSE 0 END) AS specials
          FROM prediction_picks GROUP BY run_id
        ) WHERE mains > 6 OR specials > 1 LIMIT {limit}
        """,
        """
        SELECT 'run ' || CAST(run_id AS VARCHAR) || '/pool ' || CAST(pool_size AS VARCHAR)
               || ': duplicate pool size'
        FROM prediction_pools GROUP BY run_id, pool_size HAVING count(*) > 1 LIMIT {limit}
        """,
        """
        SELECT 'model state ' || COALESCE(key, '<null>') || ': invalid key/timestamp'
        FROM model_state
        WHERE key IS NULL OR trim(key) = '' OR updated_at IS NULL OR trim(updated_at) = ''
        LIMIT {limit}
        """,
    ]
    if strict:
        queries.extend(
            [
                """
                SELECT 'run ' || CAST(r.id AS VARCHAR) || ' (' || COALESCE(r.strategy, '')
                       || '): expected 6 MAIN and 1 SPECIAL, got '
                       || CAST(COALESCE(SUM(CASE WHEN p.pick_type = 'MAIN' THEN 1 ELSE 0 END), 0) AS VARCHAR)
                       || ' and '
                       || CAST(COALESCE(SUM(CASE WHEN p.pick_type = 'SPECIAL' THEN 1 ELSE 0 END), 0) AS VARCHAR)
                FROM prediction_runs r
                LEFT JOIN prediction_picks p ON p.run_id = r.id
                GROUP BY r.id, r.strategy
                HAVING COALESCE(SUM(CASE WHEN p.pick_type = 'MAIN' THEN 1 ELSE 0 END), 0) <> 6
                    OR COALESCE(SUM(CASE WHEN p.pick_type = 'SPECIAL' THEN 1 ELSE 0 END), 0) <> 1
                LIMIT {limit}
                """,
                """
                SELECT 'run ' || CAST(r.id AS VARCHAR) || ': expected candidate pools 6/10/14/20'
                FROM prediction_runs r
                WHERE (
                    SELECT COUNT(DISTINCT p.pool_size) FROM prediction_pools p
                    WHERE p.run_id = r.id AND p.pool_size IN (6, 10, 14, 20)
                ) <> 4
                LIMIT {limit}
                """,
                """
                SELECT 'pool ' || CAST(p.id AS VARCHAR) || ': 6-number pool does not match MAIN picks'
                FROM prediction_pools p
                WHERE p.pool_size = 6
                  AND try_cast(p.numbers_json AS UTINYINT[]) IS NOT NULL
                  AND (
                    SELECT COUNT(*) FROM prediction_picks pk
                    WHERE pk.run_id = p.run_id
                      AND pk.pick_type = 'MAIN'
                      AND list_contains(try_cast(p.numbers_json AS UTINYINT[]), pk.number)
                  ) <> 6
                LIMIT {limit}
                """,
            ]
        )
    return queries


def audit_legacy_tables(conn, *, strict: bool = False, limit: int = 20) -> List[str]:
    """Validate row invariants with DuckDB SQL."""
    limit = max(1, int(limit))
    issues: List[str] = []
    reviewed_draw_check = (
        "OR (status = 'REVIEWED' AND NOT EXISTS ("
        " SELECT 1 FROM draws d WHERE d.issue_no = prediction_runs.issue_no))"
        if strict
        else ""
    )
    for template in _legacy_audit_queries(strict):
        query = template.replace("{limit}", str(limit)).replace(
            "{reviewed_draw_check}", reviewed_draw_check
        )
        try:
            rows = conn.execute(query).fetchall()
        except Exception as exc:  # noqa: BLE001
            issues.append(f"audit query failed: {type(exc).__name__}: {exc}")
            break
        issues.extend(str(row[0]) for row in rows)
        if len(issues) >= limit:
            break
    return issues[:limit]


LOCK_FILE = ".write.lock"
VERSION_DIR = "versions"
VERSION_RETENTION = 5
LOCK_TIMEOUT_DEFAULT = 120.0

_ACTIVE_LOCKS_GUARD = threading.Lock()
_PATH_THREAD_LOCKS: Dict[str, threading.Lock] = {}
_HELD_PATHS = threading.local()


def _lock_timeout() -> float:
    try:
        return max(0.1, float(os.environ.get("MARKSIX_LOCK_TIMEOUT", LOCK_TIMEOUT_DEFAULT)))
    except ValueError:
        return LOCK_TIMEOUT_DEFAULT


class DuckDBDatabase:
    """Transactional Parquet storage queried directly by DuckDB.

    Each table is a Parquet file on disk; DuckDB reads a consistent snapshot of
    them via ``read_parquet`` when the connection opens. Writers serialize on a
    cross-process file lock (``.write.lock``) acquired lazily on the first write
    of a transaction and released on commit/rollback/close. If another process
    committed in the meantime, the connection reloads the newest snapshot
    before applying its first write, so concurrent writers cannot lose each
    other's updates.

    ``commit()`` publishes an immutable version directory
    (``versions/<revision>/``) and atomically flips ``manifest.json`` to it, so
    readers never observe a mix of old and new tables. The root ``*.parquet``
    files are kept as a best-effort compatibility copy for external tools.
    """

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        if self.db_path.is_file():
            raise ValueError(f"{self.db_path} is a file, expected a Parquet directory")
        self.db_path.mkdir(parents=True, exist_ok=True)
        self._con = None  # type: ignore[assignment]
        self._lock_fd: Optional[int] = None
        self._thread_lock: Optional[threading.Lock] = None
        self._in_transaction = False
        self._dirty = False
        self._dirty_tables: set[str] = set()
        self._snapshot_paths: Dict[str, Path] = {}
        self._base_revision = 0
        self._fresh_store = not (self.db_path / MANIFEST_FILE).is_file()
        self.auto_commit = True
        self._batch_depth = 0
        manifest = self._read_manifest()
        self._load_database(manifest)
        if self._fresh_store:
            # Materialize an empty Parquet store immediately so the directory
            # is a valid database even before the first committed write.
            for table in TABLES:
                self._export_parquet(table)
                self._snapshot_paths[table] = self._parquet_path(table)
            self._base_revision = 0
            self._write_manifest(revision=0)
            self._fresh_store = False
        else:
            self._base_revision = int(manifest.get("revision", self._base_revision))
        self._con.execute("BEGIN TRANSACTION")
        self._in_transaction = True

    # ------------------------------------------------------------------ setup
    def _parquet_path(self, table: str) -> Path:
        return self.db_path / f"{table}.parquet"

    def _read_manifest(self) -> Dict[str, Any]:
        path = self.db_path / MANIFEST_FILE
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _fsync_dir(self, path: Optional[Path] = None) -> None:
        try:
            fd = os.open(str(path or self.db_path), os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def _manifest_table_path(self, manifest: Dict[str, Any], table: str) -> Path:
        entry = (manifest.get("tables") or {}).get(table) or {}
        candidates: List[Path] = []
        rel = entry.get("path") if isinstance(entry, dict) else None
        if rel:
            candidates.append(self.db_path / str(rel))
        candidates.append(self._parquet_path(table))
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return candidates[-1]

    def _write_manifest(
        self,
        revision: Optional[int] = None,
        snapshots: Optional[Dict[str, Path]] = None,
    ) -> None:
        paths = snapshots if snapshots is not None else self._snapshot_paths
        tables: Dict[str, Any] = {}
        for table in TABLES:
            path = paths.get(table) or self._parquet_path(table)
            if not path.is_file():
                path = self._parquet_path(table)
            rel = None
            try:
                rel = path.resolve().relative_to(self.db_path).as_posix()
            except ValueError:
                rel = None
            entry: Dict[str, Any] = {
                "file": self._parquet_path(table).name,
                "rows": int(self._con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]),
                "bytes": path.stat().st_size if path.is_file() else 0,
            }
            if rel:
                entry["path"] = rel
            tables[table] = entry
        payload = {
            "storage": "parquet-duckdb",
            "schema_version": self._user_version,
            "revision": int(self.db_revision if revision is None else revision),
            "tables": tables,
        }
        target = self.db_path / MANIFEST_FILE
        tmp = self.db_path / f".{MANIFEST_FILE}.{uuid4().hex}.tmp"
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        try:
            handle = open(tmp, "rb")
            try:
                os.fsync(handle.fileno())
            finally:
                handle.close()
            os.replace(tmp, target)
            self._fsync_dir()
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _export_table(self, table: str, target: Path) -> None:
        """Persist one table to an explicit Parquet path, atomically."""
        tmp = target.parent / f".{table}.{uuid4().hex}.tmp.parquet"
        try:
            self._con.execute(
                f"COPY (SELECT * FROM {table}) TO {_sql_literal(tmp)} "
                "(FORMAT PARQUET, COMPRESSION ZSTD)"
            )
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                tmp.unlink()

    def _export_parquet(self, table: str) -> None:
        """Persist one table to the compatibility root path."""
        self._export_table(table, self._parquet_path(table))

    def _load_database(self, manifest: Optional[Dict[str, Any]] = None) -> None:
        """(Re)build the in-memory DuckDB snapshot from the given manifest."""
        manifest = manifest or {}
        if getattr(self, "_con", None) is not None:
            try:
                self._con.execute("ROLLBACK")
            except Exception:
                pass
            try:
                self._con.close()
            except Exception:
                pass
        self._con = duckdb.connect(":memory:")
        self._con.execute("SET TimeZone = 'UTC'")
        self._init_schema(manifest)

    def _init_schema(self, manifest: Optional[Dict[str, Any]] = None) -> None:
        manifest = manifest or {}
        for ddl in _CREATE_TABLES:
            self._con.execute(ddl)
        # DuckDB reads the snapshot Parquet files directly into the in-memory tables.
        for table in TABLES:
            path = self._manifest_table_path(manifest, table)
            self._snapshot_paths[table] = path
            if path.is_file():
                self._con.execute(
                    f"INSERT INTO {table} BY NAME SELECT * FROM read_parquet({_sql_literal(path)})"
                )
        self._user_version = int(manifest.get("schema_version", SCHEMA_VERSION))
        row = self._con.execute(
            "SELECT value FROM model_state WHERE key = ?", (SCHEMA_VERSION_KEY,)
        ).fetchone()
        if row is None:
            self._con.execute(
                "INSERT INTO model_state(key, value, updated_at) VALUES (?, ?, ?)",
                (SCHEMA_VERSION_KEY, str(self._user_version), "2026-01-01T00:00:00+00:00"),
            )
        else:
            self._user_version = int(row[0])
        if self._con.execute(
            "SELECT 1 FROM model_state WHERE key = ?", (DB_REVISION_KEY,)
        ).fetchone() is None:
            self._con.execute(
                "INSERT INTO model_state(key, value, updated_at) VALUES (?, ?, ?)",
                (DB_REVISION_KEY, str(manifest.get("revision", 0)), "2026-01-01T00:00:00+00:00"),
            )
        for table in _ID_TABLES:
            seq = f"seq_{table}_id"
            max_id = int(
                self._con.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0]
            )
            exists = self._con.execute(
                "SELECT COALESCE(last_value, 0) FROM duckdb_sequences() "
                "WHERE schema_name = 'main' AND sequence_name = ?",
                (seq,),
            ).fetchone()
            if exists is None:
                self._con.execute(f"CREATE SEQUENCE {seq} START WITH {max_id + 1}")
                self._con.execute(
                    f"ALTER TABLE {table} ALTER COLUMN id SET DEFAULT nextval('{seq}')"
                )
            else:
                target = max(max_id, int(exists[0]))
                if target >= 1:
                    self._con.execute(f"SELECT setval('{seq}', ?)", (target,))

    # --------------------------------------------------------------- locking
    def _acquire_write_lock(self) -> None:
        """Serialize this connection's write transaction against all writers."""
        key = str(self.db_path)
        held = getattr(_HELD_PATHS, "paths", None)
        if held is None:
            held = set()
            _HELD_PATHS.paths = held
        if key in held:
            raise RuntimeError(
                f"Write lock for {key} is already held by this thread; "
                "commit/rollback the first connection before writing on another"
            )
        with _ACTIVE_LOCKS_GUARD:
            thread_lock = _PATH_THREAD_LOCKS.setdefault(key, threading.Lock())
        timeout = _lock_timeout()
        acquired = thread_lock.acquire(timeout=timeout)
        if not acquired:
            raise TimeoutError(f"Timed out waiting for write lock: {key}")
        lock_fd: Optional[int] = None
        try:
            if fcntl is not None:
                lock_fd = os.open(
                    str(self.db_path / LOCK_FILE), os.O_CREAT | os.O_RDWR, 0o644
                )
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except (BlockingIOError, OSError) as exc:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"Timed out waiting for cross-process write lock: {key}"
                            ) from exc
                        time.sleep(0.02)
        except Exception:
            if lock_fd is not None:
                try:
                    os.close(lock_fd)
                except OSError:
                    pass
            thread_lock.release()
            raise
        self._lock_fd = lock_fd
        self._thread_lock = thread_lock
        held.add(key)

    def _release_write_lock(self) -> None:
        if self._lock_fd is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None
        if self._thread_lock is not None:
            self._thread_lock.release()
            self._thread_lock = None
        held = getattr(_HELD_PATHS, "paths", None)
        if held is not None:
            held.discard(str(self.db_path))

    def _ensure_write_lock(self) -> None:
        """Acquire the write lock and refresh the snapshot if the disk moved on."""
        if self._thread_lock is not None:
            return
        if self._dirty:
            # Dirty state must have been produced under the lock; recover safely.
            raise RuntimeError("Internal error: dirty connection without write lock")
        self._acquire_write_lock()
        disk = self._read_manifest()
        disk_revision = int(disk.get("revision", 0)) if disk else 0
        if disk_revision != self._base_revision:
            self._load_database(disk)
            self._base_revision = disk_revision
            self._con.execute("BEGIN TRANSACTION")
            self._in_transaction = True

    # --------------------------------------------------------------- metadata
    @property
    def version(self) -> str:
        return str(self.db_path)

    @property
    def exists(self) -> bool:
        return database_exists(self.db_path)

    @property
    def needs_initial_publish(self) -> bool:
        return False

    @property
    def db_info(self) -> Dict[str, Any]:
        counts: Dict[str, int] = {}
        for table in TABLES:
            counts[table] = int(self._con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        total_bytes = sum(
            p.stat().st_size
            for p in (self._snapshot_paths.get(t) or self._parquet_path(t) for t in TABLES)
            if p.is_file()
        )
        return {
            "file": str(self.db_path),
            "bytes": total_bytes,
            "counts": counts,
            "schema_version": self._user_version,
            "revision": self.db_revision,
            "storage": "parquet",
        }

    @property
    def db_revision(self) -> int:
        """Monotonic revision incremented on every committed write.

        Stored in ``model_state`` and ``manifest.json`` so any process sees the
        same revision and can invalidate derived caches without scanning tables.
        """
        row = self._con.execute(
            "SELECT value FROM model_state WHERE key = ?", (DB_REVISION_KEY,)
        ).fetchone()
        try:
            return int(row[0]) if row else 0
        except (TypeError, ValueError):
            return 0

    def _bump_revision(self) -> int:
        """Advance ``_db_revision`` inside the active transaction."""
        revision = max(self.db_revision, self._base_revision) + 1
        if self._con.execute(
            "SELECT 1 FROM model_state WHERE key = ?", (DB_REVISION_KEY,)
        ).fetchone():
            self._con.execute(
                "UPDATE model_state SET value = ?, updated_at = current_timestamp WHERE key = ?",
                (str(revision), DB_REVISION_KEY),
            )
        else:
            self._con.execute(
                "INSERT INTO model_state(key, value, updated_at) VALUES (?, ?, current_timestamp)",
                (DB_REVISION_KEY, str(revision)),
            )
        self._dirty_tables.add("model_state")
        return revision

    def read_parquet(self, table: str, sql: Optional[str] = None) -> DuckCursor:
        """Query a persisted Parquet snapshot directly with DuckDB ``read_parquet``."""
        if table not in TABLES:
            raise ValueError(f"Unknown table: {table}")
        path = self._snapshot_paths.get(table) or self._parquet_path(table)
        if not path.is_file():
            return _empty_cursor()
        source = f"read_parquet({_sql_literal(path)})"
        statement = sql.format(table=source) if sql else f"SELECT * FROM {source}"
        result = self._con.execute(statement)
        return DuckCursor(result, has_result=True)

    def compact(self) -> None:
        """Rewrite the compatibility root Parquet files and refresh the manifest."""
        self._acquire_write_lock()
        try:
            disk = self._read_manifest()
            disk_revision = int(disk.get("revision", 0)) if disk else 0
            if disk_revision != self._base_revision and not self._dirty:
                self._load_database(disk)
                self._base_revision = disk_revision
                self._con.execute("BEGIN TRANSACTION")
                self._in_transaction = True
            for table in TABLES:
                self._export_parquet(table)
                self._snapshot_paths[table] = self._parquet_path(table)
            self._write_manifest(revision=self.db_revision)
        finally:
            self._release_write_lock()

    # -------------------------------------------------------------- execution
    @staticmethod
    def _params(params: Any) -> Optional[Any]:
        if params is None or params == () or params == []:
            return None
        if isinstance(params, dict):
            return params
        return list(params)

    def _write_lastrowid(self, table: str) -> Optional[int]:
        if table not in _ID_TABLES:
            return None
        try:
            return int(self._con.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0])
        except Exception:  # pragma: no cover - defensive
            return None

    def _track_target(self, sql: str) -> str:
        match = _WRITE_TARGET_RE.match(sql.strip())
        target = match.group(1).lower() if match else ""
        if target in TABLES:
            self._dirty_tables.add(target)
        return target

    def execute(self, sql: str, params: Any = ()) -> DuckCursor:
        stripped = sql.strip()
        if not stripped:
            return _empty_cursor()
        keyword = _first_keyword(stripped)
        if keyword == "PRAGMA":
            cursor = self._execute_pragma(stripped)
            if "=" in stripped:
                self._dirty = True
                self._dirty_tables.add("model_state")
            return cursor
        if keyword in ("ANALYZE", "VACUUM", "OPTIMIZE", "CHECKPOINT"):
            self._con.execute(sql)
            return _empty_cursor()
        p = self._params(params)
        if keyword in _READ_ONLY_PREFIXES:
            result = self._con.execute(sql, p) if p is not None else self._con.execute(sql)
            return DuckCursor(result, has_result=True)
        if keyword == "CREATE" and "IF NOT EXISTS" in stripped.upper():
            if p is not None:
                self._con.execute(sql, p)
            else:
                self._con.execute(sql)
            return _empty_cursor()
        self._ensure_write_lock()
        result = self._con.execute(sql, p) if p is not None else self._con.execute(sql)
        self._dirty = True
        rowcount = -1
        try:
            count_row = result.fetchone()
            if count_row is not None and str(count_row[0]).isdigit():
                rowcount = int(count_row[0])
        except Exception:  # pragma: no cover - defensive
            pass
        target = self._track_target(stripped)
        return _empty_cursor(
            lastrowid=lambda: self._write_lastrowid(target), rowcount=rowcount
        )

    def executemany(self, sql: str, seq_of_params: Sequence[Any]) -> DuckCursor:
        rows = list(seq_of_params)
        keyword = _first_keyword(sql)
        if rows:
            if keyword not in _READ_ONLY_PREFIXES:
                self._ensure_write_lock()
            self._execute_many_fast(sql, rows)
            self._dirty = True
        target = self._track_target(sql)
        return _empty_cursor(
            lastrowid=(lambda: self._write_lastrowid(target)) if rows else None,
            rowcount=len(rows),
        )

    def _execute_many_fast(self, sql: str, rows: Sequence[Any]) -> None:
        """Run a ``?``-placeholder INSERT as chunked multi-row VALUES statements.

        DuckDB's ``executemany`` re-plans each row (~0.5 ms/row); a single
        multi-row VALUES statement is roughly an order of magnitude cheaper and
        produces the same rows in the same order. Anything unexpected falls
        back to the driver's ``executemany``.
        """
        match = _INSERT_VALUES_RE.match(sql.strip())
        if match and rows:
            template = match.group("tuple")
            cleaned = (
                template.replace("?", "").replace("(", "").replace(")", "").replace(",", "").strip()
            )
            n_params = template.count("?")
            if not cleaned and n_params and all(
                isinstance(row, (list, tuple)) and len(row) == n_params for row in rows
            ):
                prefix = match.group("prefix")
                chunk_size = max(1, min(len(rows), _BULK_INSERT_MAX_PARAMS // n_params))
                for start in range(0, len(rows), chunk_size):
                    chunk = rows[start : start + chunk_size]
                    statement = prefix + " VALUES " + ",".join([template] * len(chunk))
                    chunk_params: List[Any] = []
                    for row in chunk:
                        chunk_params.extend(row)
                    self._con.execute(statement, chunk_params)
                return
        self._con.executemany(sql, rows)

    def executescript(self, script: str) -> DuckCursor:
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)
        return _empty_cursor()

    def _execute_pragma(self, sql: str) -> DuckCursor:
        body = sql[len("PRAGMA") :].strip()
        if "=" in body:
            name, value = body.split("=", 1)
            if name.strip().lower() == "user_version":
                version = int(value.strip())
                self._ensure_write_lock()
                self._con.execute(
                    "UPDATE model_state SET value = ?, updated_at = current_timestamp "
                    "WHERE key = ?",
                    (str(version), SCHEMA_VERSION_KEY),
                )
                self._user_version = version
            return _empty_cursor()
        m = re.match(r"^([A-Za-z_]+)\s*\((.*)\)\s*$", body)
        if m:
            name, arg = m.group(1).lower(), m.group(2).strip().strip("'\"")
        else:
            name, arg = body.strip().lower(), ""
        if name == "user_version":
            return _empty_cursor(["user_version"], [(self._user_version,)])
        if name == "journal_mode":
            return _empty_cursor(["journal_mode"], [("parquet",)])
        if name == "foreign_keys":
            return _empty_cursor(["foreign_keys"], [(1,)])
        if name == "table_info" and arg:
            try:
                rows = self._con.execute(f"DESCRIBE {arg}").fetchall()
            except Exception:
                rows = []
            out = [
                (idx, str(r[0]), str(r[1]), 0, None, 1 if idx == 0 else 0)
                for idx, r in enumerate(rows)
            ]
            return _empty_cursor(
                ["cid", "name", "type", "notnull", "dflt_value", "pk"], out
            )
        if name == "integrity_check":
            issues = audit_legacy_tables(self._con, strict=True, limit=20)
            rows = [(issue,) for issue in issues] if issues else [("ok",)]
            return _empty_cursor(["integrity_check"], rows)
        if name == "foreign_key_check":
            return _empty_cursor(["table", "rowid", "parent", "fkid"], [])
        if name in ("page_count", "freelist_count"):
            return _empty_cursor([name], [(0,)])
        return _empty_cursor()

    # ------------------------------------------------------------ transactions
    def _cleanup_versions(self, keep: int, current: Optional[Path] = None) -> None:
        root = self.db_path / VERSION_DIR
        if not root.is_dir():
            return
        versions: List[tuple[int, Path]] = []
        for entry in root.iterdir():
            if not entry.is_dir():
                continue
            name = entry.name
            if name.startswith(".tmp-"):
                shutil.rmtree(entry, ignore_errors=True)
                continue
            if not name.isdigit():
                continue
            if current is not None and entry.resolve() == current.resolve():
                continue
            versions.append((int(name), entry))
        versions.sort(key=lambda pair: pair[0], reverse=True)
        for _, path in versions[keep - 1 :] if keep >= 1 else versions:
            shutil.rmtree(path, ignore_errors=True)

    def maybe_commit(self) -> None:
        """Commit unless a ``batch()`` context is deferring the transaction."""
        if self.auto_commit and self._batch_depth == 0:
            self.commit()

    @contextmanager
    def batch(self):
        """Group multiple helper calls into one atomic commit (re-entrant)."""
        self._batch_depth += 1
        try:
            yield self
        except Exception:
            self._batch_depth -= 1
            if self._batch_depth == 0:
                self.rollback()
            raise
        else:
            self._batch_depth -= 1
            if self._batch_depth == 0:
                self.commit()

    def rollback(self) -> None:
        try:
            if self._in_transaction and self._con is not None:
                try:
                    self._con.execute("ROLLBACK")
                except Exception:  # pragma: no cover - defensive
                    pass
                if self._con is not None:
                    self._con.execute("BEGIN TRANSACTION")
                    self._in_transaction = True
        finally:
            self._dirty = False
            self._dirty_tables.clear()
            self._release_write_lock()

    def commit(self) -> None:
        if not self._dirty:
            self._release_write_lock()
            return
        try:
            issues = audit_legacy_tables(self._con, strict=False, limit=20)
            if issues:
                self.rollback()
                raise DuckDBAuditError("Parquet audit failed: " + "; ".join(issues[:5]))
            new_rev = self._bump_revision()
            versions_root = self.db_path / VERSION_DIR
            versions_root.mkdir(parents=True, exist_ok=True)
            version_dir = versions_root / f"{new_rev:010d}"
            tmp_dir: Optional[Path] = versions_root / f".tmp-{uuid4().hex}"
            tmp_dir.mkdir(parents=True)
            published = False
            new_paths: Dict[str, Path] = {}
            try:
                dirty_tables = set(TABLES) if self._fresh_store else set(self._dirty_tables)
                dirty_tables.add("model_state")
                for table in TABLES:
                    target = tmp_dir / f"{table}.parquet"
                    src = self._snapshot_paths.get(table)
                    if table in dirty_tables or src is None or not src.is_file():
                        self._export_table(table, target)
                    else:
                        try:
                            os.link(src, target)
                        except OSError:
                            shutil.copyfile(src, target)
                if version_dir.exists():
                    shutil.rmtree(version_dir)
                os.replace(tmp_dir, version_dir)
                tmp_dir = None
                new_paths = {table: version_dir / f"{table}.parquet" for table in TABLES}
                # Publish manifest before ending the in-memory transaction: the
                # Parquet files already contain the full transaction state, so
                # a crash at any point leaves a consistent newest snapshot.
                self._write_manifest(revision=new_rev, snapshots=new_paths)
                published = True
                self._con.execute("COMMIT")
                self._con.execute("BEGIN TRANSACTION")
                self._in_transaction = True
            except Exception:
                if tmp_dir is not None:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                if not published:
                    try:
                        self._con.execute("ROLLBACK")
                        self._con.execute("BEGIN TRANSACTION")
                        self._in_transaction = True
                    except Exception:
                        pass
                    if version_dir.exists():
                        shutil.rmtree(version_dir, ignore_errors=True)
                else:
                    # Manifest already points at the new version; resync memory.
                    self._base_revision = new_rev
                    self._snapshot_paths = new_paths
                    try:
                        self._load_database(self._read_manifest())
                        self._con.execute("BEGIN TRANSACTION")
                        self._in_transaction = True
                    except Exception:
                        pass
                self._dirty = False
                self._dirty_tables.clear()
                raise
            self._base_revision = new_rev
            self._snapshot_paths = new_paths
            for table in dirty_tables:
                src = new_paths[table]
                root_target = self._parquet_path(table)
                tmp_root = self.db_path / f".{table}.{uuid4().hex}.tmp.parquet"
                try:
                    try:
                        os.link(src, tmp_root)
                    except OSError:
                        shutil.copyfile(src, tmp_root)
                    os.replace(tmp_root, root_target)
                finally:
                    if tmp_root.exists():
                        tmp_root.unlink()
            self._fsync_dir()
            self._fresh_store = False
            self._dirty = False
            self._dirty_tables.clear()
            self._cleanup_versions(keep=VERSION_RETENTION, current=version_dir)
        finally:
            self._release_write_lock()

    def close(self) -> None:
        if getattr(self, "_con", None) is None:
            return
        try:
            if self._in_transaction:
                self._con.execute("ROLLBACK")
        except Exception:  # pragma: no cover - defensive
            pass
        self._in_transaction = False
        self._release_write_lock()
        self._con.close()
        self._con = None  # type: ignore[assignment]

    def __enter__(self) -> "DuckDBDatabase":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is not None:
            try:
                self.rollback()
            except Exception:  # pragma: no cover - defensive
                pass
        self.close()


def database_exists(db_path: str | Path = DEFAULT_DB_PATH) -> bool:
    """A Parquet store is usable once every table file is present."""
    root = Path(db_path)
    return root.is_dir() and all((root / f"{t}.parquet").is_file() for t in TABLES)


def connect_db(db_path: str | Path = DEFAULT_DB_PATH) -> DuckDBDatabase:
    """Open (or create) the Parquet directory through DuckDB read_parquet."""
    return DuckDBDatabase(db_path)
