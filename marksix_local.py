#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import csv
import io
import json
import math
import os
import re
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.request import Request, urlopen

SCRIPT_DIR = Path(__file__).resolve().parent
DB_PATH_DEFAULT = str(SCRIPT_DIR / "marksix_local.db")
CSV_PATH_DEFAULT = str(SCRIPT_DIR / "Mark_Six.csv")
OFFICIAL_URL_DEFAULT = "https://bet.hkjc.com/contentserver/jcbw/cmc/last30draw.json"
MARKSIX6_URL_DEFAULT = "https://api3.marksix6.net/lottery_api.php?type=hk"
LOTTERY_HK_URL_DEFAULT = "https://lottery.hk/en/mark-six/results/"
# GitHub Contents API is reachable from mainland China even when the live
# result sites are TLS-blocked. This public dataset is updated daily.
GITHUB_DATASET_API_DEFAULT = (
    "https://api.github.com/repos/marksixdata/marksix-draws-dataset/contents/data/hkjc.csv"
)
# The final draw of the year falls between December 28 and 31.
YEAR_END_ROLLOVER_DAY = 28
THIRD_PARTY_MAX_PAGES_DEFAULT = 60
THIRD_PARTY_URLS_DEFAULT: List[str] = [
    "https://lottolyzer.com/history/hong-kong/mark-six/page/1/per-page/50/summary-view",
]
MINED_CONFIG_KEY = "mined_strategy_config_v2"
MINED_CONFIG_REBUILD_INTERVAL = 50
# Config selection is validated on consecutive out-of-sample folds before a
# mined config is allowed to replace the default one.
MINED_FOLDS = 3
MINED_SELECTION_Z = 2.73  # same Bonferroni-aligned gate as strategy significance
REFRESH_REQUIRED_KEY = "refresh_required_v1"
SCHEMA_VERSION = 2
# Freshness detection: Mark Six draws happen roughly every 2-3 days, so a
# newest draw older than 4 days means the dataset has fallen behind (the
# GitHub dataset fallback can lag by up to a day). A missing/lapsed check
# signal means the automatic sync loop is no longer running.
FRESHNESS_MAX_DRAW_AGE_DAYS = 4.0
FRESHNESS_MAX_CHECK_AGE_SECONDS = 24 * 3600.0
FRESHNESS_STATE_KEYS = (
    "freshness_status",
    "freshness_checked_at",
    "freshness_reason",
    "freshness_latest_issue",
)
ALL_NUMBERS = list(range(1, 50))
ADAPTIVE_STRATEGY_ID = "coherence_adaptive_v3"
ADAPTIVE_ENSEMBLE_STRATEGY_ID = "ensemble_v3"
ADAPTIVE_EXPERT_IDS = ("balanced_v1", "hot_v1", "cold_rebound_v1", "momentum_v1")
ADAPTIVE_WEIGHT_FLOOR = 0.05
ADAPTIVE_PERFORMANCE_WINDOW = 120
ADAPTIVE_PERFORMANCE_DECAY = 0.98
ADAPTIVE_PRIOR_STRENGTH = 200.0
ADAPTIVE_COHERENCE_BETA = 0.25
STRATEGY_LABELS = {
    "balanced_v1": "组合策略",
    "hot_v1": "热号策略",
    "cold_rebound_v1": "冷号回补",
    "momentum_v1": "近期动量",
    "ensemble_v2": "集成投票",
    "pattern_mined_v1": "规律挖掘",
    ADAPTIVE_STRATEGY_ID: "一致性自适应集成",
    ADAPTIVE_ENSEMBLE_STRATEGY_ID: "自适应元集成",
}
STRATEGY_IDS = [
    "balanced_v1",
    "hot_v1",
    "cold_rebound_v1",
    "momentum_v1",
    "ensemble_v2",
    "pattern_mined_v1",
    ADAPTIVE_STRATEGY_ID,
    ADAPTIVE_ENSEMBLE_STRATEGY_ID,
]


@dataclass
class DrawRecord:
    issue_no: str
    draw_date: str
    numbers: List[int]
    special_number: int


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_draw_record(record: DrawRecord) -> None:
    if parse_issue(record.issue_no) is None:
        raise ValueError(f"Invalid issue number: {record.issue_no}")
    try:
        datetime.strptime(record.draw_date, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"Invalid draw date for {record.issue_no}: {record.draw_date}") from exc
    if len(record.numbers) != 6 or len(set(record.numbers)) != 6:
        raise ValueError(f"{record.issue_no} must contain 6 unique main numbers")
    if any(not isinstance(n, int) or not (1 <= n <= 49) for n in record.numbers):
        raise ValueError(f"{record.issue_no} contains a main number outside 1-49")
    if not isinstance(record.special_number, int) or not (1 <= record.special_number <= 49):
        raise ValueError(f"{record.issue_no} has an invalid special number")
    if record.special_number in record.numbers:
        raise ValueError(f"{record.issue_no} special number duplicates a main number")


def connect_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _create_schema(conn: sqlite3.Connection) -> None:
    statements = (
        """
        CREATE TABLE IF NOT EXISTS draws (
            issue_no TEXT PRIMARY KEY,
            draw_date TEXT NOT NULL,
            numbers_json TEXT NOT NULL,
            special_number INTEGER NOT NULL,
            source TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS prediction_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_no TEXT NOT NULL,
            strategy TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            hit_count INTEGER,
            hit_rate REAL,
            hit_count_10 INTEGER,
            hit_rate_10 REAL,
            hit_count_14 INTEGER,
            hit_rate_14 REAL,
            hit_count_20 INTEGER,
            hit_rate_20 REAL,
            special_hit INTEGER,
            created_at TEXT NOT NULL,
            reviewed_at TEXT,
            UNIQUE(issue_no, strategy)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS prediction_picks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            pick_type TEXT NOT NULL DEFAULT 'MAIN',
            number INTEGER NOT NULL,
            rank INTEGER NOT NULL,
            score REAL NOT NULL,
            reason TEXT NOT NULL,
            UNIQUE(run_id, number),
            FOREIGN KEY(run_id) REFERENCES prediction_runs(id) ON DELETE CASCADE
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS prediction_pools (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            pool_size INTEGER NOT NULL,
            numbers_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(run_id, pool_size),
            FOREIGN KEY(run_id) REFERENCES prediction_runs(id) ON DELETE CASCADE
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS model_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """,
    )
    for statement in statements:
        conn.execute(statement)


def _create_indexes(conn: sqlite3.Connection) -> None:
    statements = (
        "CREATE INDEX IF NOT EXISTS idx_draws_date_issue ON draws(draw_date DESC, issue_no DESC)",
        """
        CREATE INDEX IF NOT EXISTS idx_prediction_runs_issue_status
            ON prediction_runs(issue_no, status)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_prediction_runs_status_created
            ON prediction_runs(status, created_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_prediction_runs_strategy_status_issue
            ON prediction_runs(strategy, status, issue_no DESC)
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_prediction_picks_run_type_rank
            ON prediction_picks(run_id, pick_type, rank)
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_prediction_picks_one_special
            ON prediction_picks(run_id) WHERE pick_type = 'SPECIAL'
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_prediction_pools_size_run
            ON prediction_pools(pool_size, run_id)
        """,
    )
    for statement in statements:
        conn.execute(statement)


def _install_storage_constraints(conn: sqlite3.Connection) -> None:
    draw_invalid = """
        NEW.issue_no NOT GLOB '[0-9][0-9]/[0-9][0-9][0-9]'
        OR NEW.draw_date NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
        OR date(NEW.draw_date) IS NULL
        OR date(NEW.draw_date) <> NEW.draw_date
        OR json_valid(NEW.numbers_json) = 0
        OR CASE WHEN json_valid(NEW.numbers_json) = 0 THEN 0 ELSE
            json_type(NEW.numbers_json) <> 'array'
            OR json_array_length(NEW.numbers_json) <> 6
            OR EXISTS (
                SELECT 1 FROM json_each(NEW.numbers_json)
                WHERE type <> 'integer' OR value < 1 OR value > 49
            )
            OR (SELECT COUNT(DISTINCT value) FROM json_each(NEW.numbers_json)) <> 6
            OR EXISTS (
                SELECT 1 FROM json_each(NEW.numbers_json)
                WHERE value = NEW.special_number
            )
        END = 1
        OR typeof(NEW.special_number) <> 'integer'
        OR NEW.special_number < 1
        OR NEW.special_number > 49
    """
    run_invalid = """
        NEW.issue_no NOT GLOB '[0-9][0-9]/[0-9][0-9][0-9]'
        OR trim(NEW.strategy) = ''
        OR NEW.status NOT IN ('PENDING', 'REVIEWED')
        OR (NEW.status = 'PENDING' AND (
            NEW.hit_count IS NOT NULL OR NEW.hit_rate IS NOT NULL
            OR NEW.hit_count_10 IS NOT NULL OR NEW.hit_rate_10 IS NOT NULL
            OR NEW.hit_count_14 IS NOT NULL OR NEW.hit_rate_14 IS NOT NULL
            OR NEW.hit_count_20 IS NOT NULL OR NEW.hit_rate_20 IS NOT NULL
            OR NEW.special_hit IS NOT NULL OR NEW.reviewed_at IS NOT NULL
        ))
        OR (NEW.status = 'REVIEWED' AND (
            NEW.hit_count IS NULL OR NEW.hit_rate IS NULL
            OR NEW.hit_count_10 IS NULL OR NEW.hit_rate_10 IS NULL
            OR NEW.hit_count_14 IS NULL OR NEW.hit_rate_14 IS NULL
            OR NEW.hit_count_20 IS NULL OR NEW.hit_rate_20 IS NULL
            OR NEW.special_hit IS NULL OR NEW.reviewed_at IS NULL
            OR typeof(NEW.hit_count) <> 'integer'
            OR NEW.hit_count < 0 OR NEW.hit_count > 6
            OR typeof(NEW.hit_rate) NOT IN ('integer', 'real')
            OR NEW.hit_rate < 0 OR NEW.hit_rate > 1
            OR abs(NEW.hit_rate - NEW.hit_count / 6.0) > 0.00011
            OR typeof(NEW.hit_count_10) <> 'integer'
            OR NEW.hit_count_10 < 0 OR NEW.hit_count_10 > 6
            OR typeof(NEW.hit_rate_10) NOT IN ('integer', 'real')
            OR NEW.hit_rate_10 < 0 OR NEW.hit_rate_10 > 1
            OR abs(NEW.hit_rate_10 - NEW.hit_count_10 / 6.0) > 0.00011
            OR typeof(NEW.hit_count_14) <> 'integer'
            OR NEW.hit_count_14 < 0 OR NEW.hit_count_14 > 6
            OR typeof(NEW.hit_rate_14) NOT IN ('integer', 'real')
            OR NEW.hit_rate_14 < 0 OR NEW.hit_rate_14 > 1
            OR abs(NEW.hit_rate_14 - NEW.hit_count_14 / 6.0) > 0.00011
            OR typeof(NEW.hit_count_20) <> 'integer'
            OR NEW.hit_count_20 < 0 OR NEW.hit_count_20 > 6
            OR typeof(NEW.hit_rate_20) NOT IN ('integer', 'real')
            OR NEW.hit_rate_20 < 0 OR NEW.hit_rate_20 > 1
            OR abs(NEW.hit_rate_20 - NEW.hit_count_20 / 6.0) > 0.00011
            OR typeof(NEW.special_hit) <> 'integer'
            OR NEW.special_hit NOT IN (0, 1)
        ))
    """
    pick_invalid = """
        NEW.pick_type NOT IN ('MAIN', 'SPECIAL')
        OR typeof(NEW.number) <> 'integer'
        OR NEW.number < 1 OR NEW.number > 49
        OR typeof(NEW.rank) <> 'integer'
        OR NEW.rank < 1 OR NEW.rank > 49
        OR typeof(NEW.score) NOT IN ('integer', 'real')
        OR trim(NEW.reason) = ''
        OR (NEW.pick_type = 'MAIN' AND (
            SELECT COUNT(*) FROM prediction_picks
            WHERE run_id = NEW.run_id AND pick_type = 'MAIN' AND id <> NEW.id
        ) >= 6)
        OR (NEW.pick_type = 'SPECIAL' AND (
            SELECT COUNT(*) FROM prediction_picks
            WHERE run_id = NEW.run_id AND pick_type = 'SPECIAL' AND id <> NEW.id
        ) >= 1)
    """
    pool_invalid = """
        NEW.pool_size NOT IN (6, 10, 14, 20)
        OR json_valid(NEW.numbers_json) = 0
        OR CASE WHEN json_valid(NEW.numbers_json) = 0 THEN 0 ELSE
            json_type(NEW.numbers_json) <> 'array'
            OR json_array_length(NEW.numbers_json) <> NEW.pool_size
            OR EXISTS (
                SELECT 1 FROM json_each(NEW.numbers_json)
                WHERE type <> 'integer' OR value < 1 OR value > 49
            )
            OR (SELECT COUNT(DISTINCT value) FROM json_each(NEW.numbers_json)) <> NEW.pool_size
        END = 1
    """
    statements = [
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_draws_insert_validate
        BEFORE INSERT ON draws FOR EACH ROW
        WHEN {draw_invalid}
        BEGIN SELECT RAISE(ABORT, 'invalid draw record'); END
        """,
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_draws_update_validate
        BEFORE UPDATE ON draws FOR EACH ROW
        WHEN {draw_invalid}
        BEGIN SELECT RAISE(ABORT, 'invalid draw record'); END
        """,
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_prediction_runs_insert_validate
        BEFORE INSERT ON prediction_runs FOR EACH ROW
        WHEN {run_invalid}
        BEGIN SELECT RAISE(ABORT, 'invalid prediction run'); END
        """,
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_prediction_runs_update_validate
        BEFORE UPDATE ON prediction_runs FOR EACH ROW
        WHEN {run_invalid}
        BEGIN SELECT RAISE(ABORT, 'invalid prediction run'); END
        """,
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_prediction_picks_insert_validate
        BEFORE INSERT ON prediction_picks FOR EACH ROW
        WHEN {pick_invalid}
        BEGIN SELECT RAISE(ABORT, 'invalid prediction pick'); END
        """,
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_prediction_picks_update_validate
        BEFORE UPDATE ON prediction_picks FOR EACH ROW
        WHEN {pick_invalid}
        BEGIN SELECT RAISE(ABORT, 'invalid prediction pick'); END
        """,
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_prediction_pools_insert_validate
        BEFORE INSERT ON prediction_pools FOR EACH ROW
        WHEN {pool_invalid}
        BEGIN SELECT RAISE(ABORT, 'invalid prediction pool'); END
        """,
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_prediction_pools_update_validate
        BEFORE UPDATE ON prediction_pools FOR EACH ROW
        WHEN {pool_invalid}
        BEGIN SELECT RAISE(ABORT, 'invalid prediction pool'); END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS trg_model_state_insert_validate
        BEFORE INSERT ON model_state FOR EACH ROW
        WHEN trim(NEW.key) = '' OR trim(NEW.updated_at) = ''
        BEGIN SELECT RAISE(ABORT, 'invalid model state'); END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS trg_model_state_update_validate
        BEFORE UPDATE ON model_state FOR EACH ROW
        WHEN trim(NEW.key) = '' OR trim(NEW.updated_at) = ''
        BEGIN SELECT RAISE(ABORT, 'invalid model state'); END
        """,
    ]
    for statement in statements:
        conn.execute(statement)


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema version {version} is newer than supported version {SCHEMA_VERSION}."
            )
        _create_schema(conn)
        _ensure_migrations(conn)
        _create_indexes(conn)
        _install_storage_constraints(conn)
        if version < SCHEMA_VERSION:
            integrity = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()]
            if integrity != ["ok"]:
                raise RuntimeError(f"Database migration failed integrity check: {integrity}")
            foreign_keys = conn.execute("PRAGMA foreign_key_check").fetchall()
            if foreign_keys:
                raise RuntimeError(
                    f"Database migration failed foreign key check: {len(foreign_keys)} issue(s)"
                )
            issues = validate_database_records(conn, allow_incomplete_legacy=True)
            if issues:
                sample = "; ".join(issues[:5])
                raise RuntimeError(
                    f"Database migration to v{SCHEMA_VERSION} failed validation: {sample}"
                )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone() is not None


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r["name"] == column for r in rows)


def _ensure_migrations(conn: sqlite3.Connection) -> None:
    if not _column_exists(conn, "prediction_picks", "pick_type"):
        conn.execute("ALTER TABLE prediction_picks ADD COLUMN pick_type TEXT NOT NULL DEFAULT 'MAIN'")
    if not _column_exists(conn, "prediction_runs", "special_hit"):
        conn.execute("ALTER TABLE prediction_runs ADD COLUMN special_hit INTEGER")
    if not _column_exists(conn, "prediction_runs", "hit_count_10"):
        conn.execute("ALTER TABLE prediction_runs ADD COLUMN hit_count_10 INTEGER")
    if not _column_exists(conn, "prediction_runs", "hit_rate_10"):
        conn.execute("ALTER TABLE prediction_runs ADD COLUMN hit_rate_10 REAL")
    if not _column_exists(conn, "prediction_runs", "hit_count_14"):
        conn.execute("ALTER TABLE prediction_runs ADD COLUMN hit_count_14 INTEGER")
    if not _column_exists(conn, "prediction_runs", "hit_rate_14"):
        conn.execute("ALTER TABLE prediction_runs ADD COLUMN hit_rate_14 REAL")
    if not _column_exists(conn, "prediction_runs", "hit_count_20"):
        conn.execute("ALTER TABLE prediction_runs ADD COLUMN hit_count_20 INTEGER")
    if not _column_exists(conn, "prediction_runs", "hit_rate_20"):
        conn.execute("ALTER TABLE prediction_runs ADD COLUMN hit_rate_20 REAL")


def validate_database_records(
    conn: sqlite3.Connection, limit: int = 20, allow_incomplete_legacy: bool = False
) -> List[str]:
    required_columns = {
        "draws": ("issue_no", "draw_date", "numbers_json", "special_number"),
        "prediction_runs": (
            "id", "issue_no", "strategy", "status", "hit_count", "hit_rate",
            "hit_count_10", "hit_rate_10", "hit_count_14", "hit_rate_14",
            "hit_count_20", "hit_rate_20", "special_hit", "created_at", "reviewed_at",
        ),
        "prediction_picks": ("id", "run_id", "pick_type", "number", "rank", "score", "reason"),
        "prediction_pools": ("id", "run_id", "pool_size", "numbers_json", "created_at"),
        "model_state": ("key", "value", "updated_at"),
    }
    missing = [
        f"{table}.{column}"
        for table, columns in required_columns.items()
        for column in columns
        if not _column_exists(conn, table, column)
    ]
    if missing:
        return [f"schema: missing {', '.join(missing)}; run maintain to migrate"]

    legacy_run_query = """
        SELECT printf('run %s (%s): invalid issue/strategy/status', id, strategy)
        FROM prediction_runs
        WHERE issue_no NOT GLOB '[0-9][0-9]/[0-9][0-9][0-9]'
           OR trim(strategy) = ''
           OR status NOT IN ('PENDING', 'REVIEWED')
    """
    checks = (
        (
            "draw",
            """
            SELECT printf('draw %s: invalid issue/date/numbers', issue_no)
            FROM draws
            WHERE issue_no NOT GLOB '[0-9][0-9]/[0-9][0-9][0-9]'
               OR draw_date NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
               OR date(draw_date) IS NULL
               OR date(draw_date) <> draw_date
               OR json_valid(numbers_json) = 0
               OR CASE WHEN json_valid(numbers_json) = 0 THEN 0 ELSE
                    json_type(numbers_json) <> 'array'
                    OR json_array_length(numbers_json) <> 6
                    OR EXISTS (
                        SELECT 1 FROM json_each(numbers_json)
                        WHERE type <> 'integer' OR value < 1 OR value > 49
                    )
                    OR (SELECT COUNT(DISTINCT value) FROM json_each(numbers_json)) <> 6
                    OR EXISTS (
                        SELECT 1 FROM json_each(numbers_json)
                        WHERE value = special_number
                    )
                  END = 1
               OR typeof(special_number) <> 'integer'
               OR special_number < 1 OR special_number > 49
            """,
        ),
        (
            "run",
            legacy_run_query if allow_incomplete_legacy else """
            SELECT printf('run %s (%s): invalid status or metrics', id, strategy)
            FROM prediction_runs
            WHERE issue_no NOT GLOB '[0-9][0-9]/[0-9][0-9][0-9]'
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
                    OR typeof(hit_count) <> 'integer'
                    OR hit_count < 0 OR hit_count > 6
                    OR typeof(hit_rate) NOT IN ('integer', 'real')
                    OR hit_rate < 0 OR hit_rate > 1
                    OR abs(hit_rate - hit_count / 6.0) > 0.00011
                    OR typeof(hit_count_10) <> 'integer'
                    OR hit_count_10 < 0 OR hit_count_10 > 6
                    OR typeof(hit_rate_10) NOT IN ('integer', 'real')
                    OR hit_rate_10 < 0 OR hit_rate_10 > 1
                    OR abs(hit_rate_10 - hit_count_10 / 6.0) > 0.00011
                    OR typeof(hit_count_14) <> 'integer'
                    OR hit_count_14 < 0 OR hit_count_14 > 6
                    OR typeof(hit_rate_14) NOT IN ('integer', 'real')
                    OR hit_rate_14 < 0 OR hit_rate_14 > 1
                    OR abs(hit_rate_14 - hit_count_14 / 6.0) > 0.00011
                    OR typeof(hit_count_20) <> 'integer'
                    OR hit_count_20 < 0 OR hit_count_20 > 6
                    OR typeof(hit_rate_20) NOT IN ('integer', 'real')
                    OR hit_rate_20 < 0 OR hit_rate_20 > 1
                    OR abs(hit_rate_20 - hit_count_20 / 6.0) > 0.00011
                    OR typeof(special_hit) <> 'integer'
                    OR special_hit NOT IN (0, 1)
               ))
               OR (status = 'REVIEWED' AND NOT EXISTS (
                    SELECT 1 FROM draws d WHERE d.issue_no = prediction_runs.issue_no
               ))
            """,
        ),
        (
            "pick",
            """
            SELECT printf('pick %s: invalid type/number/rank/score/reason', id)
            FROM prediction_picks
            WHERE pick_type NOT IN ('MAIN', 'SPECIAL')
               OR typeof(number) <> 'integer'
               OR number < 1 OR number > 49
               OR typeof(rank) <> 'integer'
               OR rank < 1 OR rank > 49
               OR typeof(score) NOT IN ('integer', 'real')
               OR trim(reason) = ''
            """,
        ),
        (
            "run_picks",
            """
            SELECT printf(
                'run %s (%s): expected 6 MAIN and 1 SPECIAL, got %d and %d',
                r.id, r.strategy,
                SUM(CASE WHEN p.pick_type = 'MAIN' THEN 1 ELSE 0 END),
                SUM(CASE WHEN p.pick_type = 'SPECIAL' THEN 1 ELSE 0 END)
            )
            FROM prediction_runs r
            LEFT JOIN prediction_picks p ON p.run_id = r.id
            GROUP BY r.id
            HAVING SUM(CASE WHEN p.pick_type = 'MAIN' THEN 1 ELSE 0 END) <> 6
                OR SUM(CASE WHEN p.pick_type = 'SPECIAL' THEN 1 ELSE 0 END) <> 1
            """,
        ),
        (
            "pool",
            """
            SELECT printf('pool %s: invalid size/numbers', id)
            FROM prediction_pools
            WHERE pool_size NOT IN (6, 10, 14, 20)
               OR json_valid(numbers_json) = 0
               OR CASE WHEN json_valid(numbers_json) = 0 THEN 0 ELSE
                    json_type(numbers_json) <> 'array'
                    OR json_array_length(numbers_json) <> pool_size
                    OR EXISTS (
                        SELECT 1 FROM json_each(numbers_json)
                        WHERE type <> 'integer' OR value < 1 OR value > 49
                    )
                    OR (SELECT COUNT(DISTINCT value) FROM json_each(numbers_json)) <> pool_size
                  END = 1
            """,
        ),
        (
            "run_pools",
            """
            SELECT printf('run %s: expected candidate pools 6/10/14/20', r.id)
            FROM prediction_runs r
            WHERE (
                SELECT COUNT(*) FROM prediction_pools p
                WHERE p.run_id = r.id AND p.pool_size IN (6, 10, 14, 20)
            ) <> 4
            """,
        ),
        (
            "pool6_mismatch",
            """
            SELECT printf('pool %s: 6-number pool does not match MAIN picks', p.id)
            FROM prediction_pools p
            WHERE p.pool_size = 6
              AND CASE WHEN json_valid(p.numbers_json) THEN (
                  SELECT COUNT(*)
                  FROM json_each(p.numbers_json) j
                  JOIN prediction_picks pk
                    ON pk.run_id = p.run_id
                   AND pk.pick_type = 'MAIN'
                   AND pk.number = j.value
              ) <> 6 ELSE 0 END
            """,
        ),
    )
    issues: List[str] = []
    for label, query in checks:
        if allow_incomplete_legacy and label in {"run_picks", "run_pools", "pool6_mismatch"}:
            continue
        rows = conn.execute(query + " LIMIT ?", (limit,)).fetchall()
        issues.extend(str(row[0]) for row in rows)
        if len(issues) >= limit:
            return issues[:limit]
    return issues


def validate_schema_objects(conn: sqlite3.Connection) -> List[str]:
    required = {
        "index": (
            "idx_draws_date_issue",
            "idx_prediction_runs_issue_status",
            "idx_prediction_runs_status_created",
            "idx_prediction_runs_strategy_status_issue",
            "idx_prediction_picks_run_type_rank",
            "idx_prediction_picks_one_special",
            "idx_prediction_pools_size_run",
        ),
        "trigger": (
            "trg_draws_insert_validate",
            "trg_draws_update_validate",
            "trg_prediction_runs_insert_validate",
            "trg_prediction_runs_update_validate",
            "trg_prediction_picks_insert_validate",
            "trg_prediction_picks_update_validate",
            "trg_prediction_pools_insert_validate",
            "trg_prediction_pools_update_validate",
            "trg_model_state_insert_validate",
            "trg_model_state_update_validate",
        ),
    }
    issues: List[str] = []
    for object_type, names in required.items():
        for name in names:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = ? AND name = ?",
                (object_type, name),
            ).fetchone()
            if not exists:
                issues.append(f"schema object missing: {object_type} {name}")
    return issues


def get_database_status(conn: sqlite3.Connection) -> Dict[str, object]:
    tables = ("draws", "prediction_runs", "prediction_picks", "prediction_pools", "model_state")
    counts = {
        table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        if _table_exists(conn, table)
        else 0
        for table in tables
    }
    integrity = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()]
    foreign_keys = [dict(row) for row in conn.execute("PRAGMA foreign_key_check").fetchall()]
    return {
        "schema_version": int(conn.execute("PRAGMA user_version").fetchone()[0]),
        "counts": counts,
        "integrity_check": integrity,
        "foreign_key_check": foreign_keys,
        "schema_object_issues": validate_schema_objects(conn),
        "record_issues": validate_database_records(conn),
        "page_count": int(conn.execute("PRAGMA page_count").fetchone()[0]),
        "freelist_count": int(conn.execute("PRAGMA freelist_count").fetchone()[0]),
        "journal_mode": str(conn.execute("PRAGMA journal_mode").fetchone()[0]),
    }


def get_model_state(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM model_state WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else None


def set_model_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO model_state(key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, value, now),
    )


def record_sync_state(
    conn: sqlite3.Connection,
    source: str,
    source_url: str,
    latest_issue: str,
    checked_only: bool = False,
) -> None:
    prefix = "last_check" if checked_only else "last_sync"
    set_model_state(conn, f"{prefix}_at", utc_now())
    set_model_state(conn, f"{prefix}_source", source)
    set_model_state(conn, f"{prefix}_url", source_url)
    set_model_state(conn, f"{prefix}_issue", latest_issue)
    conn.commit()


def get_sync_state(conn: sqlite3.Connection) -> Dict[str, str]:
    keys = [
        "last_sync_at",
        "last_sync_source",
        "last_sync_url",
        "last_sync_issue",
        "last_check_at",
        "last_check_source",
        "last_check_url",
        "last_check_issue",
    ] + list(ROLLBACK_STATE_KEYS)
    return {key: value for key in keys if (value := get_model_state(conn, key)) is not None}



def _parse_state_time(value: object) -> Optional[datetime]:
    """Parse an ISO-8601 state timestamp into an aware UTC datetime."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def assess_freshness(
    conn: sqlite3.Connection,
    *,
    now: Optional[datetime] = None,
    max_draw_age_days: float = FRESHNESS_MAX_DRAW_AGE_DAYS,
    max_check_age_seconds: float = FRESHNESS_MAX_CHECK_AGE_SECONDS,
) -> Dict[str, object]:
    """Evaluate whether local draws and the sync loop are still fresh.

    Pure read: never mutates the database, so every page render and monitor
    tick sees the real current state. Two independent signals are checked:
      * newest draw older than ``max_draw_age_days`` -> data is behind;
      * last sync/check older than ``max_check_age_seconds`` -> the automatic
        freshness loop is no longer running.
    """
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    reference = reference.astimezone(timezone.utc)
    state = get_sync_state(conn)
    latest = get_latest_draw(conn)
    reasons: List[str] = []
    status = "fresh"

    latest_issue = str(latest["issue_no"]) if latest else ""
    latest_draw_date = str(latest["draw_date"]) if latest else ""
    draw_dt: Optional[datetime] = None
    draw_age_days: Optional[float] = None
    if latest_draw_date:
        normalized = _parse_date(latest_draw_date)
        if normalized:
            draw_dt = datetime.strptime(normalized, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    if latest is None:
        status = "unknown"
        reasons.append("no_draws")
    elif draw_dt is None:
        status = "unknown"
        reasons.append("invalid_draw_date")
    else:
        draw_age_days = max(0.0, (reference - draw_dt).total_seconds() / 86400.0)
        if draw_age_days > max_draw_age_days:
            status = "stale"
            reasons.append("draw_overdue")

    checked_at = ""
    check_age_seconds: Optional[float] = None
    candidates = [state.get(k) for k in ("last_sync_at", "last_check_at")]
    usable = [
        (str(text), dt)
        for text in candidates
        if str(text or "").strip()
        if (dt := _parse_state_time(text)) is not None
    ]
    if usable:
        checked_at, checked_dt = max(usable, key=lambda item: item[1])
        check_age_seconds = max(0.0, (reference - checked_dt).total_seconds())
        if check_age_seconds > max_check_age_seconds:
            status = "stale"
            reasons.append("check_overdue")
    else:
        if status != "unknown":
            status = "stale"
        reasons.append("no_check_signal")

    return {
        "status": status,
        "reasons": reasons,
        "latest_issue": latest_issue,
        "latest_draw_date": latest_draw_date,
        "draw_age_days": draw_age_days,
        "checked_at": checked_at,
        "check_age_seconds": check_age_seconds,
        "sync_at": str(state.get("last_sync_at") or ""),
        "rollback_at": str(state.get("last_rollback_at") or ""),
        "next_issue": next_issue(latest_issue, latest_draw_date) if latest_issue else "",
        "max_draw_age_days": max_draw_age_days,
        "max_check_age_seconds": max_check_age_seconds,
    }


def record_freshness_state(conn: sqlite3.Connection, report: Dict[str, object]) -> None:
    """Persist the latest freshness verdict for external monitors and logs."""
    reasons = report.get("reasons") or []
    values = (
        str(report.get("status") or "unknown"),
        utc_now(),
        ",".join(str(r) for r in reasons),
        str(report.get("latest_issue") or ""),
    )
    for key, value in zip(FRESHNESS_STATE_KEYS, values):
        set_model_state(conn, key, value)
    conn.commit()


def get_freshness_state(conn: sqlite3.Connection) -> Dict[str, str]:
    return {
        key: value
        for key in FRESHNESS_STATE_KEYS
        if (value := get_model_state(conn, key)) is not None
    }


def cmd_freshness(args: argparse.Namespace) -> None:
    if not Path(args.db).exists():
        raise FileNotFoundError(f"Database not found: {args.db}")
    conn = connect_db(args.db)
    try:
        report = assess_freshness(conn)
        if not args.no_record:
            record_freshness_state(conn, report)
    finally:
        conn.close()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.strict and report["status"] != "fresh":
        detail = ",".join(str(r) for r in report["reasons"])
        raise RuntimeError(f"Data freshness check failed: {report['status']} ({detail})")


def _pick(row: Dict[str, str], keys: Sequence[str]) -> str:
    for k in keys:
        if k in row and str(row[k]).strip():
            return str(row[k]).strip()
    return ""


def _parse_date(date_text: str) -> Optional[str]:
    text = date_text.strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(text).strftime("%Y-%m-%d")
    except ValueError:
        return None


def _parse_numbers(value: str) -> List[int]:
    out: List[int] = []
    for token in value.replace("，", ",").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            n = int(token)
        except ValueError:
            continue
        if 1 <= n <= 49:
            out.append(n)
    return out


def parse_draw_csv(csv_path: str) -> List[DrawRecord]:
    path = Path(csv_path)
    if not path.exists():
        raise FileNotFoundError(f"CSV not found: {csv_path}")

    records: List[DrawRecord] = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for raw in reader:
            row = {k.strip(): (v or "").strip() for k, v in raw.items() if k}
            issue_no = _pick(row, ["期号", "期數", "issueNo", "issue_no"])
            draw_date = _parse_date(_pick(row, ["日期", "date", "drawDate", "draw_date"]))
            special = _pick(row, ["特别号码", "特別號碼", "special", "specialNumber", "no7", "n7"])

            numbers = _parse_numbers(_pick(row, ["中奖号码", "中獎號碼", "numbers", "result"]))
            if len(numbers) != 6:
                split_keys = [
                    ["中奖号码 1", "中獎號碼 1", "1"],
                    ["中奖号码 2", "中獎號碼 2", "2"],
                    ["中奖号码 3", "中獎號碼 3", "3"],
                    ["中奖号码 4", "中獎號碼 4", "4"],
                    ["中奖号码 5", "中獎號碼 5", "5"],
                    ["中奖号码 6", "中獎號碼 6", "6"],
                ]
                split_nums: List[int] = []
                ok = True
                for key_group in split_keys:
                    value = _pick(row, list(key_group))
                    if not value:
                        ok = False
                        break
                    try:
                        n = int(value)
                    except ValueError:
                        ok = False
                        break
                    if not (1 <= n <= 49):
                        ok = False
                        break
                    split_nums.append(n)
                if ok:
                    numbers = split_nums

            try:
                special_n = int(special)
            except ValueError:
                continue

            if not issue_no or not draw_date:
                continue
            if (
                len(numbers) != 6
                or len(set(numbers)) != 6
                or not (1 <= special_n <= 49)
                or special_n in numbers
                or parse_issue(issue_no) is None
            ):
                continue

            records.append(
                DrawRecord(
                    issue_no=issue_no,
                    draw_date=draw_date,
                    numbers=numbers,
                    special_number=special_n,
                )
            )

    records.sort(key=lambda r: (r.draw_date, r.issue_no))
    dedup: Dict[str, DrawRecord] = {}
    for r in records:
        dedup[r.issue_no] = r
    return sorted(dedup.values(), key=lambda r: (r.draw_date, r.issue_no))


def parse_draw_csv_text(csv_text: str) -> List[DrawRecord]:
    records: List[DrawRecord] = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for raw in reader:
        row = {k.strip(): (v or "").strip() for k, v in raw.items() if k}
        issue_no = _pick(row, ["期号", "期數", "issueNo", "issue_no"])
        draw_date = _parse_date(_pick(row, ["日期", "date", "drawDate", "draw_date"]))
        special = _pick(row, ["特别号码", "特別號碼", "special", "specialNumber", "no7", "n7"])

        numbers = _parse_numbers(_pick(row, ["中奖号码", "中獎號碼", "numbers", "result"]))
        if len(numbers) != 6:
            split_keys = [
                ["中奖号码 1", "中獎號碼 1", "1"],
                ["中奖号码 2", "中獎號碼 2", "2"],
                ["中奖号码 3", "中獎號碼 3", "3"],
                ["中奖号码 4", "中獎號碼 4", "4"],
                ["中奖号码 5", "中獎號碼 5", "5"],
                ["中奖号码 6", "中獎號碼 6", "6"],
            ]
            split_nums: List[int] = []
            ok = True
            for key_group in split_keys:
                value = _pick(row, list(key_group))
                if not value:
                    ok = False
                    break
                try:
                    n = int(value)
                except ValueError:
                    ok = False
                    break
                if not (1 <= n <= 49):
                    ok = False
                    break
                split_nums.append(n)
            if ok:
                numbers = split_nums

        try:
            special_n = int(special)
        except ValueError:
            continue

        if not issue_no or not draw_date:
            continue
        if (
            len(numbers) != 6
            or len(set(numbers)) != 6
            or not (1 <= special_n <= 49)
            or special_n in numbers
            or parse_issue(issue_no) is None
        ):
            continue

        records.append(
            DrawRecord(
                issue_no=issue_no,
                draw_date=draw_date,
                numbers=numbers,
                special_number=special_n,
            )
        )

    records.sort(key=lambda r: (r.draw_date, r.issue_no))
    dedup: Dict[str, DrawRecord] = {}
    for r in records:
        dedup[r.issue_no] = r
    return sorted(dedup.values(), key=lambda r: (r.draw_date, r.issue_no))


def _to_int(value: object) -> Optional[int]:
    try:
        n = int(str(value).strip())
    except (ValueError, TypeError):
        return None
    return n if 1 <= n <= 49 else None


def _extract_issue_no(row: Dict[str, object]) -> str:
    for key in ("issueNo", "drawNo", "draw", "issue", "period", "id"):
        text = str(row.get(key, "")).strip()
        if text and "/" in text:
            return text
    return ""


def _extract_draw_date(row: Dict[str, object]) -> Optional[str]:
    for key in ("date", "drawDate", "draw_date", "drawdate", "dt"):
        value = row.get(key)
        if value is None:
            continue
        d = _parse_date(str(value))
        if d:
            return d
    return None


def _extract_main_numbers(row: Dict[str, object]) -> List[int]:
    split = []
    for key in ("n1", "n2", "n3", "n4", "n5", "n6", "no1", "no2", "no3", "no4", "no5", "no6"):
        if key in row:
            n = _to_int(row.get(key))
            if n is not None:
                split.append(n)
    if len(split) >= 6:
        return split[:6]

    for key in ("numbers", "nos", "no", "result", "main"):
        nums = _parse_numbers(str(row.get(key, "")))
        if len(nums) >= 6:
            return nums[:6]
    return []


def _extract_special_number(row: Dict[str, object]) -> Optional[int]:
    for key in ("specialNumber", "special", "sno", "sn", "bonus", "extra", "n7", "no7"):
        n = _to_int(row.get(key))
        if n is not None:
            return n
    for key in ("result", "no", "numbers"):
        nums = _parse_numbers(str(row.get(key, "")))
        if len(nums) >= 7:
            n = nums[6]
            return n if 1 <= n <= 49 else None
    return None


def parse_official_json(payload: object) -> List[DrawRecord]:
    rows: List[Dict[str, object]] = []
    if isinstance(payload, list):
        rows = [r for r in payload if isinstance(r, dict)]
    elif isinstance(payload, dict):
        for key in ("data", "results", "rows", "items", "draws", "list"):
            item = payload.get(key)
            if isinstance(item, list):
                rows = [r for r in item if isinstance(r, dict)]
                break

    out: List[DrawRecord] = []
    for row in rows:
        issue_no = _extract_issue_no(row)
        draw_date = _extract_draw_date(row)
        numbers = _extract_main_numbers(row)
        special = _extract_special_number(row)
        if not issue_no or not draw_date or len(numbers) != 6 or special is None:
            continue
        out.append(DrawRecord(issue_no=issue_no, draw_date=draw_date, numbers=numbers, special_number=special))

    dedup: Dict[str, DrawRecord] = {}
    for r in out:
        dedup[r.issue_no] = r
    return sorted(dedup.values(), key=lambda r: (r.draw_date, r.issue_no))


def fetch_official_records(official_url: str) -> List[DrawRecord]:
    req = Request(
        official_url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; marksix-local/1.0)",
            "Accept": "application/json,text/plain,*/*",
        },
    )
    with urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8-sig")
    payload = json.loads(raw)
    records = parse_official_json(payload)
    if not records:
        raise RuntimeError("Official source parsed 0 records. Please check official URL format.")
    return records


def parse_marksix6_json(payload: object) -> List[DrawRecord]:
    if not isinstance(payload, dict):
        raise RuntimeError("Marksix6 source must return a JSON object.")
    raw_issue = payload.get("expect") or payload.get("issueNo") or payload.get("issue") or payload.get("drawNo")
    issue_no = str(raw_issue or "").strip()
    if re.fullmatch(r"\d{7}", issue_no):
        issue_no = f"{issue_no[2:4]}/{issue_no[4:]}"
    draw_date = _parse_date(
        str(payload.get("openTime") or payload.get("drawDate") or payload.get("date") or "")
    )

    raw_numbers = payload.get("numbers")
    if isinstance(raw_numbers, list):
        values = [n for n in (_to_int(value) for value in raw_numbers) if n is not None]
    else:
        values = _parse_numbers(str(payload.get("openCode") or ""))
    if not issue_no or not draw_date or len(values) < 7:
        raise RuntimeError("Marksix6 source parsed incomplete record.")

    record = DrawRecord(
        issue_no=issue_no,
        draw_date=draw_date,
        numbers=values[:6],
        special_number=values[6],
    )
    validate_draw_record(record)
    return [record]


def fetch_marksix6_records(marksix6_url: str) -> List[DrawRecord]:
    req = Request(
        marksix6_url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; marksix-local/1.0)",
            "Accept": "application/json,text/plain,*/*",
        },
    )
    with urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8-sig")
    records = parse_marksix6_json(json.loads(raw))
    if not records:
        raise RuntimeError("Marksix6 source parsed 0 records.")
    return records


def parse_github_dataset_csv(csv_text: str) -> List[DrawRecord]:
    """Parse the marksixdata hkjc.csv dataset (issue,date,n1..n6,special,...).

    The dataset uses a 7-digit issue number (e.g. 2026133). Convert it to the
    project's ``YY/NNN`` form so it shares parse_issue/issue_sort_key semantics.
    """
    records: List[DrawRecord] = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for raw in reader:
        row = {k.strip(): (v or "").strip() for k, v in raw.items() if k}
        raw_issue = _pick(row, ["issue", "issue_no", "issueNo", "期号", "期數"])
        draw_date = _parse_date(_pick(row, ["date", "draw_date", "drawDate", "日期"]))

        nums: List[int] = []
        for key in ("n1", "n2", "n3", "n4", "n5", "n6"):
            n = _to_int(row.get(key))
            if n is None:
                nums = []
                break
            nums.append(n)
        special_n = _to_int(_pick(row, ["special", "special_number", "特别号码", "特別號碼"]))

        issue_no = raw_issue
        if re.fullmatch(r"\d{7}", issue_no):
            issue_no = f"{issue_no[2:4]}/{issue_no[4:]}"

        if not issue_no or not draw_date or special_n is None:
            continue
        if len(nums) != 6 or len(set(nums)) != 6 or special_n in nums:
            continue
        record = DrawRecord(
            issue_no=issue_no,
            draw_date=draw_date,
            numbers=nums,
            special_number=special_n,
        )
        try:
            validate_draw_record(record)
        except ValueError:
            continue
        records.append(record)

    dedup: Dict[str, DrawRecord] = {}
    for record in records:
        dedup[record.issue_no] = record
    return sorted(dedup.values(), key=lambda r: (r.draw_date, r.issue_no))


def fetch_github_dataset_records(api_url: str) -> List[DrawRecord]:
    """Fetch a public draw dataset through the GitHub Contents API.

    ``api.github.com`` stays reachable from mainland China when the live result
    sites are TLS-blocked. The API returns file content as base64.
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; marksix-local/1.0)",
        "Accept": "application/vnd.github+json,application/json",
    }
    # Anonymous api.github.com requests are limited to 60/hour per IP, and CI
    # runners share addresses, so the fallback used to fail with HTTP 403.
    # GITHUB_TOKEN (provided by Actions) raises that ceiling to 5000/hour.
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if token:
        headers["Authorization"] = "Bearer " + token
    req = Request(api_url, headers=headers)
    with urlopen(req, timeout=25) as resp:
        payload = json.loads(resp.read().decode("utf-8-sig"))
    if not isinstance(payload, dict) or "content" not in payload:
        raise RuntimeError("GitHub dataset response has no content field.")
    encoding = str(payload.get("encoding") or "base64").lower()
    if encoding != "base64":
        raise RuntimeError(f"Unsupported GitHub dataset encoding: {encoding}")
    content = "".join(str(payload["content"]).split())
    try:
        csv_text = base64.b64decode(content).decode("utf-8-sig")
    except Exception as exc:
        raise RuntimeError(f"Failed to decode GitHub dataset content: {exc}") from exc
    records = parse_github_dataset_csv(csv_text)
    if not records:
        raise RuntimeError("GitHub dataset parsed 0 records.")
    return records


def fetch_records_from_url(url: str, source_label: str, third_party_max_pages: int = THIRD_PARTY_MAX_PAGES_DEFAULT) -> List[DrawRecord]:
    if "lottolyzer.com/history/hong-kong/mark-six" in url:
        records = fetch_lottolyzer_records(url, max_pages=third_party_max_pages)
        if records:
            return records

    req = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; marksix-local/1.0)",
            "Accept": "application/json,text/plain,text/csv,*/*",
        },
    )
    with urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8-sig")

    stripped = raw.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        payload = json.loads(raw)
        records = parse_official_json(payload)
        if records:
            return records

    records = parse_draw_csv_text(raw)
    if records:
        return records

    raise RuntimeError(f"{source_label} parsed 0 records.")


def parse_lottolyzer_html(raw_html: str) -> List[DrawRecord]:
    text = re.sub(r"<[^>]+>", " ", raw_html)
    text = text.replace("&nbsp;", " ")
    text = re.sub(r"\s+", " ", text)

    pattern = re.compile(
        r"(?P<issue>\d{2}/\d{3})\s+"
        r"(?P<date>\d{4}-\d{2}-\d{2})\s+"
        r"(?P<numbers>\d{1,2}(?:,\d{1,2}){5})\s+"
        r"(?P<extra>\d{1,2})\b"
    )

    out: List[DrawRecord] = []
    for m in pattern.finditer(text):
        issue_no = m.group("issue").strip()
        draw_date = _parse_date(m.group("date").strip())
        numbers = _parse_numbers(m.group("numbers").strip())
        extra = _to_int(m.group("extra").strip())
        if not draw_date or len(numbers) != 6 or extra is None:
            continue
        out.append(DrawRecord(issue_no=issue_no, draw_date=draw_date, numbers=numbers, special_number=extra))

    dedup: Dict[str, DrawRecord] = {}
    for r in out:
        dedup[r.issue_no] = r
    return sorted(dedup.values(), key=lambda r: (r.draw_date, r.issue_no))


def parse_lottery_hk_html(raw_html: str) -> List[DrawRecord]:
    pattern = re.compile(
        r"<td>\s*(?P<issue>\d{2}/\d{3})\s*</td>\s*"
        r"<td>\s*<span class=[\"']date[\"']>(?P<date>\d{2}/\d{2}/\d{4})</span>\s*</td>\s*"
        r"<td>\s*<ul class=[\"']balls[\"']>(?P<balls>.*?)</ul>\s*</td>",
        re.IGNORECASE | re.DOTALL,
    )
    records: List[DrawRecord] = []
    for match in pattern.finditer(raw_html):
        values = [int(value) for value in re.findall(r"<li[^>]*>\s*(\d{1,2})\s*</li>", match.group("balls"))]
        if len(values) != 7:
            continue
        record = DrawRecord(
            issue_no=match.group("issue"),
            draw_date=_parse_date(match.group("date")) or "",
            numbers=values[:6],
            special_number=values[6],
        )
        try:
            validate_draw_record(record)
        except ValueError:
            continue
        records.append(record)

    dedup: Dict[str, DrawRecord] = {}
    for record in records:
        dedup[record.issue_no] = record
    return sorted(dedup.values(), key=lambda record: (record.draw_date, record.issue_no))


def fetch_lottery_hk_records(lottery_hk_url: str) -> List[DrawRecord]:
    req = Request(
        lottery_hk_url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; marksix-local/1.0)",
            "Accept": "text/html,*/*",
        },
    )
    with urlopen(req, timeout=20) as resp:
        raw_html = resp.read().decode("utf-8-sig")
    records = parse_lottery_hk_html(raw_html)
    if not records:
        raise RuntimeError("Lottery.hk source parsed 0 records.")
    return records


def _lottolyzer_total_pages(raw_html: str) -> int:
    text = re.sub(r"<[^>]+>", " ", raw_html)
    text = re.sub(r"\s+", " ", text)
    candidates = re.findall(r"\b\d+\s*/\s*(\d+)\b", text)
    if not candidates:
        return 1
    nums = [int(x) for x in candidates if x.isdigit()]
    nums = [n for n in nums if 1 <= n <= 300]
    return max(nums) if nums else 1


def _lottolyzer_page_url(base_url: str, page_no: int) -> str:
    if re.search(r"/page/\d+/", base_url):
        return re.sub(r"/page/\d+/", f"/page/{page_no}/", base_url)
    if base_url.endswith("/"):
        return f"{base_url}page/{page_no}/"
    return f"{base_url}/page/{page_no}/"


def fetch_lottolyzer_records(base_url: str, max_pages: int = 20) -> List[DrawRecord]:
    req = Request(
        base_url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; marksix-local/1.0)",
            "Accept": "text/html,*/*",
        },
    )
    with urlopen(req, timeout=20) as resp:
        first_html = resp.read().decode("utf-8-sig")

    total_pages = _lottolyzer_total_pages(first_html)
    pages_to_fetch = max(1, min(total_pages, max_pages))
    all_records = parse_lottolyzer_html(first_html)

    for page_no in range(2, pages_to_fetch + 1):
        page_url = _lottolyzer_page_url(base_url, page_no)
        try:
            req2 = Request(
                page_url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; marksix-local/1.0)",
                    "Accept": "text/html,*/*",
                },
            )
            with urlopen(req2, timeout=20) as resp2:
                html = resp2.read().decode("utf-8-sig")
            all_records.extend(parse_lottolyzer_html(html))
        except Exception:
            break

    dedup: Dict[str, DrawRecord] = {}
    for r in all_records:
        dedup[r.issue_no] = r
    return sorted(dedup.values(), key=lambda r: (r.draw_date, r.issue_no))


def fetch_online_records_with_fallback(official_url: str, third_party_url: str) -> Tuple[List[DrawRecord], str]:
    errors: List[str] = []
    if official_url.strip():
        try:
            return fetch_records_from_url(official_url, "official source"), "official_api"
        except Exception as exc:
            errors.append(f"official failed: {exc}")

    if third_party_url.strip():
        try:
            return fetch_records_from_url(third_party_url, "third-party source"), "third_party_api"
        except Exception as exc:
            errors.append(f"third-party failed: {exc}")

    raise RuntimeError(" | ".join(errors) if errors else "No online source configured.")


def parse_url_list(values: Sequence[str]) -> List[str]:
    out: List[str] = []
    for value in values:
        for part in value.split(","):
            url = part.strip()
            if url:
                out.append(url)
    dedup: List[str] = []
    seen = set()
    for u in out:
        if u not in seen:
            dedup.append(u)
            seen.add(u)
    return dedup


def fetch_online_records_with_multi_fallback(
    official_url: str,
    third_party_urls: Sequence[str],
    third_party_max_pages: int = THIRD_PARTY_MAX_PAGES_DEFAULT,
    marksix6_url: str = MARKSIX6_URL_DEFAULT,
    lottery_hk_url: str = LOTTERY_HK_URL_DEFAULT,
) -> Tuple[List[DrawRecord], str, str]:
    errors: List[str] = []
    if official_url.strip():
        try:
            records = fetch_records_from_url(official_url, "official source", third_party_max_pages=third_party_max_pages)
            return records, "official_api", official_url
        except Exception as exc:
            errors.append(f"official failed: {exc}")

    if lottery_hk_url.strip():
        try:
            return fetch_lottery_hk_records(lottery_hk_url), "lottery_hk_api", lottery_hk_url
        except Exception as exc:
            errors.append(f"lottery.hk failed: {exc}")

    for idx, url in enumerate(third_party_urls):
        try:
            records = fetch_records_from_url(
                url,
                f"third-party source #{idx + 1}",
                third_party_max_pages=third_party_max_pages,
            )
            return records, f"third_party_api_{idx + 1}", url
        except Exception as exc:
            errors.append(f"third_party[{idx + 1}] failed: {exc}")

    if marksix6_url.strip():
        try:
            records = fetch_marksix6_records(marksix6_url)
            return records, "marksix6_api", marksix6_url
        except Exception as exc:
            errors.append(f"marksix6 failed: {exc}")

    raise RuntimeError(" | ".join(errors) if errors else "No online source configured.")


def _max_issue_key(records: List[DrawRecord]) -> int:
    return max((issue_sort_key(record.issue_no) or -1) for record in records)


def fetch_latest_records_with_fallback(
    conn: sqlite3.Connection,
    official_url: str,
    third_party_urls: Sequence[str],
    third_party_max_pages: int = THIRD_PARTY_MAX_PAGES_DEFAULT,
    marksix6_url: str = MARKSIX6_URL_DEFAULT,
    require_continuity: bool = True,
    lottery_hk_url: str = LOTTERY_HK_URL_DEFAULT,
    github_dataset_url: str = GITHUB_DATASET_API_DEFAULT,
) -> Tuple[List[DrawRecord], str, str]:
    errors: List[str] = []
    recent_sources: List[Tuple[List[DrawRecord], str, str]] = []
    if marksix6_url.strip():
        try:
            records = fetch_marksix6_records(marksix6_url)
            if records:
                recent_sources.append((records, "marksix6_api", marksix6_url))
        except Exception as exc:
            errors.append(f"marksix6 failed: {exc}")
    if official_url.strip():
        try:
            records = fetch_records_from_url(
                official_url,
                "official source",
                third_party_max_pages=third_party_max_pages,
            )
            if records:
                recent_sources.append((records, "official_api", official_url))
        except Exception as exc:
            errors.append(f"official failed: {exc}")

    target_key = max((_max_issue_key(records) for records, _, _ in recent_sources), default=None)

    def acceptable(records: List[DrawRecord]) -> bool:
        if target_key is not None and _max_issue_key(records) < target_key:
            return False
        return not require_continuity or not missing_issues_since_latest(conn, records)

    for records, source_label, source_url in recent_sources:
        if acceptable(records):
            return records, source_label, source_url

    if not require_continuity and recent_sources:
        return max(recent_sources, key=lambda item: _max_issue_key(item[0]))

    if lottery_hk_url.strip():
        try:
            records = fetch_lottery_hk_records(lottery_hk_url)
            if acceptable(records):
                return records, "lottery_hk_api", lottery_hk_url
            errors.append("lottery.hk is older or has continuity gaps")
        except Exception as exc:
            errors.append(f"lottery.hk failed: {exc}")

    for idx, url in enumerate(third_party_urls):
        try:
            records = fetch_records_from_url(
                url,
                f"third-party source #{idx + 1}",
                third_party_max_pages=third_party_max_pages,
            )
            if acceptable(records):
                return records, f"third_party_api_{idx + 1}", url
            errors.append(f"third_party[{idx + 1}] is older or has continuity gaps")
        except Exception as exc:
            errors.append(f"third_party[{idx + 1}] failed: {exc}")

    if github_dataset_url.strip():
        try:
            records = fetch_github_dataset_records(github_dataset_url)
            if acceptable(records):
                return records, "github_dataset_api", github_dataset_url
            errors.append("github dataset is older or has continuity gaps")
        except Exception as exc:
            errors.append(f"github dataset failed: {exc}")

    for records, source_label, _ in recent_sources:
        missing = missing_issues_since_latest(conn, records)
        if missing:
            errors.append(f"{source_label} missing sample={','.join(missing[:10])}")
    raise RuntimeError(" | ".join(errors) if errors else "No online source configured.")



def upsert_draw(conn: sqlite3.Connection, record: DrawRecord, source: str) -> str:
    validate_draw_record(record)
    now = utc_now()
    existing = conn.execute("SELECT issue_no FROM draws WHERE issue_no = ?", (record.issue_no,)).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE draws
            SET draw_date = ?, numbers_json = ?, special_number = ?, source = ?, updated_at = ?
            WHERE issue_no = ?
            """,
            (record.draw_date, json.dumps(record.numbers), record.special_number, source, now, record.issue_no),
        )
        return "updated"
    conn.execute(
        """
        INSERT INTO draws(issue_no, draw_date, numbers_json, special_number, source, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (record.issue_no, record.draw_date, json.dumps(record.numbers), record.special_number, source, now, now),
    )
    return "inserted"


def sync_from_csv(conn: sqlite3.Connection, csv_path: str, source: str = "local_csv") -> Tuple[int, int, int]:
    records = parse_draw_csv(csv_path)
    return sync_from_records(conn, records, source)


def sync_from_records(conn: sqlite3.Connection, records: List[DrawRecord], source: str) -> Tuple[int, int, int]:
    if records:
        latest_existing = conn.execute(
            "SELECT issue_no FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1"
        ).fetchone()
        latest_incoming = max(records, key=lambda r: issue_sort_key(r.issue_no) or -1)
        if latest_existing:
            existing_key = issue_sort_key(str(latest_existing["issue_no"]))
            incoming_key = issue_sort_key(latest_incoming.issue_no)
            if existing_key is not None and incoming_key is not None and incoming_key < existing_key:
                print(
                    f"Warning: {source} latest issue {latest_incoming.issue_no} is behind "
                    f"database latest {latest_existing['issue_no']}."
                )
    inserted, updated = 0, 0
    for r in records:
        result = upsert_draw(conn, r, source)
        if result == "inserted":
            inserted += 1
        else:
            updated += 1
    conn.commit()
    return len(records), inserted, updated


def has_any_draw(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT 1 FROM draws LIMIT 1").fetchone()
    return row is not None


def parse_issue(issue_no: str) -> Optional[Tuple[str, int, int]]:
    parts = issue_no.split("/")
    if len(parts) != 2:
        return None
    year_s, seq_s = parts
    if not (year_s.isdigit() and seq_s.isdigit()):
        return None
    seq = int(seq_s)
    if not (1 <= seq <= 366):
        return None
    return year_s, seq, len(seq_s)


def issue_sort_key(issue_no: str) -> Optional[int]:
    parsed = parse_issue(issue_no)
    if not parsed:
        return None
    year_s, seq, _ = parsed
    return int(year_s) * 1000 + seq


def build_issue(year_s: str, seq: int, width: int) -> str:
    return f"{year_s}/{str(seq).zfill(width)}"


def next_issue(issue_no: str, draw_date: Optional[str] = None) -> str:
    parsed = parse_issue(issue_no)
    if not parsed:
        return issue_no
    year, seq, width = parsed
    normalized_date = _parse_date(draw_date or "")
    if normalized_date:
        date_value = datetime.strptime(normalized_date, "%Y-%m-%d")
        if date_value.month == 12 and date_value.day >= YEAR_END_ROLLOVER_DAY:
            next_year = str(int(year) + 1).zfill(len(year))
            return build_issue(next_year, 1, width)
    return build_issue(year, seq + 1, width)


def missing_issues_between(previous_issue: str, current_issue: str) -> List[str]:
    previous = parse_issue(previous_issue)
    current = parse_issue(current_issue)
    if not previous or not current:
        return []
    previous_year, previous_seq, _ = previous
    current_year, current_seq, current_width = current
    if (int(current_year), current_seq) <= (int(previous_year), previous_seq):
        return []

    if int(current_year) == int(previous_year):
        return [
            build_issue(current_year, seq, current_width)
            for seq in range(previous_seq + 1, current_seq)
        ]
    if int(current_year) == int(previous_year) + 1:
        return [build_issue(current_year, seq, current_width) for seq in range(1, current_seq)]

    missing = [
        build_issue(str(year).zfill(len(previous_year)), 1, 3)
        for year in range(int(previous_year) + 1, int(current_year))
    ]
    missing.extend(
        build_issue(current_year, seq, current_width)
        for seq in range(1, current_seq)
    )
    return missing


def missing_issues_since_latest(conn: sqlite3.Connection, incoming: List[DrawRecord]) -> List[str]:
    latest_row = conn.execute("SELECT issue_no FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1").fetchone()
    if not latest_row:
        return []

    latest_issue = str(latest_row["issue_no"])
    latest_key = issue_sort_key(latest_issue)
    if latest_key is None:
        return []

    future_records = [
        record
        for record in incoming
        if (issue_sort_key(record.issue_no) or -1) > latest_key
    ]
    future_records.sort(key=lambda record: issue_sort_key(record.issue_no) or -1)
    missing: List[str] = []
    previous_issue = latest_issue
    for record in future_records:
        missing.extend(missing_issues_between(previous_issue, record.issue_no))
        previous_issue = record.issue_no
    return missing


def load_recent_draws(conn: sqlite3.Connection, limit: int = 120) -> List[List[int]]:
    rows = conn.execute(
        "SELECT numbers_json FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [json.loads(r["numbers_json"]) for r in rows]


def _normalize(score_map: Dict[int, float]) -> Dict[int, float]:
    values = list(score_map.values())
    mn, mx = min(values), max(values)
    if mx == mn:
        return {k: 0.0 for k in score_map}
    return {k: (v - mn) / (mx - mn) for k, v in score_map.items()}


def _freq_map(draws: List[List[int]]) -> Dict[int, float]:
    freq = {n: 0.0 for n in ALL_NUMBERS}
    for draw in draws:
        for n in draw:
            freq[n] += 1.0
    return freq


def _omission_map(draws: List[List[int]]) -> Dict[int, float]:
    omission = {n: float(len(draws) + 1) for n in ALL_NUMBERS}
    for i, draw in enumerate(draws):
        for n in draw:
            omission[n] = min(omission[n], float(i + 1))
    return omission


def _momentum_map(draws: List[List[int]]) -> Dict[int, float]:
    m = {n: 0.0 for n in ALL_NUMBERS}
    for i, draw in enumerate(draws):
        w = 1.0 / (1.0 + i)
        for n in draw:
            m[n] += w
    return m


def _pair_affinity_map(draws: List[List[int]], window: int = 200) -> Dict[int, float]:
    pair_count: Dict[Tuple[int, int], int] = {}
    for draw in draws[:window]:
        s = sorted(draw)
        for i in range(len(s)):
            for j in range(i + 1, len(s)):
                key = (s[i], s[j])
                pair_count[key] = pair_count.get(key, 0) + 1

    social = {n: 0.0 for n in ALL_NUMBERS}
    for (a, b), c in pair_count.items():
        social[a] += float(c)
        social[b] += float(c)
    return social


def _zone_heat_map(draws: List[List[int]], window: int = 80) -> Dict[int, float]:
    zone_counts = [0.0] * 5
    w = draws[:window]
    if not w:
        return {n: 0.0 for n in ALL_NUMBERS}
    for draw in w:
        for n in draw:
            zone = min(4, (n - 1) // 10)
            zone_counts[zone] += 1.0
    expected = 6.0 * len(w) / 5.0
    zone_score = [expected - c for c in zone_counts]
    return {n: zone_score[min(4, (n - 1) // 10)] for n in ALL_NUMBERS}


def _pick_top_six(scores: Dict[int, float], reason: str) -> List[Tuple[int, int, float, str]]:
    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    picked: List[Tuple[int, float]] = []
    for n, s in ranked:
        if len(picked) == 6:
            break
        proposal = [pn for pn, _ in picked] + [n]
        odd_count = sum(1 for x in proposal if x % 2 == 1)
        if len(proposal) >= 4 and (odd_count == 0 or odd_count == len(proposal)):
            continue
        zone_counts: Dict[int, int] = {}
        for x in proposal:
            z = min(4, (x - 1) // 10)
            zone_counts[z] = zone_counts.get(z, 0) + 1
        if any(c >= 4 for c in zone_counts.values()):
            continue
        picked.append((n, s))
    while len(picked) < 6:
        for n, s in ranked:
            if n not in [pn for pn, _ in picked]:
                picked.append((n, s))
                break

    # Sum range adjustment: keep typical sum around history center.
    target_low, target_high = 95, 205
    top6 = [n for n, _ in picked[:6]]
    total = sum(top6)
    if not (target_low <= total <= target_high):
        for i in range(5, -1, -1):
            replaced = False
            for alt_n, alt_s in ranked:
                if alt_n in top6:
                    continue
                candidate = list(top6)
                candidate[i] = alt_n
                csum = sum(candidate)
                if target_low <= csum <= target_high:
                    picked[i] = (alt_n, alt_s)
                    top6 = candidate
                    replaced = True
                    break
            if replaced:
                break

    return [(n, idx + 1, s, f"{reason} score={s:.4f}") for idx, (n, s) in enumerate(picked)]


def _default_mined_config() -> Dict[str, float]:
    return {
        "window": 80.0,
        "w_freq": 0.40,
        "w_omit": 0.30,
        "w_mom": 0.20,
        "w_pair": 0.05,
        "w_zone": 0.05,
        "special_bonus": 0.0,
    }


def _candidate_mined_configs() -> List[Dict[str, float]]:
    windows = [40, 60, 80, 120, 160]
    weight_triplets = [
        (0.50, 0.30, 0.20),
        (0.45, 0.35, 0.20),
        (0.40, 0.40, 0.20),
        (0.35, 0.45, 0.20),
        (0.30, 0.50, 0.20),
        (0.60, 0.20, 0.20),
        (0.20, 0.60, 0.20),
        (0.40, 0.30, 0.30),
        (0.30, 0.40, 0.30),
    ]
    pair_zone_sets = [
        (0.00, 0.00),
        (0.05, 0.05),
        (0.10, 0.00),
        (0.00, 0.10),
    ]
    out: List[Dict[str, float]] = []
    for w in windows:
        for wf, wo, wm in weight_triplets:
            for wp, wz in pair_zone_sets:
                out.append(
                    {
                        "window": float(w),
                        "w_freq": wf,
                        "w_omit": wo,
                        "w_mom": wm,
                        "w_pair": wp,
                        "w_zone": wz,
                        # Special-number hits are 1/49 and unpredictable; rewarding
                        # them during selection only rewards luck, so score main hits.
                        "special_bonus": 0.0,
                    }
                )
    # The default config must be selectable: otherwise "do nothing" is not an
    # option and the miner is forced to adopt a noise champion.
    out.append(_default_mined_config())
    return out


def _apply_weight_config(
    draws: List[List[int]],
    config: Dict[str, float],
    reason: str,
) -> Tuple[List[Tuple[int, int, float, str]], int, float, Dict[int, float]]:
    window_size = int(config.get("window", 80))
    window = draws[: max(20, window_size)]
    freq = _normalize(_freq_map(window))
    omission = _normalize(_omission_map(window))
    momentum = _normalize(_momentum_map(window))
    pair = _normalize(_pair_affinity_map(window, window=min(200, len(window))))
    zone = _normalize(_zone_heat_map(window, window=min(80, len(window))))

    w_freq = float(config.get("w_freq", 0.45))
    w_omit = float(config.get("w_omit", 0.35))
    w_mom = float(config.get("w_mom", 0.20))
    w_pair = float(config.get("w_pair", 0.00))
    w_zone = float(config.get("w_zone", 0.00))

    scores: Dict[int, float] = {}
    for n in ALL_NUMBERS:
        scores[n] = (
            freq[n] * w_freq
            + omission[n] * w_omit
            + momentum[n] * w_mom
            + pair[n] * w_pair
            + zone[n] * w_zone
        )

    main_picks = _pick_top_six(scores, reason)
    main_set = {n for n, _, _, _ in main_picks}
    special_candidates = [(n, s) for n, s in sorted(scores.items(), key=lambda x: x[1], reverse=True) if n not in main_set]
    if not special_candidates:
        special_candidates = [(n, s) for n, s in sorted(scores.items(), key=lambda x: x[1], reverse=True)]
    special_number, special_score = special_candidates[0]
    return main_picks, special_number, special_score, scores


def _feature_records_for_mining(
    parsed_main: List[List[int]],
    start: int,
    end: int,
    windows: Sequence[int],
) -> list[tuple]:
    """Compute normalized feature maps per (issue, window) and flatten to rows.

    Feature maps depend only on the history window, not on the weight config,
    so they are computed once per (issue, window) and reused by all 36 configs
    that share that window. This is the main source of the speedup.
    """
    min_history = 20
    records: list[tuple] = []
    for i in range(start, end):
        for w in windows:
            hist_start = max(0, i - w)
            history_desc = [parsed_main[j] for j in range(i - 1, hist_start - 1, -1)]
            if len(history_desc) < min_history:
                continue
            freq = _normalize(_freq_map(history_desc))
            omission = _normalize(_omission_map(history_desc))
            momentum = _normalize(_momentum_map(history_desc))
            pair = _normalize(_pair_affinity_map(history_desc, window=min(200, len(history_desc))))
            zone = _normalize(_zone_heat_map(history_desc, window=min(80, len(history_desc))))
            for n in ALL_NUMBERS:
                records.append((i, w, n, freq[n], omission[n], momentum[n], pair[n], zone[n]))
    return records


def _finalize_fold_scores(accum: dict, folds: int):
    """Flatten per-fold accumulators: 1-D for folds=1, otherwise a matrix."""
    matrix = [
        [cell[0] / cell[1] if cell[1] else -1.0 for cell in cells]
        for cells in accum.values()
    ]
    if folds <= 1:
        return [row[0] for row in matrix]
    return matrix


def _duckdb_candidate_scores(
    rows: Sequence[sqlite3.Row],
    candidates: List[Dict[str, float]],
    min_history: int = 20,
    eval_span: int = 500,
    folds: int = 1,
):
    """Vectorized candidate scoring via DuckDB.

    DuckDB computes the weighted score for every (issue, config, number) triple
    in one SQL pass; the sequential pick-top-six constraints are still applied
    in Python, but each config's score map is now a cheap table lookup instead
    of recomputing five feature maps from scratch.

    ``folds=1`` returns one average score per candidate (legacy behaviour);
    ``folds>1`` returns a candidate x fold matrix for walk-forward validation.
    """
    import duckdb
    import pandas as pd

    parsed_main = [json.loads(r["numbers_json"]) for r in rows]
    parsed_special = [int(r["special_number"]) for r in rows]
    start = max(min_history, len(rows) - eval_span)
    windows = sorted({int(c["window"]) for c in candidates})

    records = _feature_records_for_mining(parsed_main, start, len(rows), windows)
    df_features = pd.DataFrame(
        records, columns=["i", "w", "n", "freq", "omit", "mom", "pair", "zone"]
    )
    df_configs = pd.DataFrame(
        [
            {
                "cid": k,
                "window": int(c["window"]),
                "w_freq": float(c["w_freq"]),
                "w_omit": float(c["w_omit"]),
                "w_mom": float(c["w_mom"]),
                "w_pair": float(c["w_pair"]),
                "w_zone": float(c["w_zone"]),
                "bonus": float(c["special_bonus"]),
            }
            for k, c in enumerate(candidates)
        ]
    )

    con = duckdb.connect()
    try:
        con.register("features", df_features)
        con.register("configs", df_configs)
        df_scores = con.execute(
            """
            SELECT f.i, c.cid, f.n,
                   f.freq * c.w_freq + f.omit * c.w_omit + f.mom * c.w_mom
                   + f.pair * c.w_pair + f.zone * c.w_zone AS score
            FROM features f
            JOIN configs c ON f.w = c.window
            """
        ).fetchdf()
    finally:
        con.close()

    n_folds = max(1, folds)
    span = max(1, len(rows) - start)
    accum = {k: [[0.0, 0] for _ in range(n_folds)] for k in range(len(candidates))}
    for (i, cid), group in df_scores.groupby(["i", "cid"], sort=False):
        score_map = {int(n): float(s) for n, s in zip(group["n"], group["score"])}
        picks = _pick_top_six(score_map, "规律挖掘")
        picked_main = [n for n, _, _, _ in picks]
        main_set = set(picked_main)
        special_candidates = [
            (n, s)
            for n, s in sorted(score_map.items(), key=lambda x: x[1], reverse=True)
            if n not in main_set
        ]
        if not special_candidates:
            special_candidates = sorted(score_map.items(), key=lambda x: x[1], reverse=True)
        special = special_candidates[0][0]
        hit_count = len([n for n in picked_main if n in set(parsed_main[i])])
        special_hit = 1 if int(special) == parsed_special[i] else 0
        fold = min(n_folds - 1, (i - start) * n_folds // span)
        cell = accum[cid][fold]
        cell[0] += hit_count / 6.0 + float(candidates[cid].get("special_bonus", 0.0)) * special_hit
        cell[1] += 1

    return _finalize_fold_scores(accum, folds)


def _python_candidate_scores(
    rows: Sequence[sqlite3.Row],
    candidates: List[Dict[str, float]],
    min_history: int = 20,
    eval_span: int = 500,
    folds: int = 1,
):
    """Original Python loop, kept as a fallback and consistency reference."""
    start = max(min_history, len(rows) - eval_span)
    parsed_main = [json.loads(r["numbers_json"]) for r in rows]
    parsed_special = [int(r["special_number"]) for r in rows]
    n_folds = max(1, folds)
    span = max(1, len(rows) - start)
    accum = {k: [[0.0, 0] for _ in range(n_folds)] for k in range(len(candidates))}
    for k, cfg in enumerate(candidates):
        for i in range(start, len(rows)):
            hist_start = max(0, i - int(cfg["window"]))
            history_desc = [parsed_main[j] for j in range(i - 1, hist_start - 1, -1)]
            if len(history_desc) < min_history:
                continue
            picks, special, _, _ = _apply_weight_config(history_desc, cfg, "规律挖掘")
            picked_main = [n for n, _, _, _ in picks]
            win_main = set(parsed_main[i])
            hit_count = len([n for n in picked_main if n in win_main])
            special_hit = 1 if int(special) == parsed_special[i] else 0
            fold = min(n_folds - 1, (i - start) * n_folds // span)
            cell = accum[k][fold]
            cell[0] += hit_count / 6.0 + float(cfg.get("special_bonus", 0.0)) * special_hit
            cell[1] += 1
    return _finalize_fold_scores(accum, folds)


def _select_mined_config(
    candidates: List[Dict[str, float]],
    fold_scores: Sequence[Sequence[float]],
    folds: int,
    baseline_idx: int,
) -> Tuple[Dict[str, float], Dict[str, object]]:
    """Validate the selection procedure itself out-of-sample before adopting.

    For every validation fold f>0, pick the best candidate using only folds < f,
    then measure its excess over the default config on fold f. A mined config is
    adopted only when the mean out-of-sample gain is significantly positive;
    otherwise the default config is kept. This avoids adopting a noise champion
    selected by argmax over ~180 correlated candidates.
    """
    means = [sum(s) / len(s) for s in fold_scores]
    final_pick = max(range(len(candidates)), key=lambda c: means[c]) if means else baseline_idx
    gains: List[float] = []
    chosen: List[int] = []
    for f in range(1, folds):
        train_means = [sum(s[:f]) / f for s in fold_scores]
        pick = max(range(len(candidates)), key=lambda c: train_means[c])
        chosen.append(pick)
        gains.append(fold_scores[pick][f] - fold_scores[baseline_idx][f])
    mean_gain = sum(gains) / len(gains) if gains else 0.0
    if len(gains) >= 2:
        var = sum((g - mean_gain) ** 2 for g in gains) / (len(gains) - 1)
        se = math.sqrt(var / len(gains))
        z = mean_gain / se if se > 0 else (math.copysign(99.0, mean_gain) if mean_gain else 0.0)
    else:
        z = 0.0
    adopted = bool(mean_gain > 0 and z >= MINED_SELECTION_Z and folds >= 3)
    cfg = candidates[final_pick] if adopted else _default_mined_config()
    diag: Dict[str, object] = {
        "folds": folds,
        "candidates": len(candidates),
        "baseline_index": baseline_idx,
        "final_pick": final_pick,
        "final_rate": means[final_pick] if means else 0.0,
        "baseline_rate": means[baseline_idx] if means else 0.0,
        "mean_oos_gain": mean_gain,
        "z": z,
        "threshold": MINED_SELECTION_Z,
        "adopted": adopted,
        "oos_gains": [round(g, 6) for g in gains],
        "chosen_per_fold": chosen,
        "verdict": "样本外显著，采用挖掘配置" if adopted else "无样本外证据，回退默认配置",
    }
    return cfg, diag


def mine_pattern_result(rows: Sequence[sqlite3.Row]) -> Tuple[Dict[str, float], Dict[str, object]]:
    """Mine a config together with its walk-forward validation diagnostics."""
    if len(rows) < 120:
        return _default_mined_config(), {
            "folds": 0, "adopted": False, "verdict": "历史不足，使用默认配置",
        }

    candidates = _candidate_mined_configs()
    baseline_idx = len(candidates) - 1  # default config is appended last
    min_history = 20
    eval_span = min(500, len(rows) - min_history)
    folds = max(1, min(MINED_FOLDS, eval_span // 100))  # at least 100 issues per fold

    # DuckDB is optional: fall back to the original loop when unavailable.
    try:
        scores = _duckdb_candidate_scores(rows, candidates, min_history, eval_span, folds=folds)
    except (ImportError, ModuleNotFoundError):
        scores = _python_candidate_scores(rows, candidates, min_history, eval_span, folds=folds)

    # Tolerate a 1-D return from patched/legacy scorers (single fold).
    if scores and not isinstance(scores[0], (list, tuple)):
        scores = [[float(s)] for s in scores]
        folds = 1
    cfg, diag = _select_mined_config(candidates, scores, folds, baseline_idx)
    diag["eval_issues"] = eval_span
    return cfg, diag


def mine_pattern_config_from_rows(rows: Sequence[sqlite3.Row]) -> Dict[str, float]:
    """Compatibility wrapper returning only the selected config."""
    return mine_pattern_result(rows)[0]


def mined_config_for_history(rows: Sequence[sqlite3.Row], with_diagnostics: bool = False) -> object:
    refit_count = (len(rows) // MINED_CONFIG_REBUILD_INTERVAL) * MINED_CONFIG_REBUILD_INTERVAL
    if refit_count < 120:
        result: Tuple[Dict[str, float], Dict[str, object]] = (
            _default_mined_config(),
            {"folds": 0, "adopted": False, "verdict": "历史不足，使用默认配置"},
        )
    else:
        result = mine_pattern_result(rows[:refit_count])
    return result if with_diagnostics else result[0]


def ensure_mined_pattern_config(conn: sqlite3.Connection, force: bool = False) -> Dict[str, float]:
    latest = conn.execute(
        "SELECT issue_no FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1"
    ).fetchone()
    latest_issue = str(latest["issue_no"]) if latest else ""
    if not force:
        cached = get_model_state(conn, MINED_CONFIG_KEY)
        if cached:
            try:
                obj = json.loads(cached)
                if isinstance(obj, dict) and obj.get("through_issue") == latest_issue:
                    cfg = obj.get("config")
                    if isinstance(cfg, dict):
                        return cfg
            except (TypeError, ValueError):
                pass

    rows = _draws_ordered_asc(conn)
    result = mined_config_for_history(rows, with_diagnostics=True)
    if isinstance(result, tuple):
        cfg, diag = result
    else:  # patched/legacy shim returning only the config
        cfg, diag = result, {}
    set_model_state(
        conn,
        MINED_CONFIG_KEY,
        json.dumps(
            {"through_issue": latest_issue, "config": cfg, "diagnostics": diag},
            ensure_ascii=False,
        ),
    )
    conn.commit()
    return cfg


def mining_diagnostics(conn: sqlite3.Connection) -> Dict[str, object]:
    """Cached walk-forward diagnostics from the last config mining run."""
    cached = get_model_state(conn, MINED_CONFIG_KEY)
    if not cached:
        return {}
    try:
        obj = json.loads(cached)
        diag = obj.get("diagnostics") if isinstance(obj, dict) else None
        return diag if isinstance(diag, dict) else {}
    except (TypeError, ValueError):
        return {}


def _rank_vote_score(score_maps: Sequence[Dict[int, float]]) -> Dict[int, float]:
    votes = {n: 0.0 for n in ALL_NUMBERS}
    for m in score_maps:
        ranked = sorted(m.items(), key=lambda x: x[1], reverse=True)
        for rank, (n, _) in enumerate(ranked):
            votes[n] += float(49 - rank)
    return _normalize(votes)


def _softmax_weights(values: Dict[str, float]) -> Dict[str, float]:
    if not values:
        return {}
    peak = max(values.values())
    exps = {key: math.exp(value - peak) for key, value in values.items()}
    total = sum(exps.values())
    return {key: value / total for key, value in exps.items()}


def _percentile_rank_map(score_map: Dict[int, float]) -> Dict[int, float]:
    items = sorted(score_map.items(), key=lambda x: (-x[1], x[0]))
    if not items:
        return {}
    ranks: Dict[int, float] = {}
    index = 0
    while index < len(items):
        end = index + 1
        while end < len(items) and abs(items[end][1] - items[index][1]) < 1e-12:
            end += 1
        average_rank = (index + end - 1) / 2.0
        value = 1.0 - average_rank / (len(items) - 1) if len(items) > 1 else 1.0
        for item in items[index:end]:
            ranks[item[0]] = value
        index = end
    return ranks


def _rank_correlation(left: Dict[int, float], right: Dict[int, float]) -> float:
    numbers = [n for n in ALL_NUMBERS if n in left and n in right]
    if len(numbers) < 2:
        return 0.0
    left_mean = sum(left[n] for n in numbers) / len(numbers)
    right_mean = sum(right[n] for n in numbers) / len(numbers)
    left_var = sum((left[n] - left_mean) ** 2 for n in numbers)
    right_var = sum((right[n] - right_mean) ** 2 for n in numbers)
    if left_var <= 1e-12 or right_var <= 1e-12:
        return 0.0
    covariance = sum((left[n] - left_mean) * (right[n] - right_mean) for n in numbers)
    return covariance / math.sqrt(left_var * right_var)


def _adaptive_performance_weights(
    conn: sqlite3.Connection,
    target_issue: str,
    metric: str,
) -> Dict[str, float]:
    placeholders = ",".join("?" for _ in ADAPTIVE_EXPERT_IDS)
    target = conn.execute(
        "SELECT draw_date FROM draws WHERE issue_no = ?",
        (target_issue,),
    ).fetchone()
    params: List[object] = list(ADAPTIVE_EXPERT_IDS)
    date_filter = ""
    if target:
        date_filter = "AND d.draw_date < ?"
        params.append(str(target["draw_date"]))
    params.append(ADAPTIVE_PERFORMANCE_WINDOW)
    rows = conn.execute(
        f"""
        WITH ranked AS (
          SELECT r.strategy, r.hit_rate, COALESCE(r.special_hit, 0) AS special_hit,
                 d.draw_date,
                 ROW_NUMBER() OVER (
                   PARTITION BY r.strategy
                   ORDER BY d.draw_date DESC, r.issue_no DESC
                 ) AS recency
          FROM prediction_runs r
          JOIN draws d ON d.issue_no = r.issue_no
          WHERE r.status = 'REVIEWED'
            AND r.strategy IN ({placeholders})
            {date_filter}
        )
        SELECT strategy, hit_rate, special_hit
        FROM ranked
        WHERE recency <= ?
        ORDER BY strategy, recency
        """,
        params,
    ).fetchall()

    history = {strategy: [] for strategy in ADAPTIVE_EXPERT_IDS}
    for row in rows:
        value = float(row["hit_rate"]) if metric == "main" else float(row["special_hit"])
        history[str(row["strategy"])].append(value)

    baseline = 6.0 / 49.0 if metric == "main" else 1.0 / 49.0
    logits: Dict[str, float] = {}
    for strategy in ADAPTIVE_EXPERT_IDS:
        values = history[strategy]
        if not values:
            logits[strategy] = 0.0
            continue
        decay_weights = [ADAPTIVE_PERFORMANCE_DECAY ** index for index in range(len(values))]
        weight_sum = sum(decay_weights)
        mean = sum(weight * value for weight, value in zip(decay_weights, values)) / weight_sum
        effective_n = weight_sum * weight_sum / sum(weight * weight for weight in decay_weights)
        shrunk_excess = (mean - baseline) * effective_n / (effective_n + ADAPTIVE_PRIOR_STRENGTH)
        logits[strategy] = max(-1.0, min(1.0, 100.0 * shrunk_excess))
    return _softmax_weights(logits)


def _adaptive_coherence_weights(rank_maps: Dict[str, Dict[int, float]]) -> Dict[str, float]:
    if len(ADAPTIVE_EXPERT_IDS) < 2:
        return {strategy: 1.0 / len(ADAPTIVE_EXPERT_IDS) for strategy in ADAPTIVE_EXPERT_IDS}
    coherence: Dict[str, float] = {}
    for strategy in ADAPTIVE_EXPERT_IDS:
        correlations = [
            _rank_correlation(rank_maps[strategy], rank_maps[other])
            for other in ADAPTIVE_EXPERT_IDS
            if other != strategy
        ]
        coherence[strategy] = (sum(correlations) / len(correlations) + 1.0) / 2.0
    return _softmax_weights({key: 4.0 * (value - 0.5) for key, value in coherence.items()})


def _combine_adaptive_weights(
    performance: Dict[str, float],
    coherence: Dict[str, float],
) -> Dict[str, float]:
    mixed = {
        strategy: (1.0 - ADAPTIVE_COHERENCE_BETA) * performance[strategy]
        + ADAPTIVE_COHERENCE_BETA * coherence[strategy]
        for strategy in ADAPTIVE_EXPERT_IDS
    }
    total = sum(mixed.values())
    normalized = {strategy: value / total for strategy, value in mixed.items()}
    excess = {
        strategy: max(0.0, value - ADAPTIVE_WEIGHT_FLOOR)
        for strategy, value in normalized.items()
    }
    excess_total = sum(excess.values())
    remaining = 1.0 - ADAPTIVE_WEIGHT_FLOOR * len(ADAPTIVE_EXPERT_IDS)
    if excess_total <= 0.0:
        return {strategy: 1.0 / len(ADAPTIVE_EXPERT_IDS) for strategy in ADAPTIVE_EXPERT_IDS}
    return {
        strategy: ADAPTIVE_WEIGHT_FLOOR + remaining * excess[strategy] / excess_total
        for strategy in ADAPTIVE_EXPERT_IDS
    }


def generate_adaptive_strategy(
    conn: sqlite3.Connection,
    target_issue: str,
    expert_score_maps: Dict[str, Dict[int, float]],
) -> Tuple[List[Tuple[int, int, float, str]], int, float, Dict[int, float]]:
    rank_maps = {
        strategy: _percentile_rank_map(expert_score_maps[strategy])
        for strategy in ADAPTIVE_EXPERT_IDS
    }
    main_weights = _combine_adaptive_weights(
        _adaptive_performance_weights(conn, target_issue, "main"),
        _adaptive_coherence_weights(rank_maps),
    )
    special_weights = _combine_adaptive_weights(
        _adaptive_performance_weights(conn, target_issue, "special"),
        _adaptive_coherence_weights(rank_maps),
    )

    scores: Dict[int, float] = {}
    for number in ALL_NUMBERS:
        mean = sum(main_weights[strategy] * rank_maps[strategy][number] for strategy in ADAPTIVE_EXPERT_IDS)
        variance = sum(
            main_weights[strategy] * (rank_maps[strategy][number] - mean) ** 2
            for strategy in ADAPTIVE_EXPERT_IDS
        )
        consensus = sum(
            main_weights[strategy]
            for strategy in ADAPTIVE_EXPERT_IDS
            if rank_maps[strategy][number] >= 0.60
        )
        scores[number] = mean - 0.15 * variance + 0.05 * consensus

    picked = _pick_top_six(scores, "一致性自适应集成")
    main_set = {number for number, _, _, _ in picked}
    special_scores = {
        number: sum(
            special_weights[strategy] * rank_maps[strategy][number]
            for strategy in ADAPTIVE_EXPERT_IDS
        )
        for number in ALL_NUMBERS
    }
    candidates = [
        (number, score)
        for number, score in sorted(special_scores.items(), key=lambda x: (-x[1], x[0]))
        if number not in main_set
    ]
    special_number, special_score = candidates[0]
    return picked, special_number, special_score, scores


def _build_candidate_pools(scores: Dict[int, float], main6: List[int]) -> Dict[int, List[int]]:
    ranked = [n for n, _ in sorted(scores.items(), key=lambda x: x[1], reverse=True)]
    main_unique = []
    for n in main6:
        if n not in main_unique:
            main_unique.append(n)

    rest = [n for n in ranked if n not in main_unique]
    pool10 = main_unique + rest[: max(0, 10 - len(main_unique))]
    pool14 = main_unique + rest[: max(0, 14 - len(main_unique))]
    pool20 = main_unique + rest[: max(0, 20 - len(main_unique))]
    return {6: main_unique[:6], 10: pool10[:10], 14: pool14[:14], 20: pool20[:20]}


def _pool_hit_count(pool_numbers: Sequence[int], winning: set[int]) -> int:
    return len([n for n in pool_numbers if n in winning])


def _save_prediction_pools(conn: sqlite3.Connection, run_id: int, pools: Dict[int, List[int]]) -> None:
    conn.execute("DELETE FROM prediction_pools WHERE run_id = ?", (run_id,))
    now = utc_now()
    for pool_size, numbers in pools.items():
        conn.execute(
            """
            INSERT INTO prediction_pools(run_id, pool_size, numbers_json, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (run_id, int(pool_size), json.dumps(numbers), now),
        )


def get_pool_numbers_for_run(conn: sqlite3.Connection, run_id: int, pool_size: int = 6) -> List[int]:
    row = conn.execute(
        "SELECT numbers_json FROM prediction_pools WHERE run_id = ? AND pool_size = ?",
        (run_id, int(pool_size)),
    ).fetchone()
    if not row:
        return []
    try:
        nums = json.loads(row["numbers_json"])
    except Exception:
        return []
    return [int(n) for n in nums if isinstance(n, (int, float)) or str(n).isdigit()]


def _ensemble_strategy(
    draws: List[List[int]],
    mined_cfg: Optional[Dict[str, float]],
    adaptive_score_map: Optional[Dict[int, float]] = None,
) -> Tuple[List[Tuple[int, int, float, str]], int, float, Dict[int, float]]:
    m_hot = _apply_weight_config(draws, {"window": 80.0, "w_freq": 0.8, "w_omit": 0.0, "w_mom": 0.2}, "热号策略")
    m_cold = _apply_weight_config(draws, {"window": 80.0, "w_freq": 0.0, "w_omit": 0.7, "w_mom": 0.3}, "冷号回补")
    m_mom = _apply_weight_config(draws, {"window": 80.0, "w_freq": 0.1, "w_omit": 0.0, "w_mom": 0.9}, "近期动量")
    m_bal = _apply_weight_config(
        draws,
        {"window": 80.0, "w_freq": 0.4, "w_omit": 0.3, "w_mom": 0.2, "w_pair": 0.05, "w_zone": 0.05},
        "组合策略",
    )
    m_mined = _apply_weight_config(draws, mined_cfg or _default_mined_config(), "规律挖掘")

    score_maps = [m_hot[3], m_cold[3], m_mom[3], m_bal[3], m_mined[3]]
    if adaptive_score_map is not None:
        score_maps.append(adaptive_score_map)

    voted = _rank_vote_score(score_maps)
    picked = _pick_top_six(voted, "集成投票")
    main_set = {n for n, _, _, _ in picked}
    candidates = [(n, s) for n, s in sorted(voted.items(), key=lambda x: x[1], reverse=True) if n not in main_set]
    if not candidates:
        candidates = sorted(voted.items(), key=lambda x: x[1], reverse=True)
    special_number, special_score = candidates[0]
    return picked, special_number, special_score, voted


def generate_strategy(
    draws: List[List[int]],
    strategy: str,
    mined_config: Optional[Dict[str, float]] = None,
    adaptive_score_map: Optional[Dict[int, float]] = None,
) -> Tuple[List[Tuple[int, int, float, str]], int, float, Dict[int, float]]:
    if strategy == "hot_v1":
        return _apply_weight_config(draws, {"window": 80.0, "w_freq": 0.8, "w_omit": 0.0, "w_mom": 0.2}, "热号策略")
    if strategy == "cold_rebound_v1":
        return _apply_weight_config(draws, {"window": 80.0, "w_freq": 0.0, "w_omit": 0.7, "w_mom": 0.3}, "冷号回补")
    if strategy == "momentum_v1":
        return _apply_weight_config(draws, {"window": 80.0, "w_freq": 0.1, "w_omit": 0.0, "w_mom": 0.9}, "近期动量")
    if strategy == "ensemble_v2":
        return _ensemble_strategy(draws, mined_config)
    if strategy == ADAPTIVE_ENSEMBLE_STRATEGY_ID:
        if adaptive_score_map is None:
            raise ValueError("Adaptive ensemble strategy requires the adaptive expert score map")
        return _ensemble_strategy(draws, mined_config, adaptive_score_map=adaptive_score_map)
    if strategy == "pattern_mined_v1":
        cfg = mined_config or _default_mined_config()
        return _apply_weight_config(draws, cfg, "规律挖掘")
    return _apply_weight_config(
        draws,
        {"window": 80.0, "w_freq": 0.40, "w_omit": 0.30, "w_mom": 0.20, "w_pair": 0.05, "w_zone": 0.05},
        "组合策略",
    )


def load_draw_rows_before_issue(conn: sqlite3.Connection, issue_no: str) -> List[sqlite3.Row]:
    target_key = issue_sort_key(issue_no)
    if target_key is None:
        raise ValueError(f"Invalid issue number: {issue_no}")
    return [
        row
        for row in _draws_ordered_asc(conn)
        if (issue_sort_key(str(row["issue_no"])) or -1) < target_key
    ]


def generate_predictions(conn: sqlite3.Connection, issue_no: Optional[str] = None) -> str:
    row = conn.execute(
        "SELECT issue_no, draw_date FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1"
    ).fetchone()
    if not row:
        raise RuntimeError("No draws found. Run sync/bootstrap first.")
    latest_issue = str(row["issue_no"])
    target_issue = issue_no or next_issue(latest_issue, str(row["draw_date"]))
    as_of_rows = load_draw_rows_before_issue(conn, target_issue)
    draws = [json.loads(r["numbers_json"]) for r in as_of_rows[-200:]]
    if len(draws) < 20:
        raise RuntimeError("Need at least 20 draws to generate predictions.")
    latest_key = issue_sort_key(latest_issue)
    target_key = issue_sort_key(target_issue)
    if latest_key is not None and target_key is not None and target_key <= latest_key:
        mined_cfg = mined_config_for_history(as_of_rows)
    else:
        mined_cfg = ensure_mined_pattern_config(conn, force=False)

    expert_score_maps: Dict[str, Dict[int, float]] = {}
    for strategy in STRATEGY_IDS:
        now = utc_now()
        existing = conn.execute(
            "SELECT id, status FROM prediction_runs WHERE issue_no = ? AND strategy = ?",
            (target_issue, strategy),
        ).fetchone()
        if existing and str(existing["status"]) == "REVIEWED":
            if strategy in ADAPTIVE_EXPERT_IDS:
                expert_score_maps[strategy] = generate_strategy(draws, strategy, mined_config=mined_cfg)[3]
            elif strategy == ADAPTIVE_STRATEGY_ID:
                expert_score_maps[strategy] = generate_adaptive_strategy(
                    conn,
                    target_issue,
                    expert_score_maps,
                )[3]
            continue
        if existing:
            run_id = existing["id"]
            conn.execute(
                """
                UPDATE prediction_runs
                SET status='PENDING', hit_count=NULL, hit_rate=NULL,
                    hit_count_10=NULL, hit_rate_10=NULL,
                    hit_count_14=NULL, hit_rate_14=NULL,
                    hit_count_20=NULL, hit_rate_20=NULL,
                    special_hit=NULL, reviewed_at=NULL, created_at=?
                WHERE id=?
                """,
                (now, run_id),
            )
            conn.execute("DELETE FROM prediction_picks WHERE run_id = ?", (run_id,))
        else:
            cur = conn.execute(
                """
                INSERT INTO prediction_runs(issue_no, strategy, status, created_at)
                VALUES (?, ?, 'PENDING', ?)
                """,
                (target_issue, strategy, now),
            )
            run_id = cur.lastrowid

        if strategy == ADAPTIVE_STRATEGY_ID:
            picks, special_number, special_score, score_map = generate_adaptive_strategy(
                conn,
                target_issue,
                expert_score_maps,
            )
        else:
            picks, special_number, special_score, score_map = generate_strategy(
                draws,
                strategy,
                mined_config=mined_cfg,
                adaptive_score_map=expert_score_maps.get(ADAPTIVE_STRATEGY_ID),
            )
        if strategy in ADAPTIVE_EXPERT_IDS or strategy == ADAPTIVE_STRATEGY_ID:
            expert_score_maps[strategy] = score_map
        main_numbers = [n for n, _, _, _ in picks]
        conn.executemany(
            """
            INSERT INTO prediction_picks(run_id, pick_type, number, rank, score, reason)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [(run_id, "MAIN", n, rank, score, reason) for n, rank, score, reason in picks]
            + [(run_id, "SPECIAL", special_number, 1, special_score, "特别号候选")],
        )
        # Build 6/10/14/20 pools from the strategy score ordering.
        # Use pick scores as primary signal and fill with remaining numbers by score rank.
        pools = _build_candidate_pools(score_map, main_numbers)
        _save_prediction_pools(conn, int(run_id), pools)
    conn.commit()
    return target_issue


def _draws_ordered_asc(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT issue_no, draw_date, numbers_json, special_number FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall()


def run_historical_backtest(
    conn: sqlite3.Connection,
    min_history: int = 20,
    rebuild: bool = False,
    progress_every: int = 20,
) -> Tuple[int, int]:
    draws = _draws_ordered_asc(conn)
    if len(draws) <= min_history:
        return 0, 0

    if rebuild:
        conn.execute(
            """
            DELETE FROM prediction_picks
            WHERE run_id IN (SELECT id FROM prediction_runs WHERE issue_no IN (SELECT issue_no FROM draws))
            """
        )
        conn.execute(
            """
            DELETE FROM prediction_pools
            WHERE run_id IN (SELECT id FROM prediction_runs WHERE issue_no IN (SELECT issue_no FROM draws))
            """
        )
        conn.execute(
            """
            DELETE FROM prediction_runs
            WHERE issue_no IN (SELECT issue_no FROM draws)
            """
        )

    issues_processed = 0
    runs_processed = 0
    total_targets = len(draws) - min_history
    started_at = time.time()

    mined_cfg_cache: Dict[int, Dict[str, float]] = {}
    print(
        f"[backtest] start: total_issues={total_targets}, strategies_per_issue={len(STRATEGY_IDS)}, rebuild={rebuild}",
        flush=True,
    )

    for i in range(min_history, len(draws)):
        target = draws[i]
        issue_no = str(target["issue_no"])
        existing_rows = conn.execute(
            """
            SELECT strategy
            FROM prediction_runs
            WHERE issue_no = ? AND status = 'REVIEWED'
            """,
            (issue_no,),
        ).fetchall()
        existing_strategies = {str(row["strategy"]) for row in existing_rows}
        if len(existing_strategies) >= len(STRATEGY_IDS):
            continue
        strategies_to_process = [
            strategy for strategy in STRATEGY_IDS if strategy not in existing_strategies
        ]

        history_desc = [json.loads(draws[j]["numbers_json"]) for j in range(i - 1, -1, -1)]
        winning_main = set(json.loads(target["numbers_json"]))
        winning_special = int(target["special_number"])
        expert_score_maps: Dict[str, Dict[int, float]] = {}
        needs_adaptive = (
            ADAPTIVE_STRATEGY_ID in strategies_to_process
            or ADAPTIVE_ENSEMBLE_STRATEGY_ID in strategies_to_process
        )
        if needs_adaptive:
            for expert in ADAPTIVE_EXPERT_IDS:
                expert_score_maps[expert] = generate_strategy(history_desc, expert)[3]
            if ADAPTIVE_STRATEGY_ID not in strategies_to_process:
                expert_score_maps[ADAPTIVE_STRATEGY_ID] = generate_adaptive_strategy(
                    conn,
                    issue_no,
                    expert_score_maps,
                )[3]

        for strategy in strategies_to_process:
            mined_cfg = None
            if strategy == "pattern_mined_v1":
                # Keep live and backtest on the same 50-issue refit bucket.
                bucket = i // MINED_CONFIG_REBUILD_INTERVAL
                if bucket not in mined_cfg_cache:
                    mined_cfg_cache[bucket] = mined_config_for_history(draws[:i])
                mined_cfg = mined_cfg_cache[bucket]
            if strategy == ADAPTIVE_STRATEGY_ID:
                main_picks, special_number, special_score, score_map = generate_adaptive_strategy(
                    conn,
                    issue_no,
                    expert_score_maps,
                )
            else:
                main_picks, special_number, special_score, score_map = generate_strategy(
                    history_desc,
                    strategy,
                    mined_config=mined_cfg,
                    adaptive_score_map=expert_score_maps.get(ADAPTIVE_STRATEGY_ID),
                )
            if strategy in ADAPTIVE_EXPERT_IDS or strategy == ADAPTIVE_STRATEGY_ID:
                expert_score_maps[strategy] = score_map
            picked_main = [n for n, _, _, _ in main_picks]
            pools = _build_candidate_pools(score_map, picked_main)
            hit_count = len([n for n in picked_main if n in winning_main])
            hit_rate = round(hit_count / 6.0, 4)
            hit_count_10 = _pool_hit_count(pools[10], winning_main)
            hit_count_14 = _pool_hit_count(pools[14], winning_main)
            hit_count_20 = _pool_hit_count(pools[20], winning_main)
            hit_rate_10 = round(hit_count_10 / 6.0, 4)
            hit_rate_14 = round(hit_count_14 / 6.0, 4)
            hit_rate_20 = round(hit_count_20 / 6.0, 4)
            special_hit = 1 if special_number == winning_special else 0

            now = utc_now()
            row = conn.execute(
                "SELECT id FROM prediction_runs WHERE issue_no = ? AND strategy = ?",
                (issue_no, strategy),
            ).fetchone()
            if row:
                run_id = int(row["id"])
                conn.execute(
                    """
                    UPDATE prediction_runs
                    SET status='REVIEWED', hit_count=?, hit_rate=?,
                        hit_count_10=?, hit_rate_10=?,
                        hit_count_14=?, hit_rate_14=?,
                        hit_count_20=?, hit_rate_20=?,
                        special_hit=?, created_at=?, reviewed_at=?
                    WHERE id=?
                    """,
                    (
                        hit_count,
                        hit_rate,
                        hit_count_10,
                        hit_rate_10,
                        hit_count_14,
                        hit_rate_14,
                        hit_count_20,
                        hit_rate_20,
                        special_hit,
                        now,
                        now,
                        run_id,
                    ),
                )
                conn.execute("DELETE FROM prediction_picks WHERE run_id = ?", (run_id,))
            else:
                cur = conn.execute(
                    """
                    INSERT INTO prediction_runs(
                      issue_no, strategy, status, hit_count, hit_rate,
                      hit_count_10, hit_rate_10, hit_count_14, hit_rate_14, hit_count_20, hit_rate_20,
                      special_hit, created_at, reviewed_at
                    )
                    VALUES (?, ?, 'REVIEWED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        issue_no,
                        strategy,
                        hit_count,
                        hit_rate,
                        hit_count_10,
                        hit_rate_10,
                        hit_count_14,
                        hit_rate_14,
                        hit_count_20,
                        hit_rate_20,
                        special_hit,
                        now,
                        now,
                    ),
                )
                run_id = int(cur.lastrowid)

            conn.executemany(
                """
                INSERT INTO prediction_picks(run_id, pick_type, number, rank, score, reason)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [(run_id, "MAIN", n, rank, score, reason) for n, rank, score, reason in main_picks]
                + [(run_id, "SPECIAL", special_number, 1, special_score, "特别号候选")],
            )
            _save_prediction_pools(conn, run_id, pools)
            runs_processed += 1

        issues_processed += 1
        if not rebuild and issues_processed % 50 == 0:
            conn.commit()
        if (
            issues_processed == 1
            or issues_processed == total_targets
            or (progress_every > 0 and issues_processed % progress_every == 0)
        ):
            elapsed = max(time.time() - started_at, 1e-9)
            pct = (issues_processed / total_targets) * 100.0 if total_targets > 0 else 100.0
            speed = issues_processed / elapsed
            eta = ((total_targets - issues_processed) / speed) if speed > 0 else 0.0
            print(
                f"[backtest] progress: {issues_processed}/{total_targets} ({pct:.1f}%), "
                f"runs={runs_processed}, elapsed={elapsed:.0f}s, eta={eta:.0f}s",
                flush=True,
            )

    conn.commit()
    return issues_processed, runs_processed


def review_issue(conn: sqlite3.Connection, issue_no: str) -> int:
    draw = conn.execute("SELECT numbers_json, special_number FROM draws WHERE issue_no = ?", (issue_no,)).fetchone()
    if not draw:
        return 0
    winning = set(json.loads(draw["numbers_json"]))
    winning_special = int(draw["special_number"])
    runs = conn.execute(
        "SELECT id FROM prediction_runs WHERE issue_no = ? AND status = 'PENDING'",
        (issue_no,),
    ).fetchall()
    count = 0
    for run in runs:
        run_id = run["id"]
        picks = conn.execute(
            "SELECT pick_type, number FROM prediction_picks WHERE run_id = ?",
            (run_id,),
        ).fetchall()
        main_picked = [p["number"] for p in picks if p["pick_type"] in (None, "MAIN")]
        special_picked = [p["number"] for p in picks if p["pick_type"] == "SPECIAL"]
        pool10 = get_pool_numbers_for_run(conn, int(run_id), 10) or main_picked
        pool14 = get_pool_numbers_for_run(conn, int(run_id), 14) or main_picked
        pool20 = get_pool_numbers_for_run(conn, int(run_id), 20) or main_picked
        hit_count = len([n for n in main_picked if n in winning])
        hit_rate = round(hit_count / 6.0, 4)
        hit_count_10 = _pool_hit_count(pool10, winning)
        hit_count_14 = _pool_hit_count(pool14, winning)
        hit_count_20 = _pool_hit_count(pool20, winning)
        hit_rate_10 = round(hit_count_10 / 6.0, 4)
        hit_rate_14 = round(hit_count_14 / 6.0, 4)
        hit_rate_20 = round(hit_count_20 / 6.0, 4)
        special_hit = 1 if (special_picked and special_picked[0] == winning_special) else 0
        conn.execute(
            """
            UPDATE prediction_runs
            SET status='REVIEWED', hit_count=?, hit_rate=?,
                hit_count_10=?, hit_rate_10=?,
                hit_count_14=?, hit_rate_14=?,
                hit_count_20=?, hit_rate_20=?,
                special_hit=?, reviewed_at=?
            WHERE id=?
            """,
            (
                hit_count,
                hit_rate,
                hit_count_10,
                hit_rate_10,
                hit_count_14,
                hit_rate_14,
                hit_count_20,
                hit_rate_20,
                special_hit,
                utc_now(),
                run_id,
            ),
        )
        count += 1
    conn.commit()
    return count


def review_latest(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT issue_no FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1").fetchone()
    if not row:
        return 0
    return review_issue(conn, row["issue_no"])


def _fmt_num(n: int) -> str:
    return str(n).zfill(2)


def display_issue(issue_no: object) -> str:
    """Return an issue number with a four-digit year for user-facing output."""
    if not issue_no:
        return ""
    value = str(issue_no)
    head, sep, tail = value.partition("/")
    if sep and head.isdigit() and len(head) <= 2:
        year = int(head)
        return f"{2000 + year if year < 100 else year:04d}{sep}{tail}"
    return value


def get_latest_draw(conn: sqlite3.Connection) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT issue_no, draw_date, numbers_json, special_number FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1"
    ).fetchone()


def get_pending_runs(conn: sqlite3.Connection, limit: int = 12) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT id, issue_no, strategy, created_at FROM prediction_runs WHERE status='PENDING' ORDER BY created_at DESC LIMIT ?",
        (limit,),
    ).fetchall()


def get_review_stats(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    return conn.execute(
        """
        SELECT
          strategy,
          COUNT(*) AS c,
          AVG(hit_count) AS avg_hit,
          AVG(hit_rate) AS avg_rate,
          AVG(hit_count_10) AS avg_hit_10,
          AVG(hit_rate_10) AS avg_rate_10,
          AVG(hit_count_14) AS avg_hit_14,
          AVG(hit_rate_14) AS avg_rate_14,
          AVG(hit_count_20) AS avg_hit_20,
          AVG(hit_rate_20) AS avg_rate_20,
          AVG(COALESCE(special_hit, 0)) AS special_rate,
          AVG(CASE WHEN hit_count >= 1 THEN 1.0 ELSE 0.0 END) AS hit1_rate,
          AVG(CASE WHEN hit_count >= 2 THEN 1.0 ELSE 0.0 END) AS hit2_rate
        FROM prediction_runs
        WHERE status='REVIEWED'
        GROUP BY strategy
        ORDER BY avg_rate DESC
        """
    ).fetchall()


# Random-selection baselines for a 6/49 draw (6 main numbers + 1 special).
RANDOM_MAIN_RATE = 6.0 / 49.0
RANDOM_MAIN_HITS = 6.0 * RANDOM_MAIN_RATE
RANDOM_SPECIAL_RATE = 1.0 / 49.0
SIGNIFICANCE_Z_THRESHOLD = 2.73  # Bonferroni-corrected for 8 strategies at alpha=0.05


def strategy_significance(conn: sqlite3.Connection) -> List[Dict[str, object]]:
    """Compare each reviewed strategy with the random-selection baseline.

    z = (mean hits - expected hits) / sqrt(var / n), approximating each issue as
    6 independent Bernoulli(6/49) draws. Selecting the best of 8 strategies needs
    a Bonferroni-corrected |z| of about 2.73 to call a result significant.
    """
    variance = 6.0 * RANDOM_MAIN_RATE * (1.0 - RANDOM_MAIN_RATE)
    rows = conn.execute(
        """
        SELECT strategy, COUNT(*) AS c, AVG(hit_count) AS avg_hit
        FROM prediction_runs WHERE status='REVIEWED'
        GROUP BY strategy ORDER BY avg_hit DESC
        """
    ).fetchall()
    result: List[Dict[str, object]] = []
    for row in rows:
        count = int(row["c"])
        avg_hit = float(row["avg_hit"] or 0.0)
        se = math.sqrt(variance / count) if count else 0.0
        z = (avg_hit - RANDOM_MAIN_HITS) / se if se else 0.0
        if abs(z) >= SIGNIFICANCE_Z_THRESHOLD:
            verdict = "显著优于随机" if z > 0 else "显著低于随机"
        elif abs(z) >= 2.0:
            verdict = "边缘（可能是噪声）"
        else:
            verdict = "与随机无异"
        result.append(
            {
                "strategy": str(row["strategy"]),
                "count": count,
                "avg_hit": avg_hit,
                "excess": avg_hit - RANDOM_MAIN_HITS,
                "z": z,
                "verdict": verdict,
            }
        )
    return result


# Exact hypergeometric null for main-6 hits of any fixed 6-number pool:
# N=49 total numbers, K=6 chosen numbers, n=6 drawn without replacement.
# Var = n*(K/N)*(1-K/N)*(N-n)/(N-1), smaller than the Bernoulli approximation
# by factor (N-n)/(N-1) = 43/48, so the legacy z is ~5.6% conservative.
LEGACY_HIT_VARIANCE = 6.0 * RANDOM_MAIN_RATE * (1.0 - RANDOM_MAIN_RATE)
NULL_HIT_VARIANCE = LEGACY_HIT_VARIANCE * (43.0 / 48.0)
MC_DEFAULT_RUNS = 10_000
MC_DEFAULT_SEED = 42
MC_CHUNK_SEASONS = 200


def _normal_one_sided_p(z: float) -> float:
    return 0.5 * math.erfc(z / math.sqrt(2.0))


def _normal_two_sided_p(z: float) -> float:
    return math.erfc(abs(z) / math.sqrt(2.0))


def mc_null_diagnostics(
    conn: sqlite3.Connection,
    *,
    runs: int = MC_DEFAULT_RUNS,
    seed: int = MC_DEFAULT_SEED,
) -> Dict[str, object]:
    """Monte Carlo diagnostics under the exact 6/49 hypergeometric null.

    Every fixed 6-number pool has the same null hit distribution,
    Hypergeometric(N=49, K=6, n=6), so one exact-null simulation can serve all
    strategies. Each MC replicate draws one independent null season per strategy
    and returns empirical one-/two-sided p-values, max-T family-wise error rate
    (FWER) p-values with an empirical 95% max-|z| threshold, and Holm-Bonferroni
    adjusted one-sided p-values.

    Uses numpy for exact hypergeometric sampling; falls back to analytic normal
    tails with a Bonferroni threshold when numpy is unavailable.
    """
    rows = conn.execute(
        """
        SELECT strategy, COUNT(*) AS c, AVG(hit_count) AS avg_hit
        FROM prediction_runs
        WHERE status='REVIEWED' AND hit_count IS NOT NULL
        GROUP BY strategy ORDER BY avg_hit DESC
        """
    ).fetchall()
    if not rows:
        return {"strategies": [], "runs": max(100, int(runs)), "seed": int(seed)}

    runs = max(100, int(runs))
    strategies = [str(r["strategy"]) for r in rows]
    counts = [max(1, int(r["c"])) for r in rows]
    avgs = [float(r["avg_hit"] or 0.0) for r in rows]
    z_exact = [
        (avg - RANDOM_MAIN_HITS) / math.sqrt(NULL_HIT_VARIANCE / count)
        for avg, count in zip(avgs, counts)
    ]
    z_legacy = [
        (avg - RANDOM_MAIN_HITS) / math.sqrt(LEGACY_HIT_VARIANCE / count)
        for avg, count in zip(avgs, counts)
    ]
    s_count = len(strategies)
    alpha = 0.05

    try:
        import numpy as np
    except ImportError:
        np = None

    if np is None:
        p_one = [_normal_one_sided_p(z) for z in z_exact]
        p_two = [_normal_two_sided_p(z) for z in z_exact]
        p_fwer = [min(1.0, s_count * p) for p in p_two]
        fwer_threshold = SIGNIFICANCE_Z_THRESHOLD
        engine = "analytic"
    else:
        rng = np.random.default_rng(seed)
        null_z = np.empty((runs, s_count), dtype=np.float64)
        by_count: Dict[int, List[int]] = {}
        for idx, count in enumerate(counts):
            by_count.setdefault(count, []).append(idx)
        for count, idxs in by_count.items():
            se = math.sqrt(NULL_HIT_VARIANCE / count)
            total = runs * len(idxs)
            simulated = np.empty(total, dtype=np.float64)
            produced = 0
            while produced < total:
                chunk = min(MC_CHUNK_SEASONS, total - produced)
                hits = rng.hypergeometric(6, 43, 6, size=(chunk, count))
                simulated[produced : produced + chunk] = (
                    hits.sum(axis=1, dtype=np.int32) / count - RANDOM_MAIN_HITS
                ) / se
                produced += chunk
            for slot, idx in enumerate(idxs):
                null_z[:, idx] = simulated[slot::len(idxs)]
        z_arr = np.asarray(z_exact, dtype=np.float64)
        p_one = [
            float((1 + np.count_nonzero(null_z[:, i] >= z_arr[i])) / (runs + 1))
            for i in range(s_count)
        ]
        p_two = [
            float((1 + np.count_nonzero(np.abs(null_z[:, i]) >= abs(z_arr[i]))) / (runs + 1))
            for i in range(s_count)
        ]
        max_abs_z = np.abs(null_z).max(axis=1)
        p_fwer = [
            float((1 + np.count_nonzero(max_abs_z >= abs(z_exact[i]))) / (runs + 1))
            for i in range(s_count)
        ]
        fwer_threshold = float(np.quantile(max_abs_z, 1.0 - alpha))
        engine = "numpy"

    order = sorted(range(s_count), key=lambda i: p_one[i])
    p_holm = [0.0] * s_count
    running_max = 0.0
    for rank, idx in enumerate(order):
        running_max = max(running_max, min(1.0, (s_count - rank) * p_one[idx]))
        p_holm[idx] = running_max

    items: List[Dict[str, object]] = []
    for i, strategy in enumerate(strategies):
        if p_fwer[i] < alpha and z_exact[i] > 0:
            verdict = "显著优于随机 (MC-FWER)"
        elif p_fwer[i] < alpha and z_exact[i] < 0:
            verdict = "显著低于随机 (MC-FWER)"
        elif p_holm[i] < alpha and z_exact[i] > 0:
            verdict = "显著优于随机 (Holm)"
        else:
            verdict = "与随机无异"
        items.append(
            {
                "strategy": strategy,
                "label": STRATEGY_LABELS.get(strategy, strategy),
                "count": counts[i],
                "avg_hit": avgs[i],
                "excess": avgs[i] - RANDOM_MAIN_HITS,
                "z_exact": z_exact[i],
                "z_legacy": z_legacy[i],
                "p_one_sided": p_one[i],
                "p_two_sided": p_two[i],
                "p_fwer": p_fwer[i],
                "p_holm": p_holm[i],
                "verdict": verdict,
            }
        )
    return {
        "engine": engine,
        "runs": int(runs),
        "seed": int(seed),
        "alpha": alpha,
        "null_mean": RANDOM_MAIN_HITS,
        "null_variance": NULL_HIT_VARIANCE,
        "legacy_variance": LEGACY_HIT_VARIANCE,
        "z_inflation": math.sqrt(LEGACY_HIT_VARIANCE / NULL_HIT_VARIANCE),
        "fwer_z_threshold": fwer_threshold,
        "bonferroni_z_threshold": SIGNIFICANCE_Z_THRESHOLD,
        "strategies": items,
    }


def print_mc_diagnostics(report: Dict[str, object]) -> None:
    items = report.get("strategies") or []
    print("\n精确零假设蒙特卡洛诊断 (6/49 超几何, 非 Bernoulli 近似):")
    if not items:
        print("  (暂无复盘)")
        return
    print(
        f"  零假设均值={float(report['null_mean']):.4f} "
        f"| 精确方差={float(report['null_variance']):.4f} "
        f"| 旧近似方差={float(report['legacy_variance']):.4f} "
        f"| z 修正系数={float(report['z_inflation']):.4f}"
    )
    print(
        f"  引擎={report['engine']} 抽样={report['runs']} 次 seed={report['seed']} "
        f"| alpha={float(report['alpha']):.2f} "
        f"| Max-T 经验门槛 |z|>={float(report['fwer_z_threshold']):.2f} "
        f"(Bonferroni {float(report['bonferroni_z_threshold']):.2f})"
    )
    for item in items:
        print(
            f"  - {item['label']}: 次数={item['count']} 平均命中={float(item['avg_hit']):.3f} "
            f"超额={float(item['excess']):+.3f} "
            f"z_精确={float(item['z_exact']):+.2f} (旧={float(item['z_legacy']):+.2f}) "
            f"p_单侧={float(item['p_one_sided']):.4f} "
            f"p_FWER={float(item['p_fwer']):.4f} "
            f"p_Holm={float(item['p_holm']):.4f} {item['verdict']}"
        )


# Candidate pools and single-ticket bankroll model (HKD, per HK$10 straight bet).
# 4th-7th prizes are HKJC fixed dividends (9,600 / 640 / 320 / 40, ratio 15:2:8);
# 1st-3rd are parimutuel, so the jackpot below is an illustrative reference
# without rollover/Snowball and must not be read as an official expected return.
POOL_SIZES = (6, 10, 14, 20)
DEFAULT_TICKET_STAKE_HKD = 10.0
DEFAULT_JACKPOT_HKD = 8_000_000.0
DEFAULT_SEASON_DRAWS = 260
PRIZE_DIVIDENDS_HKD = {
    (5, 1): 100_000.0,
    (5, 0): 20_000.0,
    (4, 1): 9_600.0,
    (4, 0): 640.0,
    (3, 1): 320.0,
    (3, 0): 40.0,
}


def _pool_null_moments(pool_size: int) -> Tuple[float, float]:
    """Exact mean/variance of main hits for a fixed k-number pool in one 6/49 draw."""
    p = float(pool_size) / 49.0
    return 6.0 * p, 6.0 * p * (1.0 - p) * (43.0 / 48.0)


def _prize_for_hits(main_hits: int, special_hit: bool, jackpot: float) -> float:
    if main_hits >= 6:
        return float(jackpot)
    return PRIZE_DIVIDENDS_HKD.get((main_hits, 1 if special_hit else 0), 0.0)


def _exact_prize_moments(jackpot: float) -> Tuple[float, float]:
    """Exact per-ticket payout mean and variance under the 6/49 + 1 null."""
    denom = math.comb(49, 6)
    mean = 0.0
    second = 0.0
    for main_hits in range(7):
        for special_in_mains in range(2):
            rest = 6 - main_hits - special_in_mains
            if rest < 0 or rest > 42:
                continue
            p_main = math.comb(6, main_hits) * math.comb(1, special_in_mains) * math.comb(42, rest) / denom
            for special_hit in (0, 1):
                if special_in_mains:
                    p_special = 1.0 if special_hit == 0 else 0.0
                else:
                    p_special = 1.0 / 43.0 if special_hit else 42.0 / 43.0
                p = p_main * p_special
                if p <= 0.0:
                    continue
                payout = _prize_for_hits(main_hits, bool(special_hit), jackpot)
                mean += p * payout
                second += p * payout * payout
    return mean, max(0.0, second - mean * mean)


def _pool_tail_probability(pool_size: int, threshold: int) -> float:
    return sum(
        math.comb(pool_size, j) * math.comb(49 - pool_size, 6 - j) / math.comb(49, 6)
        for j in range(threshold, 7)
        if 0 <= 6 - j <= 49 - pool_size
    )


def mc_pool_diagnostics(
    conn: sqlite3.Connection,
    *,
    runs: int = MC_DEFAULT_RUNS,
    seed: int = MC_DEFAULT_SEED,
) -> Dict[str, object]:
    """Monte Carlo + exact hypergeometric diagnostics for 6/10/14/20 candidate pools.

    For a fixed k-number pool, covered main hits follow Hypergeometric(49, k, 6).
    Compares observed coverage (mean, P(>=1/2/3), special hit rate) against both
    the exact null and per-draw MC sampling, and reports exact season-mean z.
    """
    rows = conn.execute(
        """
        SELECT hit_count, hit_count_10, hit_count_14, hit_count_20, special_hit
        FROM prediction_runs
        WHERE status='REVIEWED' AND hit_count IS NOT NULL
          AND hit_count_10 IS NOT NULL AND hit_count_14 IS NOT NULL
          AND hit_count_20 IS NOT NULL
        """
    ).fetchall()
    runs = max(100, int(runs))
    if not rows:
        return {"strategies": [], "pools": [], "runs": runs, "seed": int(seed)}

    try:
        import numpy as np
    except ImportError:
        np = None

    n_obs = len(rows)
    rng = np.random.default_rng(seed) if np is not None else None
    special_obs = sum(int(r["special_hit"] or 0) for r in rows) / n_obs
    special_se = math.sqrt((1.0 / 49.0) * (48.0 / 49.0) / n_obs)
    special_z = (special_obs - 1.0 / 49.0) / special_se

    pools: List[Dict[str, object]] = []
    for k in POOL_SIZES:
        col = "hit_count" if k == 6 else f"hit_count_{k}"
        values = [int(r[col]) for r in rows]
        obs_mean = sum(values) / n_obs
        null_mean, null_var = _pool_null_moments(k)
        se = math.sqrt(null_var / n_obs)
        z = (obs_mean - null_mean) / se
        tails_obs = [sum(1 for v in values if v >= t) / n_obs for t in (1, 2, 3)]
        tails_exact = [_pool_tail_probability(k, t) for t in (1, 2, 3)]
        pmf_exact = [
            math.comb(k, j) * math.comb(49 - k, 6 - j) / math.comb(49, 6)
            for j in range(7)
            if 6 - j <= 49 - k
        ]
        if rng is None:
            mc_mean = null_mean
            mc_sd = math.sqrt(null_var)
            mc_tails = tails_exact
            engine = "analytic"
        else:
            draws = rng.hypergeometric(k, 49 - k, 6, size=runs)
            mc_mean = float(draws.mean())
            mc_sd = float(draws.std())
            mc_tails = [float((draws >= t).mean()) for t in (1, 2, 3)]
            engine = "numpy"
        pools.append(
            {
                "pool_size": k,
                "count": n_obs,
                "obs_mean": obs_mean,
                "null_mean": null_mean,
                "null_var": null_var,
                "mc_mean": mc_mean,
                "mc_sd": mc_sd,
                "z": z,
                "p_one_sided": _normal_one_sided_p(z),
                "tails_obs": tails_obs,
                "tails_exact": tails_exact,
                "tails_mc": mc_tails,
                "pmf_exact": pmf_exact,
                "verdict": "显著偏离随机" if abs(z) >= SIGNIFICANCE_Z_THRESHOLD else "与随机无异",
            }
        )
    return {
        "engine": engine,
        "runs": runs,
        "seed": int(seed),
        "count": n_obs,
        "pools": pools,
        "special": {
            "obs_rate": special_obs,
            "null_rate": 1.0 / 49.0,
            "z": special_z,
            "p_one_sided": _normal_one_sided_p(special_z),
        },
    }


def print_mc_pool_diagnostics(report: Dict[str, object]) -> None:
    pools = report.get("pools") or []
    print("\n候选池覆盖 MC 诊断 (精确超几何零假设):")
    if not pools:
        print("  (暂无复盘)")
        return
    print(
        f"  复盘期数={report['count']} 引擎={report['engine']} "
        f"每档 MC 抽样={report['runs']} 次 seed={report['seed']}"
    )
    for pool in pools:
        obs_tails = pool["tails_obs"]
        exact_tails = pool["tails_exact"]
        print(
            f"  - {pool['pool_size']} 码池: 实测覆盖={float(pool['obs_mean']):.4f} "
            f"精确期望={float(pool['null_mean']):.4f} (MC={float(pool['mc_mean']):.4f}) "
            f"z={float(pool['z']):+.2f} p_单侧={float(pool['p_one_sided']):.4f} "
            f"| >=1/2/3 实测={obs_tails[0]*100:.2f}%/{obs_tails[1]*100:.2f}%/{obs_tails[2]*100:.2f}% "
            f"精确={exact_tails[0]*100:.2f}%/{exact_tails[1]*100:.2f}%/{exact_tails[2]*100:.2f}% "
            f"{pool['verdict']}"
        )
    sp = report["special"]
    print(
        f"  - 特别号: 实测命中率={float(sp['obs_rate'])*100:.2f}% "
        f"精确期望={float(sp['null_rate'])*100:.2f}% "
        f"z={float(sp['z']):+.2f} p_单侧={float(sp['p_one_sided']):.4f}"
    )


def _replay_ticket_payouts(
    conn: sqlite3.Connection,
    *,
    strategy: Optional[str] = None,
    jackpot: float = DEFAULT_JACKPOT_HKD,
) -> Dict[str, object]:
    """Replay actual 6+1 picks against actual draws through the prize table."""
    total = 0.0
    draws = 0
    prizes = 0
    if strategy:
        label = STRATEGY_LABELS.get(strategy, strategy)
        run_rows = conn.execute(
            """
            SELECT r.id, d.numbers_json, d.special_number
            FROM prediction_runs r
            JOIN draws d ON d.issue_no = r.issue_no
            WHERE r.status='REVIEWED' AND r.strategy=? AND r.hit_count IS NOT NULL
              AND d.numbers_json IS NOT NULL AND d.special_number IS NOT NULL
            ORDER BY r.id
            """,
            (strategy,),
        ).fetchall()
        pick_rows = conn.execute(
            """
            SELECT p.run_id, p.pick_type, p.number
            FROM prediction_picks p
            JOIN prediction_runs r ON r.id = p.run_id
            WHERE r.status='REVIEWED' AND r.strategy=? AND r.hit_count IS NOT NULL
            """,
            (strategy,),
        ).fetchall()
        picks_by_run: Dict[int, Dict[str, object]] = {}
        for p in pick_rows:
            item = picks_by_run.setdefault(int(p["run_id"]), {"main": set(), "special": None})
            if p["pick_type"] == "SPECIAL":
                item["special"] = int(p["number"])
            else:
                item["main"].add(int(p["number"]))
        for r in run_rows:
            item = picks_by_run.get(int(r["id"]))
            if not item or len(item["main"]) != 6 or item["special"] is None:
                continue
            winning = set(json.loads(str(r["numbers_json"])))
            main_hits = len(item["main"] & winning)
            total += _prize_for_hits(main_hits, item["special"] == int(r["special_number"]), jackpot)
            if main_hits >= 3:
                prizes += 1
            draws += 1
    else:
        rows = conn.execute(
            "SELECT numbers_json, special_number FROM draws ORDER BY issue_no"
        ).fetchall()
        label = "固定参照票 (主号 1-6, 特别号 7)"
        ticket_main = set(range(1, 7))
        ticket_special = 7
        for r in rows:
            winning = set(json.loads(str(r["numbers_json"])))
            main_hits = len(ticket_main & winning)
            total += _prize_for_hits(main_hits, ticket_special == int(r["special_number"]), jackpot)
            if main_hits >= 3:
                prizes += 1
            draws += 1
    return {"label": label, "draws": draws, "payout": total, "prizes": prizes}


def mc_bankroll_diagnostics(
    conn: sqlite3.Connection,
    *,
    runs: int = MC_DEFAULT_RUNS,
    seed: int = MC_DEFAULT_SEED,
    season_draws: int = DEFAULT_SEASON_DRAWS,
    jackpot: float = DEFAULT_JACKPOT_HKD,
    stake: float = DEFAULT_TICKET_STAKE_HKD,
    strategy: Optional[str] = None,
) -> Dict[str, object]:
    """Monte Carlo bankroll variance diagnostics for one straight 6+1 ticket.

    Simulates independent seasons of `season_draws` draws from the exact 6/49+1
    null, using a multivariate hypergeometric draw for (6 ticket mains, 1 ticket
    special, 42 others) plus the exact 1/43 special-ball condition. Reports ROI
    distribution, loss probability, and a historical replay for comparison.
    Fixed 4th-7th dividends + configurable illustrative jackpot are used;
    parimutuel rollover is not modelled.
    """
    runs = max(100, int(runs))
    season_draws = max(1, int(season_draws))
    stake = float(stake)
    jackpot = float(jackpot)
    mean_payout, var_payout = _exact_prize_moments(jackpot)
    reg_mean, reg_var = _exact_prize_moments(0.0)
    jackpot_mean = mean_payout - reg_mean
    jackpot_var = max(0.0, var_payout - reg_var)
    jackpot_share = jackpot_var / var_payout if var_payout > 0 else 0.0
    roi_mean = mean_payout / stake - 1.0
    roi_sd = math.sqrt(var_payout / season_draws) / stake
    reg_roi_mean = reg_mean / stake - 1.0
    reg_roi_sd = math.sqrt(reg_var / season_draws) / stake
    first_prize_prob = 1.0 / math.comb(49, 6)
    replay = _replay_ticket_payouts(conn, strategy=strategy, jackpot=jackpot)

    try:
        import numpy as np
    except ImportError:
        np = None

    if np is None:
        return {
            "engine": "analytic",
            "runs": runs,
            "seed": int(seed),
            "season_draws": season_draws,
            "stake": stake,
            "jackpot": jackpot,
            "exact_mean_payout": mean_payout,
            "exact_sd_payout": math.sqrt(var_payout),
            "roi_mean": roi_mean,
            "roi_sd": roi_sd,
            "reg_roi_mean": reg_roi_mean,
            "reg_roi_sd": reg_roi_sd,
            "jackpot_mean": jackpot_mean,
            "jackpot_var_share": jackpot_share,
            "first_prize_prob": first_prize_prob,
            "loss_prob": _normal_one_sided_p(-reg_roi_mean / reg_roi_sd) if reg_roi_sd > 0 else 0.0,
            "mc_roi_mean": reg_roi_mean,
            "mc_roi_sd": reg_roi_sd,
            "roi_p05": reg_roi_mean - 1.64485 * reg_roi_sd,
            "roi_p50": reg_roi_mean,
            "roi_p95": reg_roi_mean + 1.64485 * reg_roi_sd,
            "roi_max": 0.0,
            "prize_hit_rate": 0.0,
            "replay": replay,
        }

    rng = np.random.default_rng(seed)
    # Stratified MC: simulate regular tiers (2-7) directly; treat the ultra-rare
    # 1st prize analytically to avoid heavy-tail sampling noise dominating ROI.
    grid = np.array(
        [[_prize_for_hits(m, bool(s), 0.0) for s in (0, 1)] for m in range(7)],
        dtype=np.float64,
    )
    chunk_size = max(1, min(200, 520_000 // season_draws))
    season_rois = np.empty(runs, dtype=np.float64)
    prize_draws = 0
    total_draws = 0
    produced = 0
    while produced < runs:
        chunk = min(chunk_size, runs - produced)
        counts = rng.multivariate_hypergeometric([6, 1, 42], 6, size=(chunk, season_draws))
        main_hits = counts[..., 0]
        special_in_mains = counts[..., 1]
        special_hit = (special_in_mains == 0) & (rng.random((chunk, season_draws)) < 1.0 / 43.0)
        payout = grid[main_hits, special_hit.astype(np.int8)]
        prize_draws += int(np.count_nonzero(payout > 0))
        total_draws += chunk * season_draws
        season_rois[produced : produced + chunk] = (
            payout.sum(axis=1) - stake * season_draws
        ) / (stake * season_draws)
        produced += chunk

    replay_result: Dict[str, object] = dict(replay)
    if replay["draws"] > 0:
        replay_roi = (replay["payout"] - stake * replay["draws"]) / (stake * replay["draws"])
        replay_z = (replay_roi - reg_roi_mean) / (math.sqrt(reg_var / replay["draws"]) / stake)
        replay_runs = min(runs, 2_000)
        replay_seasons = np.empty(replay_runs, dtype=np.float64)
        replay_chunk = max(1, min(200, 520_000 // replay["draws"]))
        produced = 0
        while produced < replay_runs:
            chunk = min(replay_chunk, replay_runs - produced)
            counts = rng.multivariate_hypergeometric([6, 1, 42], 6, size=(chunk, replay["draws"]))
            special_hit = (counts[..., 1] == 0) & (rng.random((chunk, replay["draws"])) < 1.0 / 43.0)
            payout = grid[counts[..., 0], special_hit.astype(np.int8)]
            replay_seasons[produced : produced + chunk] = (
                payout.sum(axis=1) - stake * replay["draws"]
            ) / (stake * replay["draws"])
            produced += chunk
        replay_result.update(
            {
                "roi": replay_roi,
                "z": replay_z,
                "p_one_sided": float((1 + np.count_nonzero(replay_seasons >= replay_roi)) / (replay_runs + 1)),
                "mc_runs": replay_runs,
            }
        )
    return {
        "engine": "numpy",
        "runs": runs,
        "seed": int(seed),
        "season_draws": season_draws,
        "stake": stake,
        "jackpot": jackpot,
        "exact_mean_payout": mean_payout,
        "exact_sd_payout": math.sqrt(var_payout),
        "roi_mean": roi_mean,
        "roi_sd": roi_sd,
        "reg_roi_mean": reg_roi_mean,
        "reg_roi_sd": reg_roi_sd,
        "jackpot_mean": jackpot_mean,
        "jackpot_var_share": jackpot_share,
        "first_prize_prob": first_prize_prob,
        "mc_roi_mean": float(season_rois.mean()),
        "mc_roi_sd": float(season_rois.std()),
        "loss_prob": float((season_rois < 0).mean()),
        "roi_p05": float(np.quantile(season_rois, 0.05)),
        "roi_p50": float(np.quantile(season_rois, 0.50)),
        "roi_p95": float(np.quantile(season_rois, 0.95)),
        "roi_max": float(season_rois.max()),
        "prize_hit_rate": prize_draws / total_draws,
        "replay": replay_result,
    }


def print_mc_bankroll_diagnostics(report: Dict[str, object]) -> None:
    print("\n单注资金方差 MC 诊断 (HK$10 单式 6+1, 固定派彩参考):")
    print(
        f"  每季={report['season_draws']} 期 抽样={report['runs']} 次 seed={report['seed']} "
        f"引擎={report['engine']} | 头奖参考=HK${float(report['jackpot']):,.0f} "
        f"(四至七奖固定 9600/640/320/40; 不含多宝累积)"
    )
    print(
        f"  精确全奖级: 单注期望派彩=HK${float(report['exact_mean_payout']):.4f} "
        f"标准差=HK${float(report['exact_sd_payout']):.2f} "
        f"| 理论 ROI={float(report['roi_mean'])*100:.2f}% "
        f"季节 ROI 标准差={float(report['roi_sd'])*100:.2f}%"
    )
    print(
        f"  头奖分层 (精确): 期望贡献=HK${float(report['jackpot_mean']):.4f}/注 "
        f"占单注方差={float(report['jackpot_var_share'])*100:.2f}% "
        f"| 头奖概率=1/{1.0 / float(report['first_prize_prob']):,.0f} "
        f"每季期望中头奖={float(report['season_draws']) * float(report['first_prize_prob']):.5f} 次"
    )
    print(
        f"  常规奖级 (2-7奖) MC: 理论 ROI={float(report['reg_roi_mean'])*100:.2f}% "
        f"标准差={float(report['reg_roi_sd'])*100:.2f}% "
        f"| MC 均值={float(report['mc_roi_mean'])*100:.2f}% "
        f"标准差={float(report['mc_roi_sd'])*100:.2f}%"
    )
    print(
        f"  MC 分位 P5/P50/P95={float(report['roi_p05'])*100:.1f}%/"
        f"{float(report['roi_p50'])*100:.1f}%/{float(report['roi_p95'])*100:.1f}% "
        f"最大={float(report['roi_max'])*100:.1f}% "
        f"| 亏损概率={float(report['loss_prob'])*100:.2f}% "
        f"中奖注占比={float(report['prize_hit_rate'])*100:.2f}%"
    )
    replay = report.get("replay") or {}
    if replay.get("draws"):
        line = (
            f"  历史回放 [{replay['label']}]: {replay['draws']} 期 "
            f"总派彩=HK${float(replay['payout']):,.0f} "
            f"中奖={replay['prizes']} 次"
        )
        if "roi" in replay:
            line += (
                f" | ROI={float(replay['roi'])*100:.2f}% "
                f"z={float(replay['z']):+.2f} "
                f"p_单侧={float(replay['p_one_sided']):.4f}"
            )
        print(line)


# Bayesian diagnostics: model comparison, hierarchical shrinkage and decision theory.
# All closed-form (math.lgamma / normal conjugacy), no new dependencies, read-only.
BAYES_DEFAULT_PRIOR_ALPHA = 1.0
BAYES_DEFAULT_PRIOR_SD = 0.02  # prior SD of excess main hits per draw, in counts
BAYES_DEFAULT_RISK_AVERSION = 1e-5  # CARA gamma per HKD


def _logistic(log_odds: float) -> float:
    """Numerically stable expit, avoiding overflow for large negative log BF."""
    if log_odds >= 0.0:
        return 1.0 / (1.0 + math.exp(-log_odds))
    e = math.exp(log_odds)
    return e / (1.0 + e)


def _dirichlet_multinomial_log_bf(counts: Sequence[int], alpha: float) -> Dict[str, object]:
    """Log Bayes factor for a biased 49-number Dirichlet model vs uniform.

    Under the biased model p ~ Dirichlet(alpha, ..., alpha), each of the N balls
    is drawn independently from p (Dirichlet-multinomial marginal likelihood);
    under the uniform model p_i = 1/49. The combinatorial factor (6!)^T of
    unordered main-6 draws cancels in the ratio, as does 1 for the special draw.
    """
    alpha = float(alpha)
    if alpha <= 0.0:
        raise ValueError("alpha must be positive")
    categories = 49
    total = sum(counts)
    if total <= 0:
        return {
            "alpha": alpha,
            "total": 0,
            "log_bf": 0.0,
            "posterior_prob_biased": 0.5,
            "posterior_probs": [1.0 / categories] * categories,
            "top_number": 1,
            "top_posterior_prob": 1.0 / categories,
            "bottom_number": 1,
            "bottom_posterior_prob": 1.0 / categories,
        }
    log_ml_biased = (
        math.lgamma(categories * alpha)
        - math.lgamma(categories * alpha + total)
        + sum(math.lgamma(alpha + n) - math.lgamma(alpha) for n in counts)
    )
    log_ml_uniform = -total * math.log(categories)
    log_bf = log_ml_biased - log_ml_uniform
    denom = categories * alpha + total
    posterior = [(alpha + n) / denom for n in counts]
    top = max(range(categories), key=lambda i: posterior[i])
    bottom = min(range(categories), key=lambda i: posterior[i])
    return {
        "alpha": alpha,
        "total": total,
        "log_ml_biased": log_ml_biased,
        "log_ml_uniform": log_ml_uniform,
        "log_bf": log_bf,
        "posterior_prob_biased": _logistic(log_bf),
        "posterior_probs": posterior,
        "top_number": top + 1,
        "top_posterior_prob": posterior[top],
        "bottom_number": bottom + 1,
        "bottom_posterior_prob": posterior[bottom],
    }


def bayes_uniformity_diagnostics(
    conn: sqlite3.Connection,
    *,
    alpha: float = BAYES_DEFAULT_PRIOR_ALPHA,
) -> Dict[str, object]:
    """Compare 'some numbers are biased' against 'all 49 numbers uniform'."""
    rows = conn.execute("SELECT numbers_json, special_number FROM draws").fetchall()
    main_counts = [0] * 49
    special_counts = [0] * 49
    for row in rows:
        for num in json.loads(row["numbers_json"]):
            main_counts[num - 1] += 1
        special_counts[int(row["special_number"]) - 1] += 1
    main = _dirichlet_multinomial_log_bf(main_counts, alpha)
    special = _dirichlet_multinomial_log_bf(special_counts, alpha)
    return {
        "alpha": float(alpha),
        "draws": len(rows),
        "main": main,
        "special": special,
        "verdict": "与均匀假设一致" if main["log_bf"] < 0 and special["log_bf"] < 0 else "存在有偏证据",
    }


def print_bayes_uniformity_diagnostics(report: Dict[str, object]) -> None:
    print("\n贝叶斯均匀性模型比较 (Dirichlet-Multinomial vs 均匀, 等先验):")
    if not report["draws"]:
        print("  (暂无开奖数据)")
        return
    print(
        f"  期数={report['draws']} | 先验浓度 alpha={float(report['alpha']):g} "
        f"| M_biased: p ~ Dirichlet(alpha×49), M_uniform: p_i=1/49 "
        f"(按球独立抽样的 Dirichlet-Multinomial 近似)"
    )
    for label, key in (("主号", "main"), ("特别号", "special")):
        item = report[key]
        log_bf = float(item["log_bf"])
        odds_text = (
            f"均匀优势 {math.exp(min(-log_bf, 700)):.3g}:1"
            if log_bf < 0
            else f"有偏优势 {math.exp(min(log_bf, 700)):.3g}:1"
        )
        print(
            f"  - {label} (N={item['total']}): log BF={log_bf:+.2f} "
            f"({odds_text}) | P(M_biased|D)={float(item['posterior_prob_biased']):.3e}"
        )
        print(
            f"      后验号码概率: 最高 {item['top_number']:02d} 号 "
            f"{float(item['top_posterior_prob'])*100:.3f}% "
            f"| 最低 {item['bottom_number']:02d} 号 "
            f"{float(item['bottom_posterior_prob'])*100:.3f}% "
            f"| 均匀基准 {100.0/49:.3f}%"
        )
    print(f"  结论: {report['verdict']} (后验号码差异仅反映抽样噪声)")


def bayes_strategy_shrinkage(
    conn: sqlite3.Connection,
    *,
    prior_sd: float = BAYES_DEFAULT_PRIOR_SD,
) -> Dict[str, object]:
    """Normal-normal hierarchical shrinkage of each strategy's excess hit rate.

    Prior: excess main hits per draw d ~ N(0, prior_sd^2) ('sceptical prior').
    Likelihood: observed excess ~ N(d, NULL_HIT_VARIANCE / n) using the exact
    hypergeometric null variance. Savage-Dickey gives BF01 = p(d=0|D)/p(d=0),
    quantifying evidence for the null directly.
    """
    prior_sd = float(prior_sd)
    if prior_sd <= 0.0:
        raise ValueError("prior_sd must be positive")
    rows = conn.execute(
        """
        SELECT strategy, COUNT(*) AS c, AVG(hit_count) AS avg_hit
        FROM prediction_runs
        WHERE status='REVIEWED' AND hit_count IS NOT NULL
        GROUP BY strategy ORDER BY avg_hit DESC
        """
    ).fetchall()
    if not rows:
        return {"prior_sd": prior_sd, "strategies": []}

    items: List[Dict[str, object]] = []
    prior_prec = 1.0 / (prior_sd * prior_sd)
    for row in rows:
        count = max(1, int(row["c"]))
        avg_hit = float(row["avg_hit"] or 0.0)
        excess = avg_hit - RANDOM_MAIN_HITS
        se = math.sqrt(NULL_HIT_VARIANCE / count)
        post_var = 1.0 / (prior_prec + 1.0 / (se * se))
        post_sd = math.sqrt(post_var)
        post_mean = excess * post_var / (se * se)
        cri_low = post_mean - 1.9599639845 * post_sd
        cri_high = post_mean + 1.9599639845 * post_sd
        p_positive = _normal_one_sided_p(-post_mean / post_sd) if post_sd > 0 else 0.5
        # Savage-Dickey density ratio: posterior density at 0 / prior density at 0.
        log_bf01 = math.log(prior_sd / post_sd) - 0.5 * post_mean * post_mean / post_var
        bf01 = math.exp(min(log_bf01, 700))
        items.append(
            {
                "strategy": str(row["strategy"]),
                "label": STRATEGY_LABELS.get(str(row["strategy"]), str(row["strategy"])),
                "count": count,
                "avg_hit": avg_hit,
                "excess": excess,
                "se": se,
                "z_exact": excess / se,
                "posterior_mean": post_mean,
                "posterior_sd": post_sd,
                "cri_low": cri_low,
                "cri_high": cri_high,
                "shrinkage": (1.0 - post_mean / excess) if excess else 0.0,
                "p_positive": p_positive,
                "bf01": bf01,
                "verdict": "后验支持有偏" if cri_low > 0 else "后验与零超额相容",
            }
        )
    max_p_positive = max(float(i["p_positive"]) for i in items)
    return {
        "prior_mean": 0.0,
        "prior_sd": prior_sd,
        "strategies": items,
        "max_p_positive": max_p_positive,
        "family_p_positive_bound": min(1.0, len(items) * (1.0 - max_p_positive)),
    }


def print_bayes_strategy_shrinkage(report: Dict[str, object]) -> None:
    items = report.get("strategies") or []
    print("\n贝叶斯策略超额命中收缩 (怀疑先验 N(0, sd^2), 精确超几何似然):")
    if not items:
        print("  (暂无复盘)")
        return
    print(
        f"  先验: 超额命中/期 ~ N(0, {float(report['prior_sd']):.3f}^2) "
        f"| 95% 可信区间包含 0 即与随机无异 | BF01>1 支持零假设"
    )
    for item in items:
        print(
            f"  - {item['label']}: 观测超额={float(item['excess']):+.4f} "
            f"后验均值={float(item['posterior_mean']):+.4f} "
            f"95% CrI=[{float(item['cri_low']):+.4f}, {float(item['cri_high']):+.4f}] "
            f"P(超额>0)={float(item['p_positive']):.4f} "
            f"BF01={float(item['bf01']):.2f} {item['verdict']}"
        )
    print(
        f"  族层面: 最强 P(超额>0)={float(report['max_p_positive']):.4f} "
        f"| Bonferroni 上界={float(report['family_p_positive_bound']):.4f} "
        f"({len(items)} 个策略同时考察)"
    )


def bayes_decision_diagnostics(
    conn: sqlite3.Connection,
    *,
    jackpot: float = DEFAULT_JACKPOT_HKD,
    stake: float = DEFAULT_TICKET_STAKE_HKD,
    risk_aversion: float = BAYES_DEFAULT_RISK_AVERSION,
    strategy: Optional[str] = None,
) -> Dict[str, object]:
    """CARA expected-utility decision on how many straight 6+1 tickets to buy.

    U(w) = -exp(-gamma * w); for independent tickets the certainty equivalent of
    T stakes is CE(T) = T * (mu - gamma * sigma^2 / 2), where mu and sigma^2 are
    the exact per-ticket net-payout moments. The optimum is T*=0 whenever
    mu - gamma*sigma^2/2 <= 0, and for gamma >= 0 this holds whenever mu < 0.
    """
    jackpot = float(jackpot)
    stake = float(stake)
    risk_aversion = float(risk_aversion)
    if stake <= 0.0:
        raise ValueError("stake must be positive")
    if risk_aversion < 0.0:
        raise ValueError("risk_aversion must be non-negative")
    mean_payout, var_payout = _exact_prize_moments(jackpot)
    mu = mean_payout - stake
    # Matches _prize_for_hits: the reference jackpot is paid on 6 main hits.
    first_prize_prob = 1.0 / math.comb(49, 6)
    ce_by_gamma = {
        f"{g:g}": mu - g * var_payout / 2.0
        for g in (0.0, risk_aversion, 10.0 * risk_aversion)
    }
    # E[payout] is linear in the reference jackpot; solve for risk-neutral break-even.
    break_even_jackpot = max(0.0, jackpot + (stake - mean_payout) / first_prize_prob)
    replay = _replay_ticket_payouts(conn, strategy=strategy, jackpot=jackpot)
    replay_net = (float(replay["payout"]) - stake * replay["draws"]) if replay["draws"] else 0.0
    return {
        "jackpot": jackpot,
        "stake": stake,
        "risk_aversion": risk_aversion,
        "mean_payout": mean_payout,
        "sd_payout": math.sqrt(var_payout),
        "net_mean": mu,
        "first_prize_prob": first_prize_prob,
        "ce_by_gamma": ce_by_gamma,
        "optimal_tickets": 0 if mu - risk_aversion * var_payout / 2.0 <= 0 else 1,
        "break_even_jackpot": break_even_jackpot,
        "replay": replay,
        "replay_net": replay_net,
        "verdict": "期望效用最优为不投注 (0 注)" if mu < 0 else "存在正期望 (仅参考头奖设定)",
    }


def print_bayes_decision_diagnostics(report: Dict[str, object]) -> None:
    print("\n贝叶斯决策论效用分析 (CARA U(w)=-exp(-gamma*w), 单式 6+1):")
    print(
        f"  每注本金=HK${float(report['stake']):.2f} | 参考头奖=HK${float(report['jackpot']):,.0f} "
        f"(不含多宝累积) | 风险厌恶 gamma={float(report['risk_aversion']):g}/HKD"
    )
    print(
        f"  精确净收益均值=HK${float(report['net_mean']):+.4f}/注 "
        f"| 派彩标准差=HK${float(report['sd_payout']):,.2f} "
        f"| 头奖概率=1/{1.0/float(report['first_prize_prob']):,.0f}"
    )
    ce_text = " | ".join(
        f"gamma={g}: CE={v:+.4f}"
        for g, v in report["ce_by_gamma"].items()
    )
    print(f"  确定性等价 (每注): {ce_text}")
    print(
        f"  风险中性盈亏平衡头奖≈HK${float(report['break_even_jackpot']):,.0f} "
        f"| 最优投注数={report['optimal_tickets']} -> {report['verdict']}"
    )
    replay = report.get("replay") or {}
    if replay.get("draws"):
        print(
            f"  历史回放 [{replay['label']}]: {replay['draws']} 期 "
            f"净收益=HK${float(report['replay_net']):+,.0f}"
        )


ENSEMBLE_MEMBER_IDS = (
    "balanced_v1",
    "hot_v1",
    "cold_rebound_v1",
    "momentum_v1",
    "pattern_mined_v1",
)


def ensemble_integration_diagnostics(conn: sqlite3.Connection) -> List[Dict[str, object]]:
    """Paired test: does each combination strategy beat the mean of its members?

    For every reviewed issue, compare the ensemble's hit_count against the mean
    hit_count of its member experts on that same issue. A paired test removes the
    shared per-issue difficulty, so it is far more sensitive than comparing raw
    hit rates. This is a retrospective diagnostic on existing results, not a
    parameter search: it never selects weights from the same data it scores.
    """
    placeholders = ",".join("?" for _ in ENSEMBLE_MEMBER_IDS)
    rows = conn.execute(
        f"""
        SELECT issue_no, strategy, hit_count
        FROM prediction_runs
        WHERE status='REVIEWED' AND strategy IN (
            {placeholders}, 'ensemble_v2', 'ensemble_v3', '{ADAPTIVE_STRATEGY_ID}'
        )
        ORDER BY issue_no
        """,
        list(ENSEMBLE_MEMBER_IDS),
    ).fetchall()
    by_issue: Dict[str, Dict[str, float]] = {}
    for row in rows:
        by_issue.setdefault(str(row["issue_no"]), {})[str(row["strategy"])] = float(row["hit_count"])

    ensembles = ("ensemble_v2", "ensemble_v3", ADAPTIVE_STRATEGY_ID)
    result: List[Dict[str, object]] = []
    for ens in ensembles:
        diffs: List[float] = []
        for issue, scores in by_issue.items():
            if ens not in scores:
                continue
            members = [scores[s] for s in ENSEMBLE_MEMBER_IDS if s in scores]
            if len(members) < len(ENSEMBLE_MEMBER_IDS):
                continue
            diffs.append(scores[ens] - sum(members) / len(members))
        n = len(diffs)
        if n < 2:
            continue
        mean_diff = sum(diffs) / n
        var = sum((d - mean_diff) ** 2 for d in diffs) / (n - 1)
        se = math.sqrt(var / n)
        # Zero variance with a nonzero mean is a deterministic gain/loss.
        z = mean_diff / se if se else (math.copysign(1e9, mean_diff) if mean_diff else 0.0)
        if abs(z) >= SIGNIFICANCE_Z_THRESHOLD:
            verdict = "集成增益显著" if z > 0 else "显著劣于成员均值"
        elif abs(z) >= 2.0:
            verdict = "边缘（可能是噪声）"
        else:
            verdict = "与成员均值无异"
        result.append(
            {
                "strategy": ens,
                "label": STRATEGY_LABELS.get(ens, ens),
                "count": n,
                "gain": mean_diff / 6.0,
                "z": z,
                "verdict": verdict,
            }
        )
    return result


def meta_ensemble_diagnostics(conn: sqlite3.Connection) -> Dict[str, object]:
    """Paired test of the adaptive meta-ensemble: does the 6th expert help?

    ensemble_v3 adds coherence_adaptive_v3 as a 6th voter to the 5-expert
    ensemble_v2. For each reviewed issue where both were scored, compare their
    hit_count. A paired test removes per-issue difficulty. Also compares the
    adaptive expert against the mean of its 4 base experts. Read-only on real
    review history; the full TRAIN/OOS run lives in analyze_meta.py.
    """
    rows = conn.execute(
        f"""
        SELECT issue_no, strategy, hit_count
        FROM prediction_runs
        WHERE status='REVIEWED' AND strategy IN (
            'ensemble_v2', '{ADAPTIVE_ENSEMBLE_STRATEGY_ID}', '{ADAPTIVE_STRATEGY_ID}',
            {",".join("?" for _ in ADAPTIVE_EXPERT_IDS)}
        )
        ORDER BY issue_no
        """,
        list(ADAPTIVE_EXPERT_IDS),
    ).fetchall()
    by_issue: Dict[str, Dict[str, float]] = {}
    for row in rows:
        by_issue.setdefault(str(row["issue_no"]), {})[str(row["strategy"])] = float(row["hit_count"])

    def pair_stats(pairs: List[Tuple[float, float]]) -> Dict[str, float]:
        diffs = [alt - ref for ref, alt in pairs]
        n = len(diffs)
        mean = sum(diffs) / n
        var = sum((d - mean) ** 2 for d in diffs) / (n - 1) if n > 1 else 0.0
        se = math.sqrt(var / n)
        # Zero variance with a nonzero mean is a deterministic gain/loss.
        z = mean / se if se else (math.copysign(1e9, mean) if mean else 0.0)
        return {"n": n, "gain": mean / 6.0, "z": z}

    # v3 vs v2
    v3_pairs = [
        (s["ensemble_v2"], s[ADAPTIVE_ENSEMBLE_STRATEGY_ID])
        for s in by_issue.values()
        if "ensemble_v2" in s and ADAPTIVE_ENSEMBLE_STRATEGY_ID in s
    ]
    if not v3_pairs:
        return {}
    v3_stats = pair_stats(v3_pairs)

    # adaptive expert vs mean of its 4 base experts
    ad_pairs = [
        (sum(s[e] for e in ADAPTIVE_EXPERT_IDS) / len(ADAPTIVE_EXPERT_IDS), s[ADAPTIVE_STRATEGY_ID])
        for s in by_issue.values()
        if ADAPTIVE_STRATEGY_ID in s and all(e in s for e in ADAPTIVE_EXPERT_IDS)
    ]
    ad_stats = pair_stats(ad_pairs) if ad_pairs else {"n": 0, "gain": 0.0, "z": 0.0}

    def verdict(st: Dict[str, float]) -> str:
        if st["n"] < 2:
            return "样本不足"
        if st["gain"] > 0 and st["z"] >= SIGNIFICANCE_Z_THRESHOLD:
            return "增益显著"
        if st["gain"] < 0 and st["z"] <= -SIGNIFICANCE_Z_THRESHOLD:
            return "显著劣于参照"
        if abs(st["z"]) >= 2.0:
            return "边缘（可能是噪声）"
        return "与参照无异"

    return {
        "v3_vs_v2": v3_stats,
        "v3_verdict": verdict(v3_stats),
        "adaptive_vs_base": ad_stats,
        "adaptive_verdict": verdict(ad_stats),
        "verdict": "无样本外证据支持改动，维持当前元集成结构",
    }


def coherence_structure_diagnostics(conn: sqlite3.Connection) -> Dict[str, object]:
    """Descriptive snapshot of the adaptive ensemble's coherence weights.

    Reconstructs each expert's rank map from that issue's stored MAIN picks and
    computes the coherence weights exactly as generate_adaptive_strategy does.
    This is a no-look-ahead, read-only snapshot: it uses the picks saved FOR each
    issue (which contain no information about that issue's draw). It reports WHO
    the current conformist rule rewards; the out-of-sample direction/coefficient
    tests live in analyze_coherence.py.
    """
    placeholders = ",".join("?" for _ in ADAPTIVE_EXPERT_IDS)
    rows = conn.execute(
        f"""
        SELECT r.issue_no, r.strategy, p.number, p.rank
        FROM prediction_runs r
        JOIN prediction_picks p ON p.run_id = r.id AND p.pick_type='MAIN'
        WHERE r.status='REVIEWED' AND r.strategy IN ({placeholders})
        ORDER BY r.issue_no
        """,
        list(ADAPTIVE_EXPERT_IDS),
    ).fetchall()
    by_issue: Dict[str, Dict[str, Dict[int, float]]] = {}
    for row in rows:
        issue = str(row["issue_no"])
        strategy = str(row["strategy"])
        rmap = by_issue.setdefault(issue, {}).setdefault(strategy, {})
        rmap[int(row["number"])] = 1.0 - (int(row["rank"]) - 1) / 6.0

    weight_sums = {strategy: 0.0 for strategy in ADAPTIVE_EXPERT_IDS}
    issues_used = 0
    for maps in by_issue.values():
        if len(maps) < len(ADAPTIVE_EXPERT_IDS):
            continue
        full = {
            strategy: {n: maps[strategy].get(n, 0.0) for n in ALL_NUMBERS}
            for strategy in ADAPTIVE_EXPERT_IDS
        }
        weights = _adaptive_coherence_weights(full)
        for strategy in ADAPTIVE_EXPERT_IDS:
            weight_sums[strategy] += weights[strategy]
        issues_used += 1

    if issues_used == 0:
        return {}
    avg = {strategy: weight_sums[strategy] / issues_used for strategy in ADAPTIVE_EXPERT_IDS}
    top = max(avg, key=avg.get)
    return {
        "issues": issues_used,
        "weights": avg,
        "top_strategy": top,
        "direction": "conformist",
        "verdict": "无样本外证据支持改动，维持当前结构",
    }


def cold_rebound_diagnostics(conn: sqlite3.Connection, *, limit: int = 0) -> Dict[str, object]:
    """Test cold_rebound's core assumption: do winning numbers run cold?

    For each issue t, omission is computed from the 80 draws strictly before t
    (no look-ahead). Winning numbers are ranked 0=coldest .. 48=hottest by that
    omission. Under the null (random draw) the mean rank is 24. A negative z
    (winners colder than random) would support the rebound hypothesis. This is a
    read-only diagnostic on draw data; the full config grid lives in
    analyze_cold.py.
    """
    rows = conn.execute(
        "SELECT numbers_json FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall()
    main = [json.loads(r["numbers_json"]) for r in rows]
    if limit > 0:
        main = main[-limit:]
    if len(main) < 120:
        return {}

    ranks: List[float] = []
    for t in range(80, len(main)):
        history = main[t - 80:t]  # 80 draws strictly before t
        om = _omission_map(history)
        ranked = sorted(om.items(), key=lambda x: x[1], reverse=True)
        win_set = set(main[t])
        win_ranks = [rank for rank, (num, _) in enumerate(ranked) if num in win_set]
        if win_ranks:
            ranks.append(sum(win_ranks) / len(win_ranks))
    if not ranks:
        return {}
    mean_rank = sum(ranks) / len(ranks)
    se = math.sqrt((48.0 ** 2 / 12.0) / len(ranks))
    z = (mean_rank - 24.0) / se
    if z <= -SIGNIFICANCE_Z_THRESHOLD:
        verdict = "冷号回补信号显著"
    elif z >= SIGNIFICANCE_Z_THRESHOLD:
        verdict = "中奖号反而偏热"
    elif abs(z) >= 2.0:
        verdict = "边缘（可能是噪声）"
    else:
        verdict = "冷度与随机无异"
    return {"issues": len(ranks), "mean_rank": mean_rank, "null_rank": 24.0, "z": z, "verdict": verdict}


def momentum_diagnostics(conn: sqlite3.Connection, *, limit: int = 0) -> Dict[str, object]:
    """Test momentum_v1's core assumption: do winning numbers run hot?

    For each issue t, momentum is computed from the 80 draws strictly before t
    (no look-ahead). Winning numbers are ranked 0=hottest .. 48=coldest by that
    momentum. Under the null (random draw) the mean rank is 24. A negative z
    (winners hotter than random) would support the momentum/hot-hand hypothesis.
    This is the mirror image of cold_rebound_diagnostics. Read-only diagnostic on
    draw data; the full config grid lives in analyze_momentum.py.
    """
    rows = conn.execute(
        "SELECT numbers_json FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall()
    main = [json.loads(r["numbers_json"]) for r in rows]
    if limit > 0:
        main = main[-limit:]
    if len(main) < 120:
        return {}

    ranks: List[float] = []
    for t in range(80, len(main)):
        history = main[t - 80:t]  # 80 draws strictly before t
        mom = _momentum_map(history)
        ranked = sorted(mom.items(), key=lambda x: x[1], reverse=True)
        win_set = set(main[t])
        win_ranks = [rank for rank, (num, _) in enumerate(ranked) if num in win_set]
        if win_ranks:
            ranks.append(sum(win_ranks) / len(win_ranks))
    if not ranks:
        return {}
    mean_rank = sum(ranks) / len(ranks)
    se = math.sqrt((48.0 ** 2 / 12.0) / len(ranks))
    z = (mean_rank - 24.0) / se
    if z <= -SIGNIFICANCE_Z_THRESHOLD:
        verdict = "近期动量信号显著"
    elif z >= SIGNIFICANCE_Z_THRESHOLD:
        verdict = "中奖号反而偏冷"
    elif abs(z) >= 2.0:
        verdict = "边缘（可能是噪声）"
    else:
        verdict = "热度与随机无异"
    return {"issues": len(ranks), "mean_rank": mean_rank, "null_rank": 24.0, "z": z, "verdict": verdict}


def hot_diagnostics(conn: sqlite3.Connection, *, limit: int = 0) -> Dict[str, object]:
    """Test hot_v1's core assumption: do winning numbers run hot?

    For each issue t, flat within-window frequency is computed from the 80 draws
    strictly before t (no look-ahead). Winning numbers are ranked 0=hottest ..
    48=coldest by that frequency. Under the null (random draw) the mean rank is
    24. A negative z (winners hotter than random) would support the hot-number
    hypothesis. Read-only diagnostic on draw data; full config grid lives in
    analyze_hot.py. Distinct from momentum_diagnostics (time-decayed weights).
    """
    rows = conn.execute(
        "SELECT numbers_json FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall()
    main = [json.loads(r["numbers_json"]) for r in rows]
    if limit > 0:
        main = main[-limit:]
    if len(main) < 120:
        return {}

    ranks: List[float] = []
    for t in range(80, len(main)):
        history = main[t - 80:t]  # 80 draws strictly before t
        freq = _freq_map(history)
        ranked = sorted(freq.items(), key=lambda x: x[1], reverse=True)
        win_set = set(main[t])
        win_ranks = [rank for rank, (num, _) in enumerate(ranked) if num in win_set]
        if win_ranks:
            ranks.append(sum(win_ranks) / len(win_ranks))
    if not ranks:
        return {}
    mean_rank = sum(ranks) / len(ranks)
    se = math.sqrt((48.0 ** 2 / 12.0) / len(ranks))
    z = (mean_rank - 24.0) / se
    if z <= -SIGNIFICANCE_Z_THRESHOLD:
        verdict = "热号信号显著"
    elif z >= SIGNIFICANCE_Z_THRESHOLD:
        verdict = "中奖号反而偏冷"
    elif abs(z) >= 2.0:
        verdict = "边缘（可能是噪声）"
    else:
        verdict = "热度与随机无异"
    return {"issues": len(ranks), "mean_rank": mean_rank, "null_rank": 24.0, "z": z, "verdict": verdict}


# Vote aggregation rules compared by vote_aggregation_diagnostics / analyze_vote.py.
# borda_full is the current live rule (see _rank_vote_score); all others are
# equal-member-weight alternatives that only change how a rank becomes a vote.
VOTE_RULE_LABELS = {
    "borda_full": "Borda 全排名（当前）",
    "top10": "Top10 截断",
    "top15": "Top15 截断",
    "top20": "Top20 截断",
    "reciprocal": "排名倒数",
    "mean_score": "分数均值",
}
_VOTE_MEMBER_CONFIGS: Tuple[Dict[str, float], ...] = (
    {"window": 80.0, "w_freq": 0.8, "w_omit": 0.0, "w_mom": 0.2},
    {"window": 80.0, "w_freq": 0.0, "w_omit": 0.7, "w_mom": 0.3},
    {"window": 80.0, "w_freq": 0.1, "w_omit": 0.0, "w_mom": 0.9},
    {"window": 80.0, "w_freq": 0.4, "w_omit": 0.3, "w_mom": 0.2, "w_pair": 0.05, "w_zone": 0.05},
    _default_mined_config(),
)


def _vote_score_by_rule(score_maps: Sequence[Dict[int, float]], rule: str) -> Dict[int, float]:
    """Aggregate equal-weight member score maps into votes under `rule`.

    This is a diagnostic helper only — the live ensemble still uses
    _rank_vote_score (borda_full). It exists so diagnostics and analyze_vote.py
    share one definition of each candidate rule.
    """
    votes = {n: 0.0 for n in ALL_NUMBERS}
    for scores in score_maps:
        if rule == "mean_score":
            norm = _normalize(scores)
            for n in ALL_NUMBERS:
                votes[n] += norm[n]
            continue
        ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
        for rank, (n, _) in enumerate(ranked):
            if rule == "borda_full":
                votes[n] += float(49 - rank)
            elif rule.startswith("top"):
                k = int(rule[3:])
                if rank < k:
                    votes[n] += float(k - rank)
            elif rule == "reciprocal":
                votes[n] += 1.0 / (1.0 + rank)
    return _normalize(votes)


def vote_aggregation_diagnostics(conn: sqlite3.Connection, *, limit: int = 700) -> List[Dict[str, object]]:
    """Paired test: do alternative vote-aggregation rules beat Borda full-rank?

    For each issue t (no look-ahead), the five equal-weight member score maps
    are rebuilt from the 80 draws strictly before t, then each rule aggregates
    them into a 6-number pool. A paired test compares each alternative's hits
    against the current Borda rule on the same issue. The full TRAIN/OOS search
    lives in analyze_vote.py; this is a read-only snapshot on draw data.
    """
    rows = conn.execute(
        "SELECT numbers_json FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall()
    main = [json.loads(r["numbers_json"]) for r in rows]
    if len(main) < 120:
        return []
    start = max(80, len(main) - limit) if limit > 0 else 80
    rules = tuple(VOTE_RULE_LABELS)
    pairs: Dict[str, List[Tuple[int, int]]] = {r: [] for r in rules}
    for t in range(start, len(main)):
        history = [main[j] for j in range(t - 1, -1, -1)]
        score_maps = [_apply_weight_config(history, cfg, "vote")[3] for cfg in _VOTE_MEMBER_CONFIGS]
        cur_picks = {n for n, _, _, _ in _pick_top_six(_vote_score_by_rule(score_maps, "borda_full"), "vote")}
        cur_hit = len(cur_picks & set(main[t]))
        for r in rules:
            voted = _vote_score_by_rule(score_maps, r)
            alt_picks = {n for n, _, _, _ in _pick_top_six(voted, "vote")}
            pairs[r].append((cur_hit, len(alt_picks & set(main[t]))))

    result: List[Dict[str, object]] = []
    for r in rules:
        if r == "borda_full":
            continue
        diffs = [alt - cur for cur, alt in pairs[r]]
        n = len(diffs)
        if n < 2:
            continue
        mean = sum(diffs) / n
        var = sum((x - mean) ** 2 for x in diffs) / (n - 1)
        se = math.sqrt(var / n)
        z = mean / se if se else 0.0
        gain = mean / 6.0
        if z >= SIGNIFICANCE_Z_THRESHOLD and gain > 0:
            verdict = "显著优于当前"
        elif z <= -SIGNIFICANCE_Z_THRESHOLD:
            verdict = "显著劣于当前"
        elif abs(z) >= 2.0:
            verdict = "边缘（可能是噪声）"
        else:
            verdict = "与当前无异"
        result.append(
            {
                "rule": r,
                "label": VOTE_RULE_LABELS[r],
                "n": n,
                "gain": gain,
                "z": z,
                "verdict": verdict,
            }
        )
    return result


def get_recent_reviews(conn: sqlite3.Connection, limit: int = 20) -> List[sqlite3.Row]:
    return conn.execute(
        """
        SELECT issue_no, strategy, hit_count, hit_rate, COALESCE(special_hit, 0) AS special_hit, reviewed_at
        FROM prediction_runs
        WHERE status='REVIEWED'
        ORDER BY reviewed_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()


def get_draw_issues_desc(conn: sqlite3.Connection, limit: int = 300) -> List[str]:
    rows = conn.execute(
        "SELECT issue_no FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [str(r["issue_no"]) for r in rows]


def get_reviewed_runs_for_issue(conn: sqlite3.Connection, issue_no: str) -> List[sqlite3.Row]:
    return conn.execute(
        """
        SELECT
          id, issue_no, strategy,
          hit_count, hit_rate,
          hit_count_10, hit_rate_10,
          hit_count_14, hit_rate_14,
          hit_count_20, hit_rate_20,
          COALESCE(special_hit, 0) AS special_hit
        FROM prediction_runs
        WHERE issue_no = ? AND status = 'REVIEWED'
        ORDER BY strategy ASC
        """,
        (issue_no,),
    ).fetchall()


def get_picks_for_run(conn: sqlite3.Connection, run_id: int) -> Tuple[List[int], Optional[int]]:
    picks = conn.execute(
        "SELECT pick_type, number FROM prediction_picks WHERE run_id = ? ORDER BY rank ASC",
        (run_id,),
    ).fetchall()
    mains = [p["number"] for p in picks if p["pick_type"] in (None, "MAIN")]
    specials = [p["number"] for p in picks if p["pick_type"] == "SPECIAL"]
    return mains, (specials[0] if specials else None)


def backfill_missing_special_picks(conn: sqlite3.Connection) -> int:
    runs = conn.execute(
        """
        SELECT id, issue_no, strategy
        FROM prediction_runs
        WHERE status='PENDING'
        """
    ).fetchall()
    patched = 0
    history_cache: Dict[str, List[List[int]]] = {}
    mined_cache: Dict[str, Dict[str, float]] = {}
    for run in runs:
        run_id = int(run["id"])
        issue_no = str(run["issue_no"])
        existing_special = conn.execute(
            "SELECT 1 FROM prediction_picks WHERE run_id = ? AND pick_type = 'SPECIAL' LIMIT 1",
            (run_id,),
        ).fetchone()
        if existing_special:
            continue

        if issue_no not in history_cache:
            rows = load_draw_rows_before_issue(conn, issue_no)
            history_cache[issue_no] = [json.loads(r["numbers_json"]) for r in rows[-200:]]
        draws = history_cache[issue_no]
        if len(draws) < 20:
            continue

        mains = conn.execute(
            "SELECT number FROM prediction_picks WHERE run_id = ? AND (pick_type = 'MAIN' OR pick_type IS NULL)",
            (run_id,),
        ).fetchall()
        main_set = {int(r["number"]) for r in mains}
        strategy_name = str(run["strategy"])
        if strategy_name == "pattern_mined_v1":
            if issue_no not in mined_cache:
                mined_cache[issue_no] = mine_pattern_config_from_rows(load_draw_rows_before_issue(conn, issue_no))
            cfg = mined_cache[issue_no]
        else:
            cfg = None
        _, special_number, special_score, _ = generate_strategy(draws, strategy_name, mined_config=cfg)

        if special_number in main_set:
            for n in ALL_NUMBERS:
                if n not in main_set:
                    special_number = n
                    break

        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO prediction_picks(run_id, pick_type, number, rank, score, reason)
            VALUES (?, 'SPECIAL', ?, 1, ?, '特别号补齐')
            """,
            (run_id, special_number, float(special_score)),
        )
        if cursor.rowcount > 0:
            patched += 1

    if patched > 0:
        conn.commit()
    return patched


def print_recommendation_sheet(conn: sqlite3.Connection, limit: int = 8) -> None:
    rows = get_pending_runs(conn, limit=limit)
    print("\n6/10/14/20 推荐单:")
    if not rows:
        print("  (空)")
        return

    for r in rows:
        mains, special = get_picks_for_run(conn, int(r["id"]))
        pool6 = [int(n) for n in mains]
        pool10 = [int(n) for n in (get_pool_numbers_for_run(conn, int(r["id"]), 10) or pool6)]
        pool14 = [int(n) for n in (get_pool_numbers_for_run(conn, int(r["id"]), 14) or pool6)]
        pool20 = [int(n) for n in (get_pool_numbers_for_run(conn, int(r["id"]), 20) or pool6)]
        strategy_name = STRATEGY_LABELS.get(r["strategy"], r["strategy"])
        special_text = _fmt_num(special) if special is not None else "--"
        p6 = " ".join(_fmt_num(n) for n in pool6)
        p10 = " ".join(_fmt_num(n) for n in pool10)
        p14 = " ".join(_fmt_num(n) for n in pool14)
        p20 = " ".join(_fmt_num(n) for n in pool20)
        print(f"  [{display_issue(r['issue_no'])}] {strategy_name}")
        print(f"    6号池 : {p6} | 特别号: {special_text}")
        print(f"    10号池: {p10} | 特别号: {special_text}")
        print(f"    14号池: {p14} | 特别号: {special_text}")
        print(f"    20号池: {p20} | 特别号: {special_text}")


def print_dashboard(conn: sqlite3.Connection) -> None:
    latest = get_latest_draw(conn)
    if latest:
        nums = " ".join(_fmt_num(n) for n in json.loads(latest["numbers_json"]))
        print(f"最新开奖: {display_issue(latest['issue_no'])} {latest['draw_date']} | 主号: {nums} | 特别号: {_fmt_num(int(latest['special_number']))}")
    else:
        print("暂无开奖数据。")

    sync_state = get_sync_state(conn)
    if sync_state.get("last_sync_at"):
        print(
            f"最近同步: {sync_state['last_sync_at']} | 源: {sync_state.get('last_sync_source', '--')} "
            f"| 最新期: {display_issue(sync_state.get('last_sync_issue', '--'))}"
        )
    if sync_state.get("last_check_at"):
        print(f"最近检查: {sync_state['last_check_at']} | 源: {sync_state.get('last_check_source', '--')}")

    print_recommendation_sheet(conn, limit=8)

    print("\n策略平均主号命中率（命中数/6）:")
    print(
        f"  随机基准: 命中率6={RANDOM_MAIN_RATE * 100:.2f}% ({RANDOM_MAIN_HITS:.4f} 个/期) "
        f"| 特别号={RANDOM_SPECIAL_RATE * 100:.2f}% | N号池=N/49"
    )
    stats = get_review_stats(conn)
    if not stats:
        print("  (暂无复盘)")
    for s in stats:
        strategy_name = STRATEGY_LABELS.get(s["strategy"], s["strategy"])
        print(
            f"  - {strategy_name}: 次数={s['c']} 平均命中={s['avg_hit']:.2f} "
            f"命中率6={s['avg_rate'] * 100:.2f}% 10={float(s['avg_rate_10'] or 0) * 100:.2f}% "
            f"14={float(s['avg_rate_14'] or 0) * 100:.2f}% 20={float(s['avg_rate_20'] or 0) * 100:.2f}% "
            f"特别号命中率={s['special_rate'] * 100:.2f}% 至少中1个={s['hit1_rate'] * 100:.2f}% 至少中2个={s['hit2_rate'] * 100:.2f}%"
        )
    print("\n相对随机基准的显著性检验 (8 策略需 |z| >= 2.73):")
    for sig in strategy_significance(conn):
        label = STRATEGY_LABELS.get(str(sig["strategy"]), str(sig["strategy"]))
        print(
            f"  - {label}: 命中={float(sig['avg_hit']):.3f} "
            f"超额={float(sig['excess']):+.3f} z={float(sig['z']):+.2f} {sig['verdict']}"
        )

    diag = mining_diagnostics(conn)
    print(f"\n规律挖掘诊断 (walk-forward 选参验证, 需 z >= {MINED_SELECTION_Z:g}):")
    if not diag:
        print("  暂无挖掘记录")
    else:
        print(
            f"  折数={diag.get('folds', 0)} 候选={diag.get('candidates', '--')} "
            f"评估期数={diag.get('eval_issues', '--')} "
            f"| 选中命中率={float(diag.get('final_rate', 0) or 0) * 100:.2f}% "
            f"默认={float(diag.get('baseline_rate', 0) or 0) * 100:.2f}%"
        )
        print(
            f"  样本外平均增益={float(diag.get('mean_oos_gain', 0) or 0):+.4f} "
            f"z={float(diag.get('z', 0) or 0):+.2f} | {diag.get('verdict', '--')}"
        )

    ens_diag = ensemble_integration_diagnostics(conn)
    print(f"\n组合策略集成增益诊断 (配对检验, 需 |z| >= {SIGNIFICANCE_Z_THRESHOLD:g}):")
    if not ens_diag:
        print("  暂无组合策略复盘数据")
    else:
        for d in ens_diag:
            print(
                f"  - {d['label']}: 期数={d['count']} 相对成员均值={float(d['gain']):+.4f} "
                f"z={float(d['z']):+.2f} {d['verdict']}"
            )

    meta_diag = meta_ensemble_diagnostics(conn)
    print(f"\n自适应元集成诊断 (配对检验, 需 |z| >= {SIGNIFICANCE_Z_THRESHOLD:g}):")
    if not meta_diag:
        print("  暂无元集成复盘数据")
    else:
        v3s = meta_diag["v3_vs_v2"]
        ads = meta_diag["adaptive_vs_base"]
        print(
            f"  - v3 vs v2 (第6专家增益): 期数={v3s['n']} 增益={float(v3s['gain']):+.4f} "
            f"z={float(v3s['z']):+.2f} {meta_diag['v3_verdict']}"
        )
        print(
            f"  - 自适应专家 vs 基础4专家均值: 期数={ads['n']} 增益={float(ads['gain']):+.4f} "
            f"z={float(ads['z']):+.2f} {meta_diag['adaptive_verdict']}"
        )

    coh_diag = coherence_structure_diagnostics(conn)
    print("\n一致性自适应结构诊断 (当期 picks 重建, 无前视):")
    if not coh_diag:
        print("  暂无一致性自适应复盘数据")
    else:
        weights = coh_diag["weights"]
        detail = " ".join(
            f"{STRATEGY_LABELS.get(s, s)}={float(weights[s]):.3f}" for s in ADAPTIVE_EXPERT_IDS
        )
        print(f"  期数={coh_diag['issues']} 方向={coh_diag['direction']} (奖励从众) | 平均权重: {detail}")
        print(f"  结构检验(analyze_coherence.py): {coh_diag['verdict']}")

    cold_diag = cold_rebound_diagnostics(conn)
    print("\n冷号回补假设诊断 (中奖号遗漏排名, 0=最冷/48=最热, 无前视):")
    if not cold_diag:
        print("  暂无足够开奖数据")
    else:
        print(
            f"  期数={cold_diag['issues']} 平均排名={float(cold_diag['mean_rank']):.2f} "
            f"随机期望={cold_diag['null_rank']:.1f} z={float(cold_diag['z']):+.2f} "
            f"| {cold_diag['verdict']}"
        )

    mom_diag = momentum_diagnostics(conn)
    print("\n近期动量假设诊断 (中奖号动量排名, 0=最热/48=最冷, 无前视):")
    if not mom_diag:
        print("  暂无足够开奖数据")
    else:
        print(
            f"  期数={mom_diag['issues']} 平均排名={float(mom_diag['mean_rank']):.2f} "
            f"随机期望={mom_diag['null_rank']:.1f} z={float(mom_diag['z']):+.2f} "
            f"| {mom_diag['verdict']}"
        )

    hot_diag = hot_diagnostics(conn)
    print("\n热号假设诊断 (中奖号窗口频率排名, 0=最热/48=最冷, 无前视):")
    if not hot_diag:
        print("  暂无足够开奖数据")
    else:
        print(
            f"  期数={hot_diag['issues']} 平均排名={float(hot_diag['mean_rank']):.2f} "
            f"随机期望={hot_diag['null_rank']:.1f} z={float(hot_diag['z']):+.2f} "
            f"| {hot_diag['verdict']}"
        )

    vote_diag = vote_aggregation_diagnostics(conn)
    print(f"\n集成投票聚合诊断 (配对检验, 需 |z| >= {SIGNIFICANCE_Z_THRESHOLD:g}):")
    if not vote_diag:
        print("  暂无足够开奖数据")
    else:
        for d in vote_diag:
            print(
                f"  - {d['label']}: 期数={d['n']} 相对当前={float(d['gain']):+.4f} "
                f"z={float(d['z']):+.2f} {d['verdict']}"
            )


def refresh_after_sync(
    conn: sqlite3.Connection,
    remine: bool = False,
    with_backtest: bool = False,
) -> Tuple[Dict[str, float], int, int, int, str, int]:
    mined_cfg = ensure_mined_pattern_config(conn, force=remine)
    reviewed = review_latest(conn)
    bt_issues, bt_runs = 0, 0
    if with_backtest:
        bt_issues, bt_runs = run_historical_backtest(conn, rebuild=False)
    issue = generate_predictions(conn)
    patched = backfill_missing_special_picks(conn)
    return mined_cfg, reviewed, bt_issues, bt_runs, issue, patched


def _backup_database_file(source_path: str, destination_path: str) -> None:
    source = connect_db(source_path)
    try:
        destination = sqlite3.connect(destination_path, timeout=30)
        try:
            source.backup(destination)
            destination.commit()
        finally:
            destination.close()
    finally:
        source.close()


def _assert_database_healthy(path: str, validate_records: bool = False) -> None:
    conn = connect_db(path)
    try:
        integrity = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()]
        foreign_keys = conn.execute("PRAGMA foreign_key_check").fetchall()
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if integrity != ["ok"]:
            raise RuntimeError(f"Database integrity check failed for {path}: {integrity}")
        if foreign_keys:
            raise RuntimeError(f"Database foreign key check failed for {path}: {len(foreign_keys)} issue(s)")
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema version {version} is newer than supported version {SCHEMA_VERSION}."
            )
        if validate_records and version == SCHEMA_VERSION:
            schema_issues = validate_schema_objects(conn)
            if schema_issues:
                raise RuntimeError(
                    f"Database schema object validation failed for {path}: {'; '.join(schema_issues[:5])}"
                )
            issues = validate_database_records(conn)
            if issues:
                raise RuntimeError(f"Database record validation failed for {path}: {'; '.join(issues[:5])}")
    finally:
        conn.close()


def _migrate_database_file(path: str) -> None:
    conn = connect_db(path)
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version < SCHEMA_VERSION:
            init_db(conn)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def _remove_database_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def cmd_backup(args: argparse.Namespace) -> None:
    source_path = Path(args.db)
    output_path = Path(args.output).expanduser()
    if not source_path.exists():
        raise FileNotFoundError(f"Database not found: {source_path}")
    if output_path.exists() and not args.force:
        raise FileExistsError(f"Backup already exists: {output_path} (use --force to overwrite)")
    if source_path.resolve() == output_path.resolve():
        raise ValueError("Backup output must differ from the source database")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.", suffix=".tmp", dir=str(output_path.parent)
    )
    os.close(fd)
    try:
        _backup_database_file(str(source_path), temp_name)
        _assert_database_healthy(temp_name, validate_records=True)
        if output_path.exists() and not args.force:
            raise FileExistsError(f"Backup already exists: {output_path}")
        _remove_database_sidecars(output_path)
        os.replace(temp_name, output_path)
    finally:
        Path(temp_name).unlink(missing_ok=True)
    print(f"Backup created: {output_path} ({output_path.stat().st_size} bytes)")


def cmd_restore(args: argparse.Namespace) -> None:
    source_path = Path(args.input).expanduser()
    target_path = Path(args.db)
    if not source_path.exists():
        raise FileNotFoundError(f"Backup not found: {source_path}")
    if source_path.resolve() == target_path.resolve():
        raise ValueError("Restore input must differ from the target database")
    if target_path.exists() and not args.force:
        raise FileExistsError(f"Target database already exists: {target_path} (use --force to overwrite)")
    _assert_database_healthy(str(source_path), validate_records=True)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.", suffix=".restore.tmp", dir=str(target_path.parent)
    )
    os.close(fd)
    try:
        _backup_database_file(str(source_path), temp_name)
        _migrate_database_file(temp_name)
        _assert_database_healthy(temp_name, validate_records=True)
        if target_path.exists():
            restored = connect_db(temp_name)
            target = connect_db(str(target_path))
            try:
                restored.backup(target)
                target.commit()
            finally:
                target.close()
                restored.close()
            _assert_database_healthy(str(target_path), validate_records=True)
        else:
            _remove_database_sidecars(target_path)
            os.replace(temp_name, target_path)
    finally:
        Path(temp_name).unlink(missing_ok=True)
    print(f"Database restored: {target_path}")


def cmd_check(args: argparse.Namespace) -> None:
    if not Path(args.db).exists():
        raise FileNotFoundError(f"Database not found: {args.db}")
    conn = connect_db(args.db)
    try:
        status = get_database_status(conn)
    finally:
        conn.close()
    print(json.dumps(status, ensure_ascii=False, indent=2))
    if status["integrity_check"] != ["ok"]:
        raise RuntimeError("Database integrity check failed")
    if status["foreign_key_check"]:
        raise RuntimeError("Database foreign key check failed")
    if status["schema_version"] != SCHEMA_VERSION:
        raise RuntimeError(
            f"Database schema version {status['schema_version']} is not current ({SCHEMA_VERSION})"
        )
    if status["schema_object_issues"]:
        raise RuntimeError("Database schema object validation failed")
    if status["record_issues"]:
        raise RuntimeError("Database record validation failed")


def cmd_maintain(args: argparse.Namespace) -> None:
    conn = connect_db(args.db)
    try:
        init_db(conn)
        conn.execute("ANALYZE")
        conn.execute("PRAGMA optimize")
        conn.commit()
        if args.vacuum:
            conn.execute("VACUUM")
        status = get_database_status(conn)
    finally:
        conn.close()
    print(json.dumps(status, ensure_ascii=False, indent=2))
    if status["integrity_check"] != ["ok"] or status["foreign_key_check"] or status["schema_object_issues"] or status["record_issues"]:
        raise RuntimeError("Database maintenance completed with validation errors")


def cmd_bootstrap(args: argparse.Namespace) -> None:
    conn = connect_db(args.db)
    try:
        init_db(conn)
        configured_urls = parse_url_list(args.third_party_url or [])
        third_party_urls = configured_urls if configured_urls else THIRD_PARTY_URLS_DEFAULT
        if args.source == "official":
            records = fetch_official_records(args.official_url)
            total, inserted, updated = sync_from_records(conn, records, source="official_api")
        elif args.source == "third_party":
            if not third_party_urls:
                raise RuntimeError("Missing --third-party-url")
            records = fetch_records_from_url(
                third_party_urls[0],
                "third-party source",
                third_party_max_pages=args.third_party_max_pages,
            )
            total, inserted, updated = sync_from_records(conn, records, source="third_party_api_1")
        elif args.source == "marksix6":
            records = fetch_marksix6_records(args.marksix6_url)
            total, inserted, updated = sync_from_records(conn, records, source="marksix6_api")
        elif args.source == "auto":
            try:
                records, source_label, used_url = fetch_online_records_with_multi_fallback(
                    args.official_url,
                    third_party_urls,
                    third_party_max_pages=args.third_party_max_pages,
                    marksix6_url=args.marksix6_url,
                    lottery_hk_url=args.lottery_hk_url,
                )
                total, inserted, updated = sync_from_records(conn, records, source=source_label)
                print(f"Bootstrap source: {used_url}")
            except Exception:
                total, inserted, updated = sync_from_csv(conn, args.csv, source="bootstrap_csv")
        else:
            total, inserted, updated = sync_from_csv(conn, args.csv, source="bootstrap_csv")
        issue = generate_predictions(conn)
        print(f"Bootstrap done. total={total}, inserted={inserted}, updated={updated}, next_prediction={display_issue(issue)}")
    finally:
        conn.close()


def cmd_sync(args: argparse.Namespace) -> None:
    conn = connect_db(args.db)
    try:
        init_db(conn)
        configured_urls = parse_url_list(args.third_party_url or [])
        third_party_urls = configured_urls if configured_urls else THIRD_PARTY_URLS_DEFAULT
        used_source_url = ""
        source_label = args.source
        if args.source == "official":
            records = fetch_records_from_url(
                args.official_url,
                "official source",
                third_party_max_pages=args.third_party_max_pages,
            )
            if args.require_continuity:
                missing = missing_issues_since_latest(conn, records)
                if missing:
                    raise RuntimeError(
                        f"Continuity check failed. Missing {len(missing)} issues, sample={','.join(missing[:10])}"
                    )
            total, inserted, updated = sync_from_records(conn, records, source="official_api")
            source_label = "official_api"
            used_source_url = args.official_url
        elif args.source == "third_party":
            if not third_party_urls:
                raise RuntimeError("Missing --third-party-url")
            records = fetch_records_from_url(
                third_party_urls[0],
                "third-party source",
                third_party_max_pages=args.third_party_max_pages,
            )
            if args.require_continuity:
                missing = missing_issues_since_latest(conn, records)
                if missing:
                    raise RuntimeError(
                        f"Continuity check failed. Missing {len(missing)} issues, sample={','.join(missing[:10])}"
                    )
            total, inserted, updated = sync_from_records(conn, records, source="third_party_api_1")
            source_label = "third_party_api_1"
            used_source_url = third_party_urls[0]
        elif args.source == "marksix6":
            records = fetch_marksix6_records(args.marksix6_url)
            if args.require_continuity:
                missing = missing_issues_since_latest(conn, records)
                if missing:
                    raise RuntimeError(
                        f"Continuity check failed. Missing {len(missing)} issues, sample={','.join(missing[:10])}"
                    )
            total, inserted, updated = sync_from_records(conn, records, source="marksix6_api")
            source_label = "marksix6_api"
            used_source_url = args.marksix6_url
        elif args.source in ("auto", "latest"):
            was_empty = not has_any_draw(conn)
            if was_empty:
                total, inserted, updated = sync_from_csv(conn, args.csv)
                source_label = "csv"
                used_source_url = args.csv
            if args.source == "latest" or not was_empty:
                try:
                    if args.source == "latest":
                        records, source_label, used_source_url = fetch_latest_records_with_fallback(
                            conn,
                            args.official_url,
                            third_party_urls,
                            third_party_max_pages=args.third_party_max_pages,
                            marksix6_url=args.marksix6_url,
                            require_continuity=args.require_continuity,
                            lottery_hk_url=args.lottery_hk_url,
                            github_dataset_url=getattr(args, "github_dataset_url", GITHUB_DATASET_API_DEFAULT),
                        )
                    else:
                        records, source_label, used_source_url = fetch_online_records_with_multi_fallback(
                            args.official_url,
                            third_party_urls,
                            third_party_max_pages=args.third_party_max_pages,
                            marksix6_url=args.marksix6_url,
                            lottery_hk_url=args.lottery_hk_url,
                        )
                except Exception as exc:
                    # Roll back before surfacing the failure so every consumer
                    # (CI build, watch, manual sync) sees the newest local draw.
                    recover_latest_issue(
                        conn,
                        args.csv,
                        remine=args.remine,
                        with_backtest=args.with_backtest,
                        reason=f"{args.source} sync failed: {type(exc).__name__}",
                    )
                    raise
                if args.require_continuity:
                    missing = missing_issues_since_latest(conn, records)
                    if missing:
                        raise RuntimeError(
                            f"Continuity check failed. Missing {len(missing)} issues, sample={','.join(missing[:10])}"
                        )
                total, inserted, updated = sync_from_records(conn, records, source=source_label)
        else:
            total, inserted, updated = sync_from_csv(conn, args.csv)
            source_label = "csv"
            used_source_url = args.csv

        mined_cfg, reviewed, bt_issues, bt_runs, issue, patched = refresh_after_sync(
            conn,
            remine=args.remine,
            with_backtest=args.with_backtest,
        )
        latest = get_latest_draw(conn)
        record_sync_state(
            conn,
            source_label,
            used_source_url,
            str(latest["issue_no"]) if latest else "",
        )
        print(f"Sync done. total={total}, inserted={inserted}, updated={updated}, reviewed={reviewed}, next_prediction={display_issue(issue)}")
        print(f"Mined config: {json.dumps(mined_cfg, ensure_ascii=False)}")
        if bt_issues > 0:
            print(f"Backtest updated. issues={bt_issues}, strategy_runs={bt_runs}")
        if used_source_url:
            print(f"Sync source: {used_source_url}")
        if patched > 0:
            print(f"Patched missing special picks: {patched}")
    finally:
        conn.close()


def cmd_rollback(args: argparse.Namespace) -> None:
    """Explicit, idempotent fallback to the newest locally available issue."""
    conn = connect_db(args.db)
    try:
        init_db(conn)
        result = recover_latest_issue(
            conn,
            args.csv,
            remine=getattr(args, "remine", False),
            with_backtest=getattr(args, "with_backtest", False),
            reason="manual rollback",
        )
    finally:
        conn.close()
    print(json.dumps(result, ensure_ascii=False, indent=2))


ROLLBACK_STATE_KEYS = (
    "last_rollback_at",
    "last_rollback_issue",
    "last_rollback_source",
    "last_rollback_reason",
)


def recover_latest_issue(
    conn: sqlite3.Connection,
    csv_path: str | None = None,
    *,
    remine: bool = False,
    with_backtest: bool = False,
    reason: str = "sync failed",
) -> Dict[str, object]:
    """Anchor the database to the newest issue available after a failed sync.

    The bundled CSV is the offline authority. When it is ahead of the database
    we restore from it and refresh predictions; otherwise we simply confirm the
    database's own newest draw. Either way a failed online sync can never pin
    the dashboard to an older issue.
    """
    csv_records: List[DrawRecord] = []
    csv_latest: Optional[DrawRecord] = None
    if csv_path:
        csv_records = parse_draw_csv(csv_path)
        if csv_records:
            csv_latest = max(csv_records, key=lambda r: issue_sort_key(r.issue_no) or -1)

    db_latest = get_latest_draw(conn)
    db_key = issue_sort_key(str(db_latest["issue_no"])) if db_latest else -1
    csv_key = issue_sort_key(csv_latest.issue_no) if csv_latest else -1
    restored = False
    inserted = 0
    source = "database"
    next_prediction = ""
    if csv_latest is not None and csv_key > db_key:
        _, inserted, _ = sync_from_csv(conn, csv_path, source="rollback_csv")
        restored = True
        source = "bundled_csv"
        set_model_state(conn, REFRESH_REQUIRED_KEY, "1")
        conn.commit()
        try:
            _, _, _, _, next_prediction, _ = refresh_after_sync(
                conn, remine=remine, with_backtest=with_backtest
            )
        finally:
            set_model_state(conn, REFRESH_REQUIRED_KEY, "0")
            conn.commit()

    latest = get_latest_draw(conn)
    issue = str(latest["issue_no"]) if latest else ""
    for key, value in zip(ROLLBACK_STATE_KEYS, (utc_now(), issue, source, reason)):
        set_model_state(conn, key, value)
    conn.commit()
    print(
        f"[rollback] newest={display_issue(issue)} source={source} "
        f"restored={restored} inserted={inserted}",
        flush=True,
    )
    return {
        "issue": issue,
        "source": source,
        "restored": restored,
        "inserted": inserted,
        "next_prediction": next_prediction,
    }


def sync_latest_once(conn: sqlite3.Connection, args: argparse.Namespace) -> bool:
    if not has_any_draw(conn):
        set_model_state(conn, REFRESH_REQUIRED_KEY, "1")
        conn.commit()
        sync_from_csv(conn, args.csv)

    configured_urls = parse_url_list(args.third_party_url or [])
    third_party_urls = configured_urls if configured_urls else THIRD_PARTY_URLS_DEFAULT
    try:
        records, source_label, source_url = fetch_latest_records_with_fallback(
            conn,
            args.official_url,
            third_party_urls,
            third_party_max_pages=args.third_party_max_pages,
            marksix6_url=args.marksix6_url,
            require_continuity=args.require_continuity,
            lottery_hk_url=args.lottery_hk_url,
            github_dataset_url=getattr(args, "github_dataset_url", GITHUB_DATASET_API_DEFAULT),
        )
    except Exception as exc:
        # A failed online sync must never leave the dashboard pinned to an old
        # issue: fall back to the newest locally available draw automatically.
        try:
            recover_latest_issue(
                conn,
                getattr(args, "csv", None),
                remine=getattr(args, "remine", False),
                with_backtest=getattr(args, "with_backtest", False),
                reason=f"latest sync failed: {type(exc).__name__}",
            )
        except Exception as rollback_exc:
            print(f"[rollback] failed: {rollback_exc}", flush=True)
        return False
    latest = get_latest_draw(conn)
    incoming_latest = max(records, key=lambda record: issue_sort_key(record.issue_no) or -1)
    if latest:
        latest_key = issue_sort_key(str(latest["issue_no"]))
        incoming_key = issue_sort_key(incoming_latest.issue_no)
        if latest_key is not None and incoming_key is not None and incoming_key <= latest_key:
            if get_model_state(conn, REFRESH_REQUIRED_KEY) == "1":
                mined_cfg, reviewed, bt_issues, bt_runs, issue, patched = refresh_after_sync(
                    conn,
                    remine=args.remine,
                    with_backtest=args.with_backtest,
                )
                set_model_state(conn, REFRESH_REQUIRED_KEY, "0")
                record_sync_state(
                    conn,
                    source_label,
                    source_url,
                    str(latest["issue_no"]),
                )
                print(
                    f"[watch] recovered pending refresh reviewed={reviewed} "
                    f"next_prediction={issue} source={source_label}",
                    flush=True,
                )
                print(f"[watch] mined config: {json.dumps(mined_cfg, ensure_ascii=False)}", flush=True)
                if bt_issues > 0:
                    print(f"[watch] backtest updated: issues={bt_issues}, strategy_runs={bt_runs}", flush=True)
                if patched > 0:
                    print(f"[watch] patched missing special picks: {patched}", flush=True)
                return True
            record_sync_state(
                conn,
                source_label,
                source_url,
                str(latest["issue_no"]),
                checked_only=True,
            )
            return False

    set_model_state(conn, REFRESH_REQUIRED_KEY, "1")
    conn.commit()
    total, inserted, updated = sync_from_records(conn, records, source=source_label)
    mined_cfg, reviewed, bt_issues, bt_runs, issue, patched = refresh_after_sync(
        conn,
        remine=args.remine,
        with_backtest=args.with_backtest,
    )
    latest = get_latest_draw(conn)
    set_model_state(conn, REFRESH_REQUIRED_KEY, "0")
    record_sync_state(
        conn,
        source_label,
        source_url,
        str(latest["issue_no"]) if latest else "",
    )
    print(
        f"[watch] synced total={total} inserted={inserted} updated={updated} "
        f"reviewed={reviewed} next_prediction={issue} source={source_label}",
        flush=True,
    )
    print(f"[watch] mined config: {json.dumps(mined_cfg, ensure_ascii=False)}", flush=True)
    if bt_issues > 0:
        print(f"[watch] backtest updated: issues={bt_issues} strategy_runs={bt_runs}", flush=True)
    if patched > 0:
        print(f"[watch] patched missing special picks: {patched}", flush=True)
    return True


def cmd_watch(args: argparse.Namespace) -> None:
    if args.interval <= 0:
        raise ValueError("--interval must be greater than 0")
    conn = connect_db(args.db)
    try:
        init_db(conn)
        print(f"[watch] started interval={args.interval:g}s source=latest", flush=True)
        polls = 0
        while True:
            try:
                changed = sync_latest_once(conn, args)
                if not changed:
                    latest = get_latest_draw(conn)
                    latest_issue = str(latest["issue_no"]) if latest else "--"
                    print(f"[watch] no new draw latest={display_issue(latest_issue)}", flush=True)
            except Exception as exc:
                conn.rollback()
                print(f"[watch] error: {exc}", flush=True)
                if args.once:
                    raise
            polls += 1
            if args.once or (args.max_polls > 0 and polls >= args.max_polls):
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("[watch] stopped", flush=True)
    finally:
        conn.close()


def cmd_predict(args: argparse.Namespace) -> None:
    conn = connect_db(args.db)
    try:
        init_db(conn)
        issue = generate_predictions(conn, issue_no=args.issue)
        patched = backfill_missing_special_picks(conn)
        print(f"Predictions generated for {display_issue(issue)}")
        if patched > 0:
            print(f"Patched missing special picks: {patched}")
    finally:
        conn.close()


def cmd_review(args: argparse.Namespace) -> None:
    conn = connect_db(args.db)
    try:
        init_db(conn)
        reviewed = review_issue(conn, args.issue) if args.issue else review_latest(conn)
        print(f"Reviewed runs: {reviewed}")
    finally:
        conn.close()


def cmd_show(args: argparse.Namespace) -> None:
    conn = connect_db(args.db)
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version != SCHEMA_VERSION:
            init_db(conn)
        print_dashboard(conn)
        if getattr(args, "mc", False):
            print_mc_diagnostics(
                mc_null_diagnostics(
                    conn,
                    runs=getattr(args, "mc_runs", MC_DEFAULT_RUNS),
                    seed=getattr(args, "mc_seed", MC_DEFAULT_SEED),
                )
            )
        if getattr(args, "bayes", False):
            print_bayes_uniformity_diagnostics(
                bayes_uniformity_diagnostics(conn, alpha=BAYES_DEFAULT_PRIOR_ALPHA)
            )
            print_bayes_strategy_shrinkage(
                bayes_strategy_shrinkage(conn, prior_sd=BAYES_DEFAULT_PRIOR_SD)
            )
            print_bayes_decision_diagnostics(
                bayes_decision_diagnostics(
                    conn,
                    jackpot=DEFAULT_JACKPOT_HKD,
                    stake=DEFAULT_TICKET_STAKE_HKD,
                    risk_aversion=BAYES_DEFAULT_RISK_AVERSION,
                )
            )
    finally:
        conn.close()


def cmd_bayes(args: argparse.Namespace) -> None:
    conn = connect_db(args.db)
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version != SCHEMA_VERSION:
            init_db(conn)
        only = getattr(args, "only", "all")
        if only in ("all", "uniformity"):
            print_bayes_uniformity_diagnostics(
                bayes_uniformity_diagnostics(
                    conn,
                    alpha=getattr(args, "alpha", BAYES_DEFAULT_PRIOR_ALPHA),
                )
            )
        if only in ("all", "shrinkage"):
            print_bayes_strategy_shrinkage(
                bayes_strategy_shrinkage(
                    conn,
                    prior_sd=getattr(args, "prior_sd", BAYES_DEFAULT_PRIOR_SD),
                )
            )
        if only in ("all", "decision"):
            print_bayes_decision_diagnostics(
                bayes_decision_diagnostics(
                    conn,
                    jackpot=getattr(args, "jackpot", DEFAULT_JACKPOT_HKD),
                    stake=getattr(args, "stake", DEFAULT_TICKET_STAKE_HKD),
                    risk_aversion=getattr(args, "risk_aversion", BAYES_DEFAULT_RISK_AVERSION),
                    strategy=getattr(args, "strategy", None),
                )
            )
    finally:
        conn.close()


def cmd_mc(args: argparse.Namespace) -> None:
    conn = connect_db(args.db)
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version != SCHEMA_VERSION:
            init_db(conn)
        runs = args.runs
        seed = args.seed
        only = getattr(args, "only", "all")
        if only in ("all", "null"):
            print_mc_diagnostics(mc_null_diagnostics(conn, runs=runs, seed=seed))
        if only in ("all", "pools"):
            print_mc_pool_diagnostics(mc_pool_diagnostics(conn, runs=runs, seed=seed))
        if only in ("all", "bankroll"):
            print_mc_bankroll_diagnostics(
                mc_bankroll_diagnostics(
                    conn,
                    runs=runs,
                    seed=seed,
                    season_draws=getattr(args, "season_draws", DEFAULT_SEASON_DRAWS),
                    jackpot=getattr(args, "jackpot", DEFAULT_JACKPOT_HKD),
                    stake=getattr(args, "stake", DEFAULT_TICKET_STAKE_HKD),
                    strategy=getattr(args, "strategy", None),
                )
            )
    finally:
        conn.close()


def cmd_backtest(args: argparse.Namespace) -> None:
    conn = connect_db(args.db)
    try:
        init_db(conn)
        mined_cfg = ensure_mined_pattern_config(conn, force=args.remine)
        issues, runs = run_historical_backtest(
            conn,
            min_history=args.min_history,
            rebuild=args.rebuild,
            progress_every=args.progress_every,
        )
        print(f"Backtest done. issues={issues}, strategy_runs={runs}, rebuild={args.rebuild}")
        print(f"Mined config: {json.dumps(mined_cfg, ensure_ascii=False)}")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def cmd_mine(args: argparse.Namespace) -> None:
    conn = connect_db(args.db)
    try:
        init_db(conn)
        cfg = ensure_mined_pattern_config(conn, force=True)
        print(f"Mine done. config={json.dumps(cfg, ensure_ascii=False)}")
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Local Mark Six predictor (Python + SQLite)")
    p.add_argument("--db", default=DB_PATH_DEFAULT, help=f"SQLite db path (default: {DB_PATH_DEFAULT})")
    p.add_argument("--update", action="store_true", help="Quick sync (same as sync)")
    p.add_argument("--updata", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--update-csv", default=CSV_PATH_DEFAULT, help=f"CSV path used with --update/--updata (default: {CSV_PATH_DEFAULT})")
    p.add_argument(
        "--source",
        choices=["official", "third_party", "marksix6", "latest", "csv", "auto"],
        default="auto",
        help="Data source mode: latest=Marksix6/official first with continuity-aware history fallback",
    )
    p.add_argument("--remine", action="store_true", help="Re-mine pattern config before sync/backtest")
    p.add_argument("--with-backtest", action="store_true", help="Run incremental backtest after sync")
    p.add_argument("--official-url", default=OFFICIAL_URL_DEFAULT, help="Official result JSON URL")
    p.add_argument("--marksix6-url", default=MARKSIX6_URL_DEFAULT, help="Marksix6 latest result JSON URL")
    p.add_argument("--lottery-hk-url", default=LOTTERY_HK_URL_DEFAULT, help="Lottery.hk results URL")
    p.add_argument("--github-dataset-url", default=GITHUB_DATASET_API_DEFAULT, help=f"GitHub Contents API URL for the public draw dataset (default: {GITHUB_DATASET_API_DEFAULT}); empty string disables it")
    p.add_argument(
        "--third-party-url",
        action="append",
        default=[],
        help="Third-party API URL (JSON/CSV). Can be repeated or comma-separated. If omitted, built-in defaults are used.",
    )
    p.add_argument(
        "--third-party-max-pages",
        type=int,
        default=THIRD_PARTY_MAX_PAGES_DEFAULT,
        help="Max pages for HTML-style third-party sources (e.g. Lottolyzer).",
    )
    p.add_argument("--require-continuity", action="store_true", default=True, help="Fail update when issue sequence has gaps")
    p.add_argument("--no-require-continuity", dest="require_continuity", action="store_false", help="Allow gaps")
    sub = p.add_subparsers(dest="command", required=False)

    p_boot = sub.add_parser("bootstrap", help="Initial import from CSV and generate next issue predictions")
    p_boot.add_argument("--csv", default=CSV_PATH_DEFAULT, help=f"CSV path (default: {CSV_PATH_DEFAULT})")
    p_boot.add_argument(
        "--source",
        choices=["official", "third_party", "marksix6", "csv", "auto"],
        default="csv",
        help="Data source mode",
    )
    p_boot.add_argument("--official-url", default=OFFICIAL_URL_DEFAULT, help="Official result JSON URL")
    p_boot.add_argument("--marksix6-url", default=MARKSIX6_URL_DEFAULT, help="Marksix6 latest result JSON URL")
    p_boot.add_argument("--lottery-hk-url", default=LOTTERY_HK_URL_DEFAULT, help="Lottery.hk results URL")
    p_boot.add_argument("--github-dataset-url", default=GITHUB_DATASET_API_DEFAULT, help="GitHub dataset API URL; empty string disables it")
    p_boot.add_argument(
        "--third-party-url",
        action="append",
        default=[],
        help="Third-party API URL (JSON/CSV). Can be repeated or comma-separated. If omitted, built-in defaults are used.",
    )
    p_boot.add_argument(
        "--third-party-max-pages",
        type=int,
        default=THIRD_PARTY_MAX_PAGES_DEFAULT,
        help="Max pages for HTML-style third-party sources (e.g. Lottolyzer).",
    )
    p_boot.set_defaults(func=cmd_bootstrap)

    p_sync = sub.add_parser("sync", help="Sync draws from CSV, review latest, generate next prediction")
    p_sync.add_argument("--csv", default=CSV_PATH_DEFAULT, help=f"CSV path (default: {CSV_PATH_DEFAULT})")
    p_sync.add_argument(
        "--source",
        choices=["official", "third_party", "marksix6", "latest", "csv", "auto"],
        default="auto",
        help="Data source mode",
    )
    p_sync.add_argument("--official-url", default=OFFICIAL_URL_DEFAULT, help="Official result JSON URL")
    p_sync.add_argument("--marksix6-url", default=MARKSIX6_URL_DEFAULT, help="Marksix6 latest result JSON URL")
    p_sync.add_argument("--lottery-hk-url", default=LOTTERY_HK_URL_DEFAULT, help="Lottery.hk results URL")
    p_sync.add_argument("--github-dataset-url", default=GITHUB_DATASET_API_DEFAULT, help="GitHub dataset API URL; empty string disables it")
    p_sync.add_argument(
        "--third-party-url",
        action="append",
        default=[],
        help="Third-party API URL (JSON/CSV). Can be repeated or comma-separated. If omitted, built-in defaults are used.",
    )
    p_sync.add_argument(
        "--third-party-max-pages",
        type=int,
        default=THIRD_PARTY_MAX_PAGES_DEFAULT,
        help="Max pages for HTML-style third-party sources (e.g. Lottolyzer).",
    )
    p_sync.add_argument("--require-continuity", action="store_true", default=True, help="Fail update when issue sequence has gaps")
    p_sync.add_argument("--no-require-continuity", dest="require_continuity", action="store_false", help="Allow gaps")
    p_sync.add_argument("--with-backtest", action="store_true", help="Run incremental backtest after sync")
    p_sync.set_defaults(func=cmd_sync)

    p_rollback = sub.add_parser("rollback", help="Roll back to newest locally available issue after a failed sync")
    p_rollback.add_argument("--csv", default=CSV_PATH_DEFAULT, help=f"CSV path (default: {CSV_PATH_DEFAULT})")
    p_rollback.add_argument("--with-backtest", action="store_true", help="Run incremental backtest after rollback")
    p_rollback.set_defaults(func=cmd_rollback)

    p_watch = sub.add_parser("watch", help="Poll latest online data and keep predictions fresh")
    p_watch.add_argument("--interval", type=float, default=300, help="Seconds between checks (default: 300)")
    p_watch.add_argument("--once", action="store_true", help="Run one check and exit")
    p_watch.add_argument("--max-polls", type=int, default=0, help="Stop after N checks (0 = unlimited)")
    p_watch.add_argument("--csv", default=CSV_PATH_DEFAULT, help=f"CSV path for first init (default: {CSV_PATH_DEFAULT})")
    p_watch.add_argument("--official-url", default=OFFICIAL_URL_DEFAULT, help="Official result JSON URL")
    p_watch.add_argument("--marksix6-url", default=MARKSIX6_URL_DEFAULT, help="Marksix6 latest result JSON URL")
    p_watch.add_argument("--lottery-hk-url", default=LOTTERY_HK_URL_DEFAULT, help="Lottery.hk results URL")
    p_watch.add_argument("--github-dataset-url", default=GITHUB_DATASET_API_DEFAULT, help="GitHub dataset API URL; empty string disables it")
    p_watch.add_argument(
        "--third-party-url",
        action="append",
        default=[],
        help="Third-party API URL (JSON/CSV). Can be repeated or comma-separated.",
    )
    p_watch.add_argument(
        "--third-party-max-pages",
        type=int,
        default=THIRD_PARTY_MAX_PAGES_DEFAULT,
        help="Max pages for HTML-style third-party sources.",
    )
    p_watch.add_argument("--require-continuity", action="store_true", default=True, help="Fail updates with issue gaps")
    p_watch.add_argument("--no-require-continuity", dest="require_continuity", action="store_false", help="Allow gaps")
    p_watch.add_argument("--with-backtest", action="store_true", help="Run incremental backtest when new draws arrive")
    p_watch.add_argument("--remine", action="store_true", help="Re-mine pattern config when new draws arrive")
    p_watch.set_defaults(func=cmd_watch)

    p_predict = sub.add_parser("predict", help="Generate predictions for next or specified issue")
    p_predict.add_argument("--issue", help="Target issue, e.g. 26/023")
    p_predict.set_defaults(func=cmd_predict)

    p_review = sub.add_parser("review", help="Review pending runs for latest or specified issue")
    p_review.add_argument("--issue", help="Issue to review, e.g. 26/022")
    p_review.set_defaults(func=cmd_review)

    p_show = sub.add_parser("show", help="Show local dashboard summary")
    p_show.add_argument("--mc", action="store_true", help="Also run exact-null Monte Carlo diagnostics")
    p_show.add_argument("--mc-runs", type=int, default=MC_DEFAULT_RUNS, help=f"MC replicates when --mc is set (default: {MC_DEFAULT_RUNS})")
    p_show.add_argument("--mc-seed", type=int, default=MC_DEFAULT_SEED, help=f"MC RNG seed when --mc is set (default: {MC_DEFAULT_SEED})")
    p_show.add_argument("--bayes", action="store_true", help="Also run Bayesian diagnostics")
    p_show.set_defaults(func=cmd_show)

    p_mc = sub.add_parser("mc", help="Monte Carlo diagnostics: exact null, candidate pools and bankroll variance")
    p_mc.add_argument("--runs", type=int, default=MC_DEFAULT_RUNS, help=f"Number of MC replicates (default: {MC_DEFAULT_RUNS}, minimum 100)")
    p_mc.add_argument("--seed", type=int, default=MC_DEFAULT_SEED, help=f"RNG seed for reproducibility (default: {MC_DEFAULT_SEED})")
    p_mc.add_argument("--only", choices=["all", "null", "pools", "bankroll"], default="all", help="Which diagnostic block to run (default: all)")
    p_mc.add_argument("--season-draws", type=int, default=DEFAULT_SEASON_DRAWS, help=f"Draws per simulated bankroll season (default: {DEFAULT_SEASON_DRAWS})")
    p_mc.add_argument("--jackpot", type=float, default=DEFAULT_JACKPOT_HKD, help=f"Illustrative 1st prize HKD without rollover (default: {DEFAULT_JACKPOT_HKD:g})")
    p_mc.add_argument("--stake", type=float, default=DEFAULT_TICKET_STAKE_HKD, help=f"Stake per straight ticket HKD (default: {DEFAULT_TICKET_STAKE_HKD:g})")
    p_mc.add_argument("--strategy", help="Replay a specific strategy's actual 6+1 picks in the bankroll comparison")
    p_mc.set_defaults(func=cmd_mc)

    p_bayes = sub.add_parser("bayes", help="Bayesian diagnostics: uniformity, shrinkage and expected utility")
    p_bayes.add_argument("--only", choices=["all", "uniformity", "shrinkage", "decision"], default="all", help="Which diagnostic block to run (default: all)")
    p_bayes.add_argument("--alpha", type=float, default=BAYES_DEFAULT_PRIOR_ALPHA, help=f"Dirichlet prior concentration per number (default: {BAYES_DEFAULT_PRIOR_ALPHA:g})")
    p_bayes.add_argument("--prior-sd", type=float, default=BAYES_DEFAULT_PRIOR_SD, help=f"Prior SD of excess main hits per draw (default: {BAYES_DEFAULT_PRIOR_SD:g})")
    p_bayes.add_argument("--jackpot", type=float, default=DEFAULT_JACKPOT_HKD, help=f"Illustrative 1st prize HKD without rollover (default: {DEFAULT_JACKPOT_HKD:g})")
    p_bayes.add_argument("--stake", type=float, default=DEFAULT_TICKET_STAKE_HKD, help=f"Stake per straight ticket HKD (default: {DEFAULT_TICKET_STAKE_HKD:g})")
    p_bayes.add_argument("--risk-aversion", type=float, default=BAYES_DEFAULT_RISK_AVERSION, help=f"CARA risk aversion gamma per HKD (default: {BAYES_DEFAULT_RISK_AVERSION:g})")
    p_bayes.add_argument("--strategy", help="Replay a specific strategy's actual 6+1 picks in the decision summary")
    p_bayes.set_defaults(func=cmd_bayes)

    p_backtest = sub.add_parser("backtest", help="Run historical backtest for all draw issues")
    p_backtest.add_argument("--min-history", type=int, default=20, help="Min history window before first backtest issue")
    p_backtest.add_argument("--rebuild", action="store_true", help="Rebuild reviewed backtest runs from scratch")
    p_backtest.add_argument("--remine", action="store_true", help="Re-mine pattern config before backtest")
    p_backtest.add_argument(
        "--progress-every",
        type=int,
        default=50,
        help="Print backtest progress every N processed issues (0 to disable)",
    )
    p_backtest.set_defaults(func=cmd_backtest)

    p_mine = sub.add_parser("mine", help="Mine best pattern parameters from history")
    p_mine.set_defaults(func=cmd_mine)

    p_backup = sub.add_parser("backup", help="Create a consistent SQLite backup")
    p_backup.add_argument("--output", required=True, help="Backup file path")
    p_backup.add_argument("--force", action="store_true", help="Overwrite an existing backup")
    p_backup.set_defaults(func=cmd_backup)

    p_restore = sub.add_parser("restore", help="Restore a SQLite backup (stop web/watch first)")
    p_restore.add_argument("--input", required=True, help="Backup file path")
    p_restore.add_argument("--force", action="store_true", help="Overwrite an existing target database")
    p_restore.set_defaults(func=cmd_restore)

    p_freshness = sub.add_parser("freshness", help="Report data freshness (newest draw age and sync/check liveness)")
    p_freshness.add_argument("--strict", action="store_true", help="Exit non-zero when data is stale or unknown")
    p_freshness.add_argument("--no-record", action="store_true", help="Do not persist the verdict to model_state")
    p_freshness.set_defaults(func=cmd_freshness)

    p_check = sub.add_parser("check", help="Check integrity, foreign keys, and record invariants")
    p_check.set_defaults(func=cmd_check)

    p_maintain = sub.add_parser("maintain", help="Refresh SQLite statistics and validate the database")
    p_maintain.add_argument("--vacuum", action="store_true", help="Also rebuild the database file with VACUUM")
    p_maintain.set_defaults(func=cmd_maintain)

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if args.update or args.updata:
        args.csv = args.update_csv
        cmd_sync(args)
        return
    if not args.command:
        parser.error("Please provide a subcommand, or use --update.")
    args.func(args)


if __name__ == "__main__":
    main()
