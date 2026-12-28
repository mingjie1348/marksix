#!/bin/sh
set -eu

DB_PATH="${MARKSIX_DB:-/app/data/marksix.duckdb}"
if [ ! -f "$DB_PATH" ]; then
  mkdir -p "$(dirname "$DB_PATH")"
  python3 marksix_local.py --db "$DB_PATH" bootstrap --source auto
fi

exec "$@"
