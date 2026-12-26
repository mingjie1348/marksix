#!/bin/sh
set -eu

DB_PATH="${MARKSIX_DB:-/app/data/parquet_data}"
if [ ! -f "$DB_PATH/current.json" ]; then
  mkdir -p "$(dirname "$DB_PATH")"
  python3 marksix_local.py --db "$DB_PATH" bootstrap --csv Mark_Six.csv
fi

exec "$@"
