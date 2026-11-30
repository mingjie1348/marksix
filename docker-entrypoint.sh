#!/bin/sh
set -eu

DB_PATH="${MARKSIX_DB:-/app/data/marksix_local.db}"
if [ ! -s "$DB_PATH" ]; then
  mkdir -p "$(dirname "$DB_PATH")"
  python3 marksix_local.py --db "$DB_PATH" bootstrap --csv Mark_Six.csv
fi

exec "$@"
