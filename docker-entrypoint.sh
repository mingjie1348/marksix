#!/bin/sh
set -eu

DB_PATH="${MARKSIX_DB:-/app/data/parquet_data}"
if ! python3 -c 'import sys; from marksix_db import database_exists; sys.exit(0 if database_exists(sys.argv[1]) else 1)' "$DB_PATH"; then
  mkdir -p "$DB_PATH"
  python3 marksix_local.py --db "$DB_PATH" bootstrap --source auto
fi

exec "$@"
