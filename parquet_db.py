#!/usr/bin/env python3
"""Versioned Parquet write layer.

The primary database is a directory of immutable Parquet snapshots::

    parquet_data/
      current.json                 # atomically switched manifest
      versions/<version>/
        draws.parquet              # one row per draw, numbers as UTINYINT[6]
        runs.parquet               # runs with nested picks and 6/10/14/20 pools
        state.json                 # model_state key/value rows

``ParquetDatabase`` exposes a small sqlite3-like surface (``execute``,
``executemany``, ``commit``, ``rollback``, ``close``) backed by DuckDB.  Reads
and writes happen in an in-memory DuckDB transaction loaded from the current
snapshot.  ``commit()`` validates row invariants, converts the legacy-shaped
working tables into the nested analytical tables, writes a new immutable
version with ZSTD compression, and atomically switches ``current.json``.
Failed validation or publishing never changes the live snapshot.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import duckdb

import parquet_store as ps

DEFAULT_DATA_DIR = ps.DEFAULT_DATA_DIR
SCHEMA_VERSION = 2
DEFAULT_KEEP_VERSIONS = 8

_READ_ONLY_PREFIXES = ps.READ_ONLY_PREFIXES
_ID_TABLES = ("prediction_runs", "prediction_picks", "prediction_pools")
_INSERT_TARGET_RE = re.compile(
    r"^\s*INSERT\s+(?:OR\s+[A-Za-z]+\s+)?INTO\s+([A-Za-z_][A-Za-z0-9_]*)", re.I
)


class ParquetAuditError(RuntimeError):
    """Raised when uncommitted state violates database invariants."""


class ParquetVersionConflictError(RuntimeError):
    """Raised when another writer published a newer snapshot first."""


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

_LOAD_DRAWS = """
INSERT INTO draws
SELECT
  issue_no,
  strftime(draw_date, '%Y-%m-%d') AS draw_date,
  to_json(CAST(numbers AS UTINYINT[])) AS numbers_json,
  CAST(special_number AS INTEGER) AS special_number,
  source,
  strftime(timezone('UTC', created_at), '%Y-%m-%dT%H:%M:%S.%f+00:00') AS created_at,
  strftime(timezone('UTC', updated_at), '%Y-%m-%dT%H:%M:%S.%f+00:00') AS updated_at
FROM _parquet_draws
"""

_LOAD_RUNS = """
INSERT INTO prediction_runs
SELECT
  CAST(run_id AS BIGINT) AS id,
  issue_no,
  strategy,
  status,
  CAST(hit_count AS INTEGER) AS hit_count,
  CAST(hit_rate AS DOUBLE) AS hit_rate,
  CAST(hit_count_10 AS INTEGER) AS hit_count_10,
  CAST(hit_rate_10 AS DOUBLE) AS hit_rate_10,
  CAST(hit_count_14 AS INTEGER) AS hit_count_14,
  CAST(hit_rate_14 AS DOUBLE) AS hit_rate_14,
  CAST(hit_count_20 AS INTEGER) AS hit_count_20,
  CAST(hit_rate_20 AS DOUBLE) AS hit_rate_20,
  CAST(special_hit AS INTEGER) AS special_hit,
  strftime(timezone('UTC', created_at), '%Y-%m-%dT%H:%M:%S.%f+00:00') AS created_at,
  CASE WHEN reviewed_at IS NULL THEN NULL
       ELSE strftime(timezone('UTC', reviewed_at), '%Y-%m-%dT%H:%M:%S.%f+00:00')
  END AS reviewed_at
FROM _parquet_runs
"""

_LOAD_PICKS = """
INSERT INTO prediction_picks(id, run_id, pick_type, number, rank, score, reason)
WITH main_picks AS (
  SELECT
    CAST(run_id AS BIGINT) AS run_id,
    'MAIN' AS pick_type,
    CAST(main_numbers[i] AS INTEGER) AS number,
    CAST(i AS INTEGER) AS rank,
    CAST(main_scores[i] AS DOUBLE) AS score,
    CAST(main_reasons[i] AS VARCHAR) AS reason
  FROM _parquet_runs,
       LATERAL (SELECT unnest(generate_series(1, len(main_numbers))) AS i)
  WHERE main_numbers IS NOT NULL
),
special_picks AS (
  SELECT
    CAST(run_id AS BIGINT) AS run_id,
    'SPECIAL' AS pick_type,
    CAST(special_number AS INTEGER) AS number,
    1 AS rank,
    CAST(special_score AS DOUBLE) AS score,
    CAST(special_reason AS VARCHAR) AS reason
  FROM _parquet_runs
  WHERE special_number IS NOT NULL
),
all_picks AS (
  SELECT * FROM main_picks
  UNION ALL
  SELECT * FROM special_picks
)
SELECT
  CAST(row_number() OVER (
    ORDER BY run_id, CASE WHEN pick_type = 'MAIN' THEN 0 ELSE 1 END, rank
  ) AS BIGINT) AS id,
  run_id,
  pick_type,
  number,
  rank,
  score,
  reason
FROM all_picks
"""

_LOAD_POOLS = """
INSERT INTO prediction_pools(id, run_id, pool_size, numbers_json, created_at)
WITH pools_long AS (
  SELECT CAST(run_id AS BIGINT) AS run_id, 6 AS pool_size, pool_6 AS numbers, created_at
  FROM _parquet_runs WHERE pool_6 IS NOT NULL
  UNION ALL
  SELECT CAST(run_id AS BIGINT) AS run_id, 10 AS pool_size, pool_10 AS numbers, created_at
  FROM _parquet_runs WHERE pool_10 IS NOT NULL
  UNION ALL
  SELECT CAST(run_id AS BIGINT) AS run_id, 14 AS pool_size, pool_14 AS numbers, created_at
  FROM _parquet_runs WHERE pool_14 IS NOT NULL
  UNION ALL
  SELECT CAST(run_id AS BIGINT) AS run_id, 20 AS pool_size, pool_20 AS numbers, created_at
  FROM _parquet_runs WHERE pool_20 IS NOT NULL
)
SELECT
  CAST(row_number() OVER (ORDER BY run_id, pool_size) AS BIGINT) AS id,
  run_id,
  pool_size,
  to_json(CAST(numbers AS UTINYINT[])) AS numbers_json,
  strftime(timezone('UTC', created_at), '%Y-%m-%dT%H:%M:%S.%f+00:00') AS created_at
FROM pools_long
"""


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


def _empty_cursor(columns: Sequence[str] = (), rows: Sequence[Sequence[Any]] = (), *, lastrowid=None, rowcount=None):
    return DuckCursor(columns=columns, preset_rows=rows, lastrowid=lastrowid, rowcount=rowcount)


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
        self._preset_rows: Optional[List[ps.CompatRow]] = None
        self._lastrowid = lastrowid
        self._rowcount = rowcount
        self._has_result = has_result
        if columns is not None:
            self.description = [(str(c), None, None, None, None, None, None) for c in columns]
            keys = [str(c) for c in columns]
            self._preset_rows = [ps.CompatRow(keys, r) for r in (preset_rows or [])]
        elif cursor is not None:
            self.description = getattr(cursor, "description", None)
        else:
            self.description = None

    @property
    def lastrowid(self) -> Optional[int]:
        return self._lastrowid

    @property
    def rowcount(self) -> int:
        if self._rowcount is not None:
            return int(self._rowcount)
        if self._query_rowcount is not None:
            return int(self._query_rowcount)
        return -1

    def _keys(self) -> List[str]:
        return [d[0] for d in (self.description or [])]

    def _rows(self) -> List[ps.CompatRow]:
        if self._preset_rows is not None:
            return list(self._preset_rows)
        if not self._has_result or self._cursor is None:
            return []
        return [ps.CompatRow(self._keys(), row) for row in self._cursor.fetchall()]

    def fetchall(self):
        if self._preset_rows is not None:
            return list(self._preset_rows)
        if not self._has_result or self._cursor is None:
            return []
        keys = self._keys()
        return [ps.CompatRow(keys, row) for row in self._cursor.fetchall()]

    def fetchone(self):
        if self._preset_rows is not None:
            return self._preset_rows[0] if self._preset_rows else None
        if not self._has_result or self._cursor is None:
            return None
        row = self._cursor.fetchone()
        return None if row is None else ps.CompatRow(self._keys(), row)

    def fetchmany(self, size: int = 1):
        if self._preset_rows is not None:
            return self._preset_rows[:size]
        if not self._has_result or self._cursor is None:
            return []
        keys = self._keys()
        return [ps.CompatRow(keys, row) for row in self._cursor.fetchmany(size)]

    def __iter__(self):
        return iter(self.fetchall())


# ``rowcount`` on DuckDB connections is a dynamic attribute; keep the cursor
# property readable even when the wrapped connection does not expose it.
DuckCursor._query_rowcount = None


class ParquetDatabase:
    """Writable, transactional view over the current Parquet snapshot."""

    def __init__(
        self,
        data_dir: str | Path = DEFAULT_DATA_DIR,
        *,
        keep_versions: int = DEFAULT_KEEP_VERSIONS,
    ) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.keep_versions = max(1, int(keep_versions))
        self.manifest: Optional[Dict[str, Any]] = None
        manifest_path = self.data_dir / ps.MANIFEST_NAME
        if manifest_path.is_file():
            self.manifest = ps.read_manifest(self.data_dir)
        self.base_version: Optional[str] = (
            str(self.manifest["version"]) if self.manifest else None
        )
        self._needs_initial_publish = self.manifest is None
        self._dirty = False
        self._in_transaction = False
        self._user_version = SCHEMA_VERSION
        self._con = duckdb.connect(":memory:")
        self._con.execute("SET TimeZone = 'UTC'")
        self._init_schema()
        self._con.execute("BEGIN TRANSACTION")
        self._in_transaction = True

    # ------------------------------------------------------------------ setup
    def _init_schema(self) -> None:
        for ddl in _CREATE_TABLES:
            self._con.execute(ddl)
        if self.manifest:
            files = self.manifest.get("files") or {}
            draws_path = self.data_dir / str(files["draws"])
            runs_path = self.data_dir / str(files["runs"])
            state_path = self.data_dir / str(files["state"])
            for label, path in (
                ("draws", draws_path),
                ("runs", runs_path),
                ("state", state_path),
            ):
                if not path.is_file():
                    raise FileNotFoundError(f"Snapshot {label} file missing: {path}")
            self._con.execute(
                "CREATE TEMP VIEW _parquet_draws AS SELECT * FROM read_parquet('"
                + ps._sql_path(draws_path)
                + "')"
            )
            self._con.execute(
                "CREATE TEMP VIEW _parquet_runs AS SELECT * FROM read_parquet('"
                + ps._sql_path(runs_path)
                + "')"
            )
            self._con.execute(_LOAD_DRAWS)
            self._con.execute(_LOAD_RUNS)
            self._con.execute(_LOAD_PICKS)
            self._con.execute(_LOAD_POOLS)
            self._con.execute("DROP VIEW _parquet_draws")
            self._con.execute("DROP VIEW _parquet_runs")
            state_rows = json.loads(state_path.read_text(encoding="utf-8"))
            if state_rows:
                self._con.executemany(
                    "INSERT INTO model_state(key, value, updated_at) VALUES (?, ?, ?)",
                    [
                        (
                            str(row["key"]),
                            "" if row.get("value") is None else str(row["value"]),
                            str(row.get("updated_at") or ""),
                        )
                        for row in state_rows
                    ],
                )

        # Attach auto-increment defaults after loading, starting past existing ids.
        for table in _ID_TABLES:
            seq = f"seq_{table}_id"
            max_id = int(self._con.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0])
            self._con.execute(f"CREATE SEQUENCE {seq} START WITH {max_id + 1}")
            self._con.execute(
                f"ALTER TABLE {table} ALTER COLUMN id SET DEFAULT nextval('{seq}')"
            )

    # --------------------------------------------------------------- metadata
    @property
    def version(self) -> Optional[str]:
        return self.base_version

    @property
    def exists(self) -> bool:
        return self.manifest is not None

    @property
    def needs_initial_publish(self) -> bool:
        return self._needs_initial_publish

    def compact(self) -> None:
        """Republish the current state as a new immutable snapshot."""
        self._dirty = True
        self.commit()

    @property
    def snapshot_info(self) -> Dict[str, Any]:
        if not self.manifest:
            return {"version": None, "counts": None, "bytes": None}
        return {
            "version": self.manifest.get("version"),
            "created_at": self.manifest.get("created_at"),
            "counts": self.manifest.get("counts"),
            "bytes": self.manifest.get("bytes"),
            "files": self.manifest.get("files"),
            "compression": self.manifest.get("compression"),
            "schema_version": self.manifest.get("schema_version", SCHEMA_VERSION),
        }

    # -------------------------------------------------------------- execution
    def _params(self, params: Any) -> Optional[Any]:
        if params is None or params == () or params == []:
            return None
        if isinstance(params, dict):
            return params
        return list(params)

    def _write_lastrowid(self, table: str, rowcount: Optional[int]) -> Optional[int]:
        if table not in _ID_TABLES:
            return None
        try:
            val = self._con.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0]
            return int(val)
        except Exception:  # pragma: no cover - defensive
            return None

    def execute(self, sql: str, params: Any = ()) -> DuckCursor:
        stripped = sql.strip()
        if not stripped:
            return _empty_cursor()
        keyword = _first_keyword(stripped)
        if keyword == "PRAGMA":
            return self._execute_pragma(stripped)
        if keyword in ("ANALYZE", "VACUUM", "OPTIMIZE"):
            return _empty_cursor()
        if keyword in _READ_ONLY_PREFIXES:
            p = self._params(params)
            if p is None:
                self._con.execute(sql)
            else:
                self._con.execute(sql, p)
            return DuckCursor(self._con, has_result=True)

        target_match = _INSERT_TARGET_RE.match(stripped)
        target = target_match.group(1).lower() if target_match else ""
        p = self._params(params)
        if p is None:
            self._con.execute(sql)
        else:
            self._con.execute(sql, p)
        rowcount = None
        try:
            rowcount = int(self._con.rowcount)  # type: ignore[attr-defined]
        except Exception:
            rowcount = None
        self._dirty = True
        lastrowid = self._write_lastrowid(target, rowcount)
        return _empty_cursor(lastrowid=lastrowid, rowcount=rowcount)

    def executemany(self, sql: str, seq_of_params: Sequence[Any]) -> DuckCursor:
        rows = list(seq_of_params)
        p = self._params(rows)
        self._con.executemany(sql, p or [])
        self._dirty = True
        target_match = _INSERT_TARGET_RE.match(sql)
        target = target_match.group(1).lower() if target_match else ""
        lastrowid = self._write_lastrowid(target, None)
        return _empty_cursor(lastrowid=lastrowid, rowcount=len(rows))

    def executescript(self, script: str) -> DuckCursor:
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)
        return _empty_cursor()

    def _execute_pragma(self, sql: str) -> DuckCursor:
        body = sql[len("PRAGMA") :].strip()
        if "=" in body:
            name, value = body.split("=", 1)
            name = name.strip().lower()
            value = value.strip()
            if name == "user_version":
                self._user_version = int(value)
            return _empty_cursor()
        m = re.match(r"^([A-Za-z_]+)\s*\((.*)\)\s*$", body)
        if m:
            name = m.group(1).lower()
            arg = m.group(2).strip().strip("'\"")
        else:
            name = body.strip().lower()
            arg = ""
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
        # Unknown / setting-style pragmas (wal_checkpoint, optimize, busy_timeout,
        # synchronous, ...) are harmless no-ops on an in-memory engine.
        return _empty_cursor()

    # ------------------------------------------------------------ transactions
    def rollback(self) -> None:
        if self._in_transaction:
            try:
                self._con.execute("ROLLBACK")
            except Exception:
                pass
        self._con.execute("BEGIN TRANSACTION")
        self._in_transaction = True
        self._dirty = False

    def commit(self) -> None:
        if not self._dirty and not self._needs_initial_publish:
            return
        with ps._data_dir_lock(self.data_dir):
            current_version = None
            if (self.data_dir / ps.MANIFEST_NAME).is_file():
                current_version = str(ps.read_manifest(self.data_dir)["version"])
            if current_version != self.base_version:
                raise ParquetVersionConflictError(
                    "Snapshot changed since this connection opened "
                    f"(loaded {self.base_version!r}, current {current_version!r}); reload and retry"
                )
            issues = audit_legacy_tables(self._con, strict=False, limit=20)
            if issues:
                try:
                    self.rollback()
                except Exception:
                    pass
                raise ParquetAuditError(
                    "Parquet snapshot audit failed: " + "; ".join(issues[:5])
                )
            try:
                manifest = self._publish_snapshot()
            except Exception:
                if self._in_transaction:
                    try:
                        self.rollback()
                    except Exception:
                        pass
                raise
            self.manifest = manifest
            self.base_version = str(manifest["version"])
            self._dirty = False
            self._needs_initial_publish = False

    def _publish_snapshot(self) -> Dict[str, Any]:
        data_root = self.data_dir
        versions_root = data_root / ps.VERSIONS_DIR
        versions_root.mkdir(parents=True, exist_ok=True)
        ver = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        while (versions_root / ver).exists():
            ver = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        final_dir = versions_root / ver
        staging = versions_root / f".{ver}.tmp"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)

        counts = {
            "draws": int(self._con.execute("SELECT COUNT(*) FROM draws").fetchone()[0]),
            "prediction_runs": int(
                self._con.execute("SELECT COUNT(*) FROM prediction_runs").fetchone()[0]
            ),
            "prediction_picks": int(
                self._con.execute("SELECT COUNT(*) FROM prediction_picks").fetchone()[0]
            ),
            "prediction_pools": int(
                self._con.execute("SELECT COUNT(*) FROM prediction_pools").fetchone()[0]
            ),
            "model_state": int(
                self._con.execute("SELECT COUNT(*) FROM model_state").fetchone()[0]
            ),
        }
        state_rows = [
            {"key": str(row[0]), "value": "" if row[1] is None else str(row[1]), "updated_at": str(row[2])}
            for row in self._con.execute(
                "SELECT key, value, updated_at FROM model_state ORDER BY key"
            ).fetchall()
        ]

        committed = False
        try:
            self._build_export_tables()
            picks_in_pq = int(
                self._con.execute(
                    "SELECT COALESCE(SUM(COALESCE(len(main_numbers), 0) "
                    "+ CASE WHEN special_number IS NOT NULL THEN 1 ELSE 0 END), 0) FROM runs_p"
                ).fetchone()[0]
            )
            if picks_in_pq != counts["prediction_picks"]:
                raise ParquetAuditError(
                    f"Pick count mismatch: parquet has {picks_in_pq}, "
                    f"working tables have {counts['prediction_picks']}"
                )
            pools_in_pq = int(
                self._con.execute(
                    "SELECT COALESCE(SUM((pool_6 IS NOT NULL)::INT + (pool_10 IS NOT NULL)::INT "
                    "+ (pool_14 IS NOT NULL)::INT + (pool_20 IS NOT NULL)::INT), 0) FROM runs_p"
                ).fetchone()[0]
            )
            if pools_in_pq != counts["prediction_pools"]:
                raise ParquetAuditError(
                    f"Pool count mismatch: parquet has {pools_in_pq}, "
                    f"working tables have {counts['prediction_pools']}"
                )
            issues = ps._audit_snapshot_tables(self._con, strict=False)
            if issues:
                raise ParquetAuditError(
                    "Parquet snapshot audit failed: " + "; ".join(issues[:5])
                )

            draws_path = staging / "draws.parquet"
            runs_path = staging / "runs.parquet"
            self._con.execute(
                f"COPY (SELECT * FROM draws_p ORDER BY issue_key) TO '{ps._sql_path(draws_path)}' "
                "(FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 100000)"
            )
            self._con.execute(
                f"COPY (SELECT * FROM runs_p ORDER BY run_id) TO '{ps._sql_path(runs_path)}' "
                "(FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 100000)"
            )
            state_path = staging / "state.json"
            state_path.write_text(
                json.dumps(state_rows, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            for path in (draws_path, runs_path, state_path):
                ps._fsync_file(path)

            self._drop_export_tables()
            self._con.execute("COMMIT")
            committed = True
            self._in_transaction = False

            os.replace(staging, final_dir)
            manifest = {
                "format": ps.SNAPSHOT_FORMAT,
                "version": ver,
                "created_at": ps._utc_now(),
                "schema_version": SCHEMA_VERSION,
                "parent_version": self.base_version,
                "generator": "parquet_db",
                "counts": counts,
                "files": {
                    "draws": f"{ps.VERSIONS_DIR}/{ver}/draws.parquet",
                    "runs": f"{ps.VERSIONS_DIR}/{ver}/runs.parquet",
                    "state": f"{ps.VERSIONS_DIR}/{ver}/state.json",
                },
                "bytes": {
                    "draws": (final_dir / "draws.parquet").stat().st_size,
                    "runs": (final_dir / "runs.parquet").stat().st_size,
                    "state": (final_dir / "state.json").stat().st_size,
                },
                "compression": "zstd",
            }
            ps._write_json(data_root / ps.MANIFEST_NAME, manifest)
            ps._prune_versions(data_root, self.keep_versions, ver)
            return manifest
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            try:
                self._drop_export_tables()
            except Exception:
                pass
            raise
        finally:
            if not self._in_transaction:
                self._con.execute("BEGIN TRANSACTION")
                self._in_transaction = True

    def _build_export_tables(self) -> None:
        self._con.execute(
            """
            CREATE OR REPLACE TEMP TABLE draws_p AS
            SELECT
              issue_no,
              CAST(draw_date AS DATE) AS draw_date,
              CAST(numbers_json AS UTINYINT[6]) AS numbers,
              CAST(special_number AS UTINYINT) AS special_number,
              source,
              CAST(created_at AS TIMESTAMPTZ) AS created_at,
              CAST(updated_at AS TIMESTAMPTZ) AS updated_at,
              CAST(replace(issue_no, '/', '') AS INTEGER) AS issue_key
            FROM draws
            ORDER BY issue_key
            """
        )
        self._con.execute(
            """
            CREATE OR REPLACE TEMP TABLE _export_picks_agg AS
            SELECT
              run_id,
              list(CAST(number AS UTINYINT) ORDER BY rank) FILTER (WHERE pick_type = 'MAIN') AS main_numbers,
              list(CAST(score AS DOUBLE) ORDER BY rank) FILTER (WHERE pick_type = 'MAIN') AS main_scores,
              list(CAST(reason AS VARCHAR) ORDER BY rank) FILTER (WHERE pick_type = 'MAIN') AS main_reasons,
              any_value(CAST(number AS UTINYINT)) FILTER (WHERE pick_type = 'SPECIAL') AS special_number,
              any_value(CAST(score AS DOUBLE)) FILTER (WHERE pick_type = 'SPECIAL') AS special_score,
              any_value(CAST(reason AS VARCHAR)) FILTER (WHERE pick_type = 'SPECIAL') AS special_reason
            FROM prediction_picks
            GROUP BY run_id
            """
        )
        self._con.execute(
            """
            CREATE OR REPLACE TEMP TABLE _export_pools_agg AS
            SELECT
              run_id,
              any_value(CASE WHEN pool_size = 6 THEN CAST(numbers_json AS UTINYINT[]) END) AS pool_6,
              any_value(CASE WHEN pool_size = 10 THEN CAST(numbers_json AS UTINYINT[]) END) AS pool_10,
              any_value(CASE WHEN pool_size = 14 THEN CAST(numbers_json AS UTINYINT[]) END) AS pool_14,
              any_value(CASE WHEN pool_size = 20 THEN CAST(numbers_json AS UTINYINT[]) END) AS pool_20
            FROM prediction_pools
            GROUP BY run_id
            """
        )
        self._con.execute(
            """
            CREATE OR REPLACE TEMP TABLE runs_p AS
            SELECT
              CAST(r.id AS BIGINT) AS run_id,
              r.issue_no,
              CAST(replace(r.issue_no, '/', '') AS INTEGER) AS issue_key,
              r.strategy,
              r.status,
              CAST(r.hit_count AS SMALLINT) AS hit_count,
              CAST(r.hit_rate AS DOUBLE) AS hit_rate,
              CAST(r.hit_count_10 AS SMALLINT) AS hit_count_10,
              CAST(r.hit_rate_10 AS DOUBLE) AS hit_rate_10,
              CAST(r.hit_count_14 AS SMALLINT) AS hit_count_14,
              CAST(r.hit_rate_14 AS DOUBLE) AS hit_rate_14,
              CAST(r.hit_count_20 AS SMALLINT) AS hit_count_20,
              CAST(r.hit_rate_20 AS DOUBLE) AS hit_rate_20,
              CAST(r.special_hit AS TINYINT) AS special_hit,
              CAST(r.created_at AS TIMESTAMPTZ) AS created_at,
              CAST(r.reviewed_at AS TIMESTAMPTZ) AS reviewed_at,
              p.main_numbers,
              p.main_scores,
              p.main_reasons,
              p.special_number,
              p.special_score,
              p.special_reason,
              pl.pool_6,
              pl.pool_10,
              pl.pool_14,
              pl.pool_20
            FROM prediction_runs r
            LEFT JOIN _export_picks_agg p ON p.run_id = r.id
            LEFT JOIN _export_pools_agg pl ON pl.run_id = r.id
            ORDER BY r.id
            """
        )

    def _drop_export_tables(self) -> None:
        for name in ("runs_p", "draws_p", "_export_pools_agg", "_export_picks_agg"):
            try:
                self._con.execute(f"DROP TABLE IF EXISTS {name}")
            except Exception:
                pass

    # ---------------------------------------------------------------- lifecycle
    def close(self) -> None:
        if getattr(self, "_con", None) is None:
            return
        try:
            if self._in_transaction:
                self._con.execute("ROLLBACK")
        except Exception:
            pass
        self._in_transaction = False
        self._con.close()
        self._con = None  # type: ignore[assignment]

    def __enter__(self) -> "ParquetDatabase":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is not None:
            try:
                self.rollback()
            except Exception:
                pass
        self.close()


def _legacy_audit_queries(strict: bool) -> List[str]:
    queries: List[str] = [
        """
        SELECT 'draw ' || COALESCE(issue_no, '<null>') || ': invalid issue/date/numbers'
        FROM draws
        WHERE issue_no IS NULL
           OR NOT regexp_matches(issue_no, '^[0-9]{2}/[0-9]{3}$')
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
           OR NOT regexp_matches(issue_no, '^[0-9]{2}/[0-9]{3}$')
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
    """Validate legacy-shaped tables/views exposed by ``conn``.

    ``conn`` may be a ``ParquetDatabase``, raw DuckDB connection, or the
    read-only ``ParquetStore`` view layer.  With ``strict=True`` every run must
    also carry exactly 6 MAIN + 1 SPECIAL picks and all four pools; commits use
    ``strict=False`` so valid row-level state can be published while full
    completeness is enforced by ``check`` / restore.
    """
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
