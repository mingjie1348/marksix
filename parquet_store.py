#!/usr/bin/env python3
"""Versioned Parquet snapshots: format, SQLite import, read-only layer, backup/restore.

The live write path lives in ``parquet_db.ParquetDatabase``.  This module owns
the immutable snapshot format and the helpers shared with the write layer:

* ``export_parquet_from_sqlite`` / CLI ``export``: exports the SQLite database
  into a versioned Parquet snapshot (draws, runs with nested picks/pools, state)
  using DuckDB + ZSTD, validates the result with SQL audits, then atomically
  switches ``current.json``.
* ``ParquetStore``: a read-only DuckDB query layer over the current snapshot.
  It recreates legacy-compatible views (``draws``, ``prediction_runs``,
  ``prediction_picks``, ``prediction_pools``, ``model_state``) so existing
  read queries and helpers from ``marksix_local`` / ``web_app`` can run
  unchanged against the snapshot.
* ``backup_snapshot`` / ``restore_snapshot``: portable zip bundles; restoring
  publishes a validated backup as a new immutable version (legacy SQLite
  backups are imported through ``export_parquet_from_sqlite``).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import zipfile
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence
from urllib.parse import quote

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_DATA_DIR = SCRIPT_DIR / "parquet_data"
DB_PATH_DEFAULT = str(SCRIPT_DIR / "marksix_local.db")

SNAPSHOT_FORMAT = "marksix-parquet-snapshot/v1"
MANIFEST_NAME = "current.json"
VERSIONS_DIR = "versions"
VERSION_RE = re.compile(r"^[A-Za-z0-9._-]+$")
READ_ONLY_PREFIXES = ("SELECT", "WITH", "DESCRIBE", "EXPLAIN", "SHOW", "SUMMARIZE")


_DATA_DIR_LOCKS: Dict[str, threading.Lock] = {}


@contextmanager
def _data_dir_lock(data_root: str | Path = DEFAULT_DATA_DIR):
    """Serialize snapshot publishers with a process + file lock."""
    root = Path(data_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    thread_lock = _DATA_DIR_LOCKS.setdefault(str(root), threading.Lock())
    with thread_lock:
        lock_path = root / ".write.lock"
        with lock_path.open("a+b") as fh:
            locked = False
            try:
                try:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                    locked = True
                except ImportError:  # pragma: no cover - Windows
                    import msvcrt

                    fh.seek(0)
                    if fh.read(1) == b"":
                        fh.write(b"0")
                        fh.flush()
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                    locked = True
                yield
            finally:
                if locked:
                    try:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except ImportError:  # pragma: no cover - Windows
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect_sqlite_ro(path: str | Path) -> sqlite3.Connection:
    resolved = Path(path).resolve()
    uri = "file:" + quote(resolved.as_posix(), safe="/:") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _sql_path(path: Path) -> str:
    return str(path).replace("'", "''")


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _fsync_file(path: Path) -> None:
    try:
        with path.open("rb") as fh:
            os.fsync(fh.fileno())
    except OSError:
        pass


def _sqlite_dataframe(conn: sqlite3.Connection, table: str):
    import pandas as pd

    cur = conn.execute(f"SELECT * FROM {table}")
    columns = [d[0] for d in cur.description]
    rows = cur.fetchall()
    return pd.DataFrame([tuple(r) for r in rows], columns=columns)


def _build_draws_table(con, df) -> None:
    con.register("raw_draws", df)
    con.execute(
        """
        CREATE TABLE draws_p AS
        SELECT
          issue_no,
          CAST(draw_date AS DATE) AS draw_date,
          CAST(numbers_json AS UTINYINT[6]) AS numbers,
          CAST(special_number AS UTINYINT) AS special_number,
          source,
          CAST(created_at AS TIMESTAMPTZ) AS created_at,
          CAST(updated_at AS TIMESTAMPTZ) AS updated_at,
          CAST(replace(issue_no, '/', '') AS INTEGER) AS issue_key
        FROM raw_draws
        ORDER BY issue_key
        """
    )


def _build_runs_table(con, df_runs, df_picks, df_pools) -> None:
    con.register("raw_runs", df_runs)
    con.register("raw_picks", df_picks)
    con.register("raw_pools", df_pools)
    con.execute(
        """
        CREATE TABLE picks_agg AS
        SELECT
          run_id,
          list(CAST(number AS UTINYINT) ORDER BY rank) FILTER (WHERE pick_type = 'MAIN') AS main_numbers,
          list(CAST(score AS DOUBLE) ORDER BY rank) FILTER (WHERE pick_type = 'MAIN') AS main_scores,
          list(CAST(reason AS VARCHAR) ORDER BY rank) FILTER (WHERE pick_type = 'MAIN') AS main_reasons,
          any_value(CAST(number AS UTINYINT)) FILTER (WHERE pick_type = 'SPECIAL') AS special_number,
          any_value(CAST(score AS DOUBLE)) FILTER (WHERE pick_type = 'SPECIAL') AS special_score,
          any_value(CAST(reason AS VARCHAR)) FILTER (WHERE pick_type = 'SPECIAL') AS special_reason
        FROM raw_picks
        GROUP BY run_id
        """
    )
    con.execute(
        """
        CREATE TABLE pools_agg AS
        SELECT
          run_id,
          any_value(CASE WHEN pool_size = 6 THEN CAST(numbers_json AS UTINYINT[]) END) AS pool_6,
          any_value(CASE WHEN pool_size = 10 THEN CAST(numbers_json AS UTINYINT[]) END) AS pool_10,
          any_value(CASE WHEN pool_size = 14 THEN CAST(numbers_json AS UTINYINT[]) END) AS pool_14,
          any_value(CASE WHEN pool_size = 20 THEN CAST(numbers_json AS UTINYINT[]) END) AS pool_20
        FROM raw_pools
        GROUP BY run_id
        """
    )
    con.execute(
        """
        CREATE TABLE runs_p AS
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
        FROM raw_runs r
        LEFT JOIN picks_agg p ON p.run_id = r.id
        LEFT JOIN pools_agg pl ON pl.run_id = r.id
        ORDER BY r.id
        """
    )


def _audit_snapshot_tables(con, *, strict: bool = True) -> List[str]:
    """Return invariant violations for the in-memory export tables.

    ``strict=True`` requires every run to carry 6 MAIN + 1 SPECIAL picks and
    all four candidate pools (used for SQLite imports and full checks).
    ``strict=False`` validates every non-null value but allows sparse runs,
    which lets the live write path publish valid partial work (for example a
    PENDING run created before its picks are written in the same transaction).
    """
    queries = [
        """
        SELECT 'draw ' || issue_no || ': invalid issue/date/numbers'
        FROM draws_p
        WHERE NOT regexp_matches(issue_no, '^[0-9]{2}/[0-9]{3}$')
           OR draw_date IS NULL
           OR numbers IS NULL
           OR len(numbers) <> 6
           OR len(list_distinct(numbers)) <> 6
           OR len(list_filter(numbers, lambda x: x >= 1 AND x <= 49)) <> 6
           OR special_number IS NULL
           OR special_number < 1 OR special_number > 49
           OR list_contains(numbers, special_number)
        LIMIT 20
        """,
        """
        SELECT 'draw ' || issue_no || ': duplicate issue'
        FROM draws_p GROUP BY issue_no HAVING count(*) > 1 LIMIT 20
        """,
        """
        SELECT 'draw ' || issue_key || ': duplicate issue_key'
        FROM draws_p GROUP BY issue_key HAVING count(*) > 1 LIMIT 20
        """,
        """
        SELECT 'run ' || run_id || ' (' || strategy || '): invalid issue/strategy/status or metrics'
        FROM runs_p
        WHERE NOT regexp_matches(issue_no, '^[0-9]{2}/[0-9]{3}$')
           OR trim(strategy) = ''
           OR status NOT IN ('PENDING', 'REVIEWED')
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
                OR special_hit IS NULL OR reviewed_at IS NULL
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
        LIMIT 20
        """,
        """
        SELECT 'run ' || run_id || ': duplicate run_id'
        FROM runs_p GROUP BY run_id HAVING count(*) > 1 LIMIT 20
        """,
        """
        SELECT 'run ' || issue_no || '/' || strategy || ': duplicate issue+strategy'
        FROM runs_p GROUP BY issue_no, strategy HAVING count(*) > 1 LIMIT 20
        """,
        (
            """
            SELECT 'run ' || run_id || ': invalid or missing picks'
            FROM runs_p
            WHERE main_numbers IS NULL OR len(main_numbers) <> 6
               OR len(list_distinct(main_numbers)) <> 6
               OR len(list_filter(main_numbers, lambda x: x >= 1 AND x <= 49)) <> 6
               OR main_scores IS NULL OR len(main_scores) <> 6
               OR main_reasons IS NULL OR len(main_reasons) <> 6
               OR len(list_filter(main_reasons, lambda r: r IS NULL OR trim(r) = '')) > 0
               OR special_number IS NULL OR special_number < 1 OR special_number > 49
               OR special_score IS NULL
               OR special_reason IS NULL OR trim(special_reason) = ''
               OR list_contains(main_numbers, special_number)
            LIMIT 20
            """
            if strict
            else """
            SELECT 'run ' || run_id || ': invalid picks'
            FROM runs_p
            WHERE (main_numbers IS NOT NULL AND (
                    len(main_numbers) <> 6
                    OR len(list_distinct(main_numbers)) <> 6
                    OR len(list_filter(main_numbers, lambda x: x >= 1 AND x <= 49)) <> 6
                    OR main_scores IS NULL OR len(main_scores) <> 6
                    OR main_reasons IS NULL OR len(main_reasons) <> 6
                    OR len(list_filter(main_reasons, lambda r: r IS NULL OR trim(r) = '')) > 0
                  ))
               OR (special_number IS NOT NULL AND (
                    special_number < 1 OR special_number > 49
                    OR special_score IS NULL
                    OR special_reason IS NULL OR trim(special_reason) = ''
                  ))
               OR (main_scores IS NOT NULL AND len(main_scores) <> COALESCE(len(main_numbers), 0))
               OR (main_reasons IS NOT NULL AND len(main_reasons) <> COALESCE(len(main_numbers), 0))
               OR (main_numbers IS NOT NULL AND special_number IS NOT NULL
                   AND list_contains(main_numbers, special_number))
            LIMIT 20
            """
        ),
    ]
    for size in (6, 10, 14, 20):
        if strict:
            queries.append(
                f"""
                SELECT 'run ' || run_id || ': invalid pool_{size}'
                FROM runs_p
                WHERE pool_{size} IS NULL
                   OR len(pool_{size}) <> {size}
                   OR len(list_distinct(pool_{size})) <> {size}
                   OR len(list_filter(pool_{size}, lambda x: x >= 1 AND x <= 49)) <> {size}
                LIMIT 20
                """
            )
        else:
            queries.append(
                f"""
                SELECT 'run ' || run_id || ': invalid pool_{size}'
                FROM runs_p
                WHERE pool_{size} IS NOT NULL
                  AND (
                   len(pool_{size}) <> {size}
                   OR len(list_distinct(pool_{size})) <> {size}
                   OR len(list_filter(pool_{size}, lambda x: x >= 1 AND x <= 49)) <> {size}
                  )
                LIMIT 20
                """
            )
    queries.append(
        """
        SELECT 'run ' || run_id || ': pool_6 does not match MAIN picks'
        FROM runs_p
        WHERE pool_6 IS NOT NULL AND main_numbers IS NOT NULL
          AND list_sort(pool_6) <> list_sort(main_numbers)
        LIMIT 20
        """
    )
    issues: List[str] = []
    reviewed_draw_check = (
        "OR (status = 'REVIEWED' AND NOT EXISTS ("
        " SELECT 1 FROM draws_p d WHERE d.issue_no = runs_p.issue_no))"
        if strict
        else ""
    )
    for query in queries:
        query = query.replace("{reviewed_draw_check}", reviewed_draw_check)
        issues.extend(str(row[0]) for row in con.execute(query).fetchall())
        if len(issues) >= 20:
            break
    return issues[:20]


def export_parquet_from_sqlite(
    db_path: str | Path,
    data_dir: str | Path = DEFAULT_DATA_DIR,
    *,
    version: Optional[str] = None,
    keep_versions: int = 5,
) -> Dict[str, Any]:
    """Export the SQLite database as a new immutable Parquet snapshot.

    SQLite is opened read-only.  The snapshot is written to a staging folder,
    audited in DuckDB, then renamed into ``versions/<version>`` and published
    by atomically replacing ``current.json``.
    """
    import duckdb

    src = Path(db_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"SQLite database not found: {src}")
    if keep_versions < 1:
        raise ValueError("keep_versions must be >= 1")
    data_root = Path(data_dir).resolve()
    versions_root = data_root / VERSIONS_DIR
    data_root.mkdir(parents=True, exist_ok=True)
    versions_root.mkdir(parents=True, exist_ok=True)

    ver = version or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    if not VERSION_RE.fullmatch(ver):
        raise ValueError(f"Invalid snapshot version: {ver!r}")
    final_dir = versions_root / ver
    if final_dir.exists():
        raise FileExistsError(f"Snapshot version already exists: {final_dir}")
    staging = versions_root / f".{ver}.tmp"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)

    sqlite_conn = _connect_sqlite_ro(src)
    try:
        df_draws = _sqlite_dataframe(sqlite_conn, "draws")
        df_runs = _sqlite_dataframe(sqlite_conn, "prediction_runs")
        df_picks = _sqlite_dataframe(sqlite_conn, "prediction_picks")
        df_pools = _sqlite_dataframe(sqlite_conn, "prediction_pools")
        df_state = _sqlite_dataframe(sqlite_conn, "model_state")
        # Tolerate older SQLite schemas: picks without pick_type are all MAIN
        # and runs missing v2 metric columns stay incomplete (strict audit
        # will reject such legacy backups instead of publishing bad data).
        if "pick_type" not in df_picks.columns:
            df_picks["pick_type"] = "MAIN"
        for column in (
            "special_hit", "hit_count_10", "hit_rate_10", "hit_count_14",
            "hit_rate_14", "hit_count_20", "hit_rate_20",
        ):
            if column not in df_runs.columns:
                df_runs[column] = None
    finally:
        sqlite_conn.close()

    state_rows = [
        {
            "key": str(row.key),
            "value": "" if row.value is None else str(row.value),
            "updated_at": "" if row.updated_at is None else str(row.updated_at),
        }
        for row in df_state.itertuples(index=False)
    ]
    state_rows.sort(key=lambda r: r["key"])

    con = duckdb.connect(":memory:")
    try:
        con.execute("SET TimeZone = 'UTC'")
        _build_draws_table(con, df_draws)
        _build_runs_table(con, df_runs, df_picks, df_pools)

        # Row-count checks before publishing.
        counts_in = {
            "draws": len(df_draws),
            "prediction_runs": len(df_runs),
            "prediction_picks": len(df_picks),
            "prediction_pools": len(df_pools),
            "model_state": len(df_state),
        }
        for table, expected in (
            ("draws_p", len(df_draws)),
            ("runs_p", len(df_runs)),
        ):
            actual = int(con.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
            if actual != expected:
                raise RuntimeError(f"Row count mismatch for {table}: {actual} != {expected}")
        picks_in_pq = int(
            con.execute(
                "SELECT COALESCE(SUM(len(main_numbers) + CASE WHEN special_number IS NOT NULL THEN 1 ELSE 0 END), 0) FROM runs_p"
            ).fetchone()[0]
        )
        if picks_in_pq != len(df_picks):
            raise RuntimeError(f"Pick count mismatch: parquet has {picks_in_pq}, sqlite has {len(df_picks)}")
        pools_in_pq = int(
            con.execute(
                "SELECT COALESCE(SUM((pool_6 IS NOT NULL)::INT + (pool_10 IS NOT NULL)::INT "
                "+ (pool_14 IS NOT NULL)::INT + (pool_20 IS NOT NULL)::INT), 0) FROM runs_p"
            ).fetchone()[0]
        )
        if pools_in_pq != len(df_pools):
            raise RuntimeError(f"Pool count mismatch: parquet has {pools_in_pq}, sqlite has {len(df_pools)}")

        issues = _audit_snapshot_tables(con)
        if issues:
            raise RuntimeError("Parquet snapshot audit failed: " + "; ".join(issues[:5]))

        draws_path = staging / "draws.parquet"
        runs_path = staging / "runs.parquet"
        con.execute(
            f"COPY (SELECT * FROM draws_p ORDER BY issue_key) TO '{_sql_path(draws_path)}' "
            "(FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 100000)"
        )
        con.execute(
            f"COPY (SELECT * FROM runs_p ORDER BY run_id) TO '{_sql_path(runs_path)}' "
            "(FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 100000)"
        )
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    finally:
        con.close()

    state_path = staging / "state.json"
    state_path.write_text(json.dumps(state_rows, ensure_ascii=False, indent=2), encoding="utf-8")
    for path in (draws_path, runs_path, state_path):
        _fsync_file(path)

    os.replace(staging, final_dir)

    manifest = {
        "format": SNAPSHOT_FORMAT,
        "version": ver,
        "created_at": _utc_now(),
        "source_sqlite": str(src),
        "counts": counts_in,
        "files": {
            "draws": f"{VERSIONS_DIR}/{ver}/draws.parquet",
            "runs": f"{VERSIONS_DIR}/{ver}/runs.parquet",
            "state": f"{VERSIONS_DIR}/{ver}/state.json",
        },
        "bytes": {
            "draws": (final_dir / "draws.parquet").stat().st_size,
            "runs": (final_dir / "runs.parquet").stat().st_size,
            "state": (final_dir / "state.json").stat().st_size,
        },
        "compression": "zstd",
    }
    _write_json(data_root / MANIFEST_NAME, manifest)
    _prune_versions(data_root, keep_versions, ver)
    return manifest


def _prune_versions(data_root: Path, keep_versions: int, current_version: str) -> None:
    versions_root = data_root / VERSIONS_DIR
    if not versions_root.is_dir():
        return
    versions = []
    for entry in versions_root.iterdir():
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        if entry.name == current_version:
            continue
        versions.append(entry)
    versions.sort(key=lambda p: (p.stat().st_mtime_ns, p.name))
    allowed_old = max(0, keep_versions - 1)
    for old in versions[:-allowed_old] if allowed_old else versions:
        shutil.rmtree(old, ignore_errors=True)


def read_manifest(data_dir: str | Path = DEFAULT_DATA_DIR) -> Dict[str, Any]:
    data_root = Path(data_dir).resolve()
    path = data_root / MANIFEST_NAME
    if not path.is_file():
        raise FileNotFoundError(f"Parquet snapshot manifest not found: {path}")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("format") != SNAPSHOT_FORMAT:
        raise ValueError(f"Unsupported snapshot format: {manifest.get('format')!r}")
    return manifest


class CompatRow:
    """Minimal sqlite3.Row-compatible mapping used by the read-only layer."""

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


class CompatCursor:
    """sqlite3.Cursor-like wrapper returning CompatRow objects."""

    def __init__(self, cursor) -> None:
        self._cursor = cursor
        self.description = cursor.description

    def _keys(self) -> List[str]:
        return [d[0] for d in (self._cursor.description or [])]

    def fetchall(self) -> List[CompatRow]:
        keys = self._keys()
        return [CompatRow(keys, row) for row in self._cursor.fetchall()]

    def fetchone(self) -> Optional[CompatRow]:
        row = self._cursor.fetchone()
        if row is None:
            return None
        return CompatRow(self._keys(), row)

    def fetchmany(self, size: int = 1) -> List[CompatRow]:
        keys = self._keys()
        return [CompatRow(keys, row) for row in self._cursor.fetchmany(size)]

    def __iter__(self):
        return iter(self.fetchall())


_COMPAT_VIEW_SQL = (
    """
    CREATE VIEW draws AS
    SELECT
      issue_no,
      strftime(draw_date, '%Y-%m-%d') AS draw_date,
      to_json(CAST(numbers AS UTINYINT[])) AS numbers_json,
      CAST(special_number AS INTEGER) AS special_number,
      source,
      strftime(timezone('UTC', created_at), '%Y-%m-%dT%H:%M:%S.%f+00:00') AS created_at,
      strftime(timezone('UTC', updated_at), '%Y-%m-%dT%H:%M:%S.%f+00:00') AS updated_at
    FROM _draws
    """,
    """
    CREATE VIEW prediction_runs AS
    SELECT
      CAST(run_id AS INTEGER) AS id,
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
    FROM _runs
    """,
    """
    CREATE VIEW prediction_picks AS
    WITH main_picks AS (
      SELECT
        r.run_id AS run_id,
        'MAIN' AS pick_type,
        CAST(r.main_numbers[i] AS INTEGER) AS number,
        CAST(i AS INTEGER) AS rank,
        CAST(r.main_scores[i] AS DOUBLE) AS score,
        CAST(r.main_reasons[i] AS VARCHAR) AS reason
      FROM _runs r,
           LATERAL (SELECT unnest(generate_series(1, len(r.main_numbers))) AS i)
    ),
    special_picks AS (
      SELECT
        run_id,
        'SPECIAL' AS pick_type,
        CAST(special_number AS INTEGER) AS number,
        1 AS rank,
        CAST(special_score AS DOUBLE) AS score,
        CAST(special_reason AS VARCHAR) AS reason
      FROM _runs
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
      ) AS INTEGER) AS id,
      CAST(run_id AS INTEGER) AS run_id,
      pick_type,
      number,
      rank,
      score,
      reason
    FROM all_picks
    """,
    """
    CREATE VIEW prediction_pools AS
    WITH pools_long AS (
      SELECT run_id, 6 AS pool_size, pool_6 AS numbers, created_at
      FROM _runs WHERE pool_6 IS NOT NULL
      UNION ALL
      SELECT run_id, 10 AS pool_size, pool_10 AS numbers, created_at
      FROM _runs WHERE pool_10 IS NOT NULL
      UNION ALL
      SELECT run_id, 14 AS pool_size, pool_14 AS numbers, created_at
      FROM _runs WHERE pool_14 IS NOT NULL
      UNION ALL
      SELECT run_id, 20 AS pool_size, pool_20 AS numbers, created_at
      FROM _runs WHERE pool_20 IS NOT NULL
    )
    SELECT
      CAST(row_number() OVER (ORDER BY run_id, pool_size) AS INTEGER) AS id,
      CAST(run_id AS INTEGER) AS run_id,
      pool_size,
      to_json(CAST(numbers AS UTINYINT[])) AS numbers_json,
      strftime(timezone('UTC', created_at), '%Y-%m-%dT%H:%M:%S.%f+00:00') AS created_at
    FROM pools_long
    """,
    """
    CREATE VIEW model_state AS
    SELECT key, value, updated_at FROM _state
    """,
)


class ParquetStore:
    """Read-only DuckDB query layer over a Parquet snapshot."""

    def __init__(self, data_dir: str | Path = DEFAULT_DATA_DIR) -> None:
        import duckdb

        self.data_dir = Path(data_dir).resolve()
        self.manifest = read_manifest(self.data_dir)
        self.version = str(self.manifest["version"])
        files = self.manifest.get("files") or {}
        self.draws_path = self.data_dir / str(files["draws"])
        self.runs_path = self.data_dir / str(files["runs"])
        self.state_path = self.data_dir / str(files["state"])
        for label, path in (
            ("draws", self.draws_path),
            ("runs", self.runs_path),
            ("state", self.state_path),
        ):
            if not path.is_file():
                raise FileNotFoundError(f"Snapshot {label} file missing: {path}")

        self.conn = duckdb.connect(":memory:")
        try:
            self.conn.execute("SET TimeZone = 'UTC'")
            self.conn.execute(
                f"CREATE VIEW _draws AS SELECT * FROM read_parquet('{_sql_path(self.draws_path)}')"
            )
            self.conn.execute(
                f"CREATE VIEW _runs AS SELECT * FROM read_parquet('{_sql_path(self.runs_path)}')"
            )
            state_rows = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.conn.execute("CREATE TABLE _state (key VARCHAR, value VARCHAR, updated_at VARCHAR)")
            if state_rows:
                self.conn.executemany(
                    "INSERT INTO _state VALUES (?, ?, ?)",
                    [
                        (str(r["key"]), str(r["value"]), str(r["updated_at"]))
                        for r in state_rows
                    ],
                )
            for sql in _COMPAT_VIEW_SQL:
                self.conn.execute(sql)
        except Exception:
            self.conn.close()
            raise

    def snapshot_info(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "created_at": self.manifest.get("created_at"),
            "counts": self.manifest.get("counts"),
            "bytes": self.manifest.get("bytes"),
            "files": self.manifest.get("files"),
            "compression": self.manifest.get("compression"),
        }

    @staticmethod
    def _ensure_read_only(sql: str) -> None:
        stripped = sql
        # Skip leading whitespace and -- / /* */ comments.
        while True:
            stripped = stripped.lstrip()
            if stripped.startswith("--"):
                newline = stripped.find("\n")
                stripped = "" if newline < 0 else stripped[newline + 1 :]
                continue
            if stripped.startswith("/*"):
                end = stripped.find("*/")
                if end < 0:
                    raise ValueError("ParquetStore is read-only: unterminated comment")
                stripped = stripped[end + 2 :]
                continue
            break
        first = stripped.split(None, 1)[0].upper() if stripped else ""
        if first not in READ_ONLY_PREFIXES:
            raise ValueError(f"ParquetStore is read-only: {first or 'empty'} statement rejected")

    def execute(self, sql: str, params: Any = None) -> CompatCursor:
        self._ensure_read_only(sql)
        if params is None or params == () or params == []:
            cursor = self.conn.execute(sql)
        elif isinstance(params, dict):
            cursor = self.conn.execute(sql, params)
        else:
            cursor = self.conn.execute(sql, list(params))
        return CompatCursor(cursor)

    def query(self, sql: str, params: Any = None) -> List[Dict[str, Any]]:
        rows = self.execute(sql, params).fetchall()
        return [{k: row[k] for k in row.keys()} for row in rows]

    def close(self) -> None:
        self.conn.close()

    def commit(self) -> None:  # no-op compatibility for read paths
        pass

    def rollback(self) -> None:  # no-op compatibility for read paths
        pass

    def __enter__(self) -> "ParquetStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _normalize(value: Any) -> Any:
    if isinstance(value, CompatRow):
        return {k: _normalize(value[k]) for k in value.keys()}
    if isinstance(value, sqlite3.Row):
        return {k: _normalize(value[k]) for k in value.keys()}
    if isinstance(value, dict):
        return {str(k): _normalize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(v) for v in value]
    if isinstance(value, float):
        return round(value, 12)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _values_equal(a: Any, b: Any, tol: float = 1e-9) -> bool:
    a = _normalize(a)
    b = _normalize(b)
    if isinstance(a, float) or isinstance(b, float):
        try:
            fa, fb = float(a), float(b)
        except (TypeError, ValueError):
            return a == b
        return abs(fa - fb) <= tol * max(1.0, abs(fa), abs(fb))
    if isinstance(a, dict) and isinstance(b, dict):
        if set(a) != set(b):
            return False
        return all(_values_equal(a[k], b[k], tol) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return False
        return all(_values_equal(x, y, tol) for x, y in zip(a, b))
    return a == b


def _diff_summary(a: Any, b: Any, limit: int = 300) -> str:
    sa = json.dumps(_normalize(a), ensure_ascii=False, sort_keys=True, default=str)
    sb = json.dumps(_normalize(b), ensure_ascii=False, sort_keys=True, default=str)
    if sa == sb:
        return "values differ within float formatting tolerance"
    for i, (ca, cb) in enumerate(zip(sa, sb)):
        if ca != cb:
            start = max(0, i - 40)
            return f"sqlite={sa[start:start+limit]!r} ... parquet={sb[start:start+limit]!r}"
    return f"sqlite={sa[:limit]!r} ... parquet={sb[:limit]!r}"


def _legacy_snapshot_error(path: Path) -> str:
    return f"Not a Mark Six Parquet backup bundle: {path}"


def backup_snapshot(
    data_dir: str | Path = DEFAULT_DATA_DIR,
    output_path: str | Path = "marksix-backup.zip",
    *,
    force: bool = False,
) -> Path:
    """Create a portable zip bundle of the current immutable snapshot."""
    data_root = Path(data_dir).resolve()
    manifest = read_manifest(data_root)
    output = Path(output_path).expanduser()
    if output.exists() and not force:
        raise FileExistsError(f"Backup already exists: {output} (use --force to overwrite)")
    try:
        output.resolve().relative_to(data_root)
    except ValueError:
        pass
    else:
        raise ValueError("Backup output must be outside the snapshot data directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{output.name}.", suffix=".tmp", dir=str(output.parent)
    )
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        with zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("current.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            for label, rel in (manifest.get("files") or {}).items():
                src = data_root / str(rel)
                if not src.is_file():
                    raise FileNotFoundError(f"Snapshot {label} file missing: {src}")
                zf.write(src, arcname=str(rel).replace("\\", "/"))
        os.replace(temp_path, output)
    finally:
        temp_path.unlink(missing_ok=True)
    return output


def _safe_archive_member(name: str) -> bool:
    cleaned = name.replace("\\", "/")
    return not (cleaned.startswith("/") or ".." in cleaned.split("/"))


def restore_snapshot(
    input_path: str | Path,
    data_dir: str | Path = DEFAULT_DATA_DIR,
    *,
    force: bool = False,
    keep_versions: int = 5,
) -> Dict[str, Any]:
    """Publish a backup bundle (or legacy SQLite file) as a new snapshot.

    Restoring never edits old versions in place: the backup is validated and
    installed as a new immutable version, then ``current.json`` is switched
    atomically.  A failed validation leaves the current snapshot untouched.
    """
    source = Path(input_path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Backup not found: {source}")
    data_root = Path(data_dir).resolve()
    current_manifest_path = data_root / MANIFEST_NAME
    if current_manifest_path.exists() and not force:
        raise FileExistsError(
            f"Target data directory already exists: {data_root} (use --force to overwrite)"
        )

    with source.open("rb") as fh:
        magic = fh.read(16)
    if magic.startswith(b"SQLite format 3"):
        # Legacy SQLite backup: run the strict SQLite -> Parquet import.
        manifest = export_parquet_from_sqlite(
            source, data_root, keep_versions=max(1, keep_versions)
        )
        manifest["restored_from_legacy_sqlite"] = str(source)
        _write_json(data_root / MANIFEST_NAME, manifest)
        return manifest

    with tempfile.TemporaryDirectory(prefix="marksix-restore-") as tmp:
        tmp_root = Path(tmp)
        try:
            with zipfile.ZipFile(source, "r") as zf:
                names = set(zf.namelist())
                if "current.json" not in names:
                    raise ValueError(_legacy_snapshot_error(source))
                for name in names:
                    if not _safe_archive_member(name):
                        raise ValueError(f"Unsafe path in backup archive: {name!r}")
                manifest = json.loads(zf.read("current.json").decode("utf-8"))
                if manifest.get("format") != SNAPSHOT_FORMAT:
                    raise ValueError(f"Unsupported snapshot format: {manifest.get('format')!r}")
                files = manifest.get("files") or {}
                if set(files) != {"draws", "runs", "state"}:
                    raise ValueError("Backup manifest is missing snapshot files")
                for label, rel in files.items():
                    member = str(rel).replace("\\", "/")
                    if member not in names:
                        raise ValueError(f"Backup archive is missing {member}")
                    target = tmp_root / member
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(zf.read(member))
            # Point a temp manifest at the extracted files and validate both
            # the read layer and full record invariants before publishing.
            temp_manifest = dict(manifest)
            temp_manifest["files"] = {
                key: str(rel).replace("\\", "/") for key, rel in files.items()
            }
            _write_json(tmp_root / MANIFEST_NAME, temp_manifest)
            with ParquetStore(tmp_root) as store:
                from parquet_db import audit_legacy_tables

                issues = audit_legacy_tables(store, strict=True, limit=20)
                if issues:
                    raise RuntimeError(
                        "Backup record validation failed: " + "; ".join(issues[:5])
                    )
        except zipfile.BadZipFile as exc:
            raise ValueError(_legacy_snapshot_error(source)) from exc

        data_root.mkdir(parents=True, exist_ok=True)
        versions_root = data_root / VERSIONS_DIR
        versions_root.mkdir(parents=True, exist_ok=True)
        ver = "restore-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        staging = versions_root / f".{ver}.tmp"
        final_dir = versions_root / ver
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        try:
            new_files: Dict[str, str] = {}
            new_bytes: Dict[str, int] = {}
            for label, src_rel in files.items():
                src = tmp_root / str(src_rel).replace("\\", "/")
                filename = src.name or f"{label}.bin"
                dst = staging / filename
                shutil.copyfile(src, dst)
                _fsync_file(dst)
                new_files[label] = f"{VERSIONS_DIR}/{ver}/{filename}"
                new_bytes[label] = dst.stat().st_size
            os.replace(staging, final_dir)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    restored_manifest = dict(manifest)
    restored_manifest["version"] = ver
    restored_manifest["restored_at"] = _utc_now()
    restored_manifest["restored_from"] = str(source)
    restored_manifest["files"] = new_files
    restored_manifest["bytes"] = new_bytes
    restored_manifest["generator"] = "parquet_store.restore_snapshot"
    with _data_dir_lock(data_root):
        _write_json(data_root / MANIFEST_NAME, restored_manifest)
        _prune_versions(data_root, max(1, keep_versions), ver)
    return restored_manifest


def _cmd_export(args: argparse.Namespace) -> int:
    manifest = export_parquet_from_sqlite(
        args.db, args.data_dir, version=args.version, keep_versions=args.keep
    )
    total = sum(manifest["bytes"].values())
    print(
        f"Exported snapshot {manifest['version']}: "
        f"draws={manifest['counts']['draws']} runs={manifest['counts']['prediction_runs']} "
        f"picks={manifest['counts']['prediction_picks']} pools={manifest['counts']['prediction_pools']} "
        f"size={total / 1024:.1f} KB -> {Path(args.data_dir).resolve()}"
    )
    return 0


def _cmd_info(args: argparse.Namespace) -> int:
    with ParquetStore(args.data_dir) as store:
        print(json.dumps(store.snapshot_info(), ensure_ascii=False, indent=2))
    return 0


def _cmd_query(args: argparse.Namespace) -> int:
    with ParquetStore(args.data_dir) as store:
        rows = store.query(args.sql)
    print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    export_p = sub.add_parser("export", help="Export SQLite database to a versioned Parquet snapshot")
    export_p.add_argument("--db", default=DB_PATH_DEFAULT)
    export_p.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    export_p.add_argument("--version", default=None)
    export_p.add_argument("--keep", type=int, default=5)
    export_p.set_defaults(func=_cmd_export)

    info_p = sub.add_parser("info", help="Show current snapshot manifest")
    info_p.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    info_p.set_defaults(func=_cmd_info)

    query_p = sub.add_parser("query", help="Run a read-only SQL query against the snapshot")
    query_p.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    query_p.add_argument("--sql", required=True)
    query_p.set_defaults(func=_cmd_query)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
