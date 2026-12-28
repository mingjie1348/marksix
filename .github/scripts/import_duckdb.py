#!/usr/bin/env python3
"""One-time migration of a cached single-file DuckDB into Parquet storage.

Used by GitHub Actions when the first Parquet cache miss can still restore the
previous DuckDB cache entry, avoiding a fragile full-history online bootstrap.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from marksix_db import TABLES, audit_legacy_tables, connect_db  # noqa: E402


def _quote(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def main() -> None:
    parser = argparse.ArgumentParser(description="Import cached DuckDB into Parquet directory")
    parser.add_argument("--src", required=True, help="Source .duckdb file")
    parser.add_argument("--out", required=True, help="Target Parquet directory")
    args = parser.parse_args()
    src = Path(args.src)
    out = Path(args.out)
    if not src.is_file():
        raise SystemExit(f"Source DuckDB not found: {src}")

    # Initialize a valid empty Parquet store first so manifest.json exists.
    store = connect_db(out)
    store.close()

    con = duckdb.connect(str(src), read_only=True)
    try:
        for table in TABLES:
            target = out / f"{table}.parquet"
            con.execute(
                f"COPY (SELECT * FROM {table}) TO {_quote(target)} "
                "(FORMAT PARQUET, COMPRESSION ZSTD)"
            )
    finally:
        con.close()

    store = connect_db(out)
    try:
        issues = audit_legacy_tables(store, strict=True, limit=20)
        if issues:
            raise SystemExit("Strict audit failed: " + "; ".join(issues[:5]))
        store.compact()
        print(f"Migrated DuckDB -> Parquet: {store.db_info}")
    finally:
        store.close()


if __name__ == "__main__":
    main()
