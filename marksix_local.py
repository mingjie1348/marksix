#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import csv
import io
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.request import Request, urlopen

from marksix_db import (
    DEFAULT_DB_PATH,
    DuckDBAuditError,
    DuckDBDatabase,
    database_exists,
    audit_legacy_tables,
)

SCRIPT_DIR = Path(__file__).resolve().parent
DB_PATH_DEFAULT = DEFAULT_DB_PATH
OFFICIAL_URL_DEFAULT = "https://bet.hkjc.com/contentserver/jcbw/cmc/last30draw.json"
MARKSIX6_URL_DEFAULT = "https://api3.marksix6.net/lottery_api.php?type=hk"
LOTTERY_HK_URL_DEFAULT = "https://lottery.hk/en/mark-six/results/"
# GitHub Contents API is reachable from mainland China even when the live
# result sites are TLS-blocked. This public dataset is updated daily.
GITHUB_DATASET_API_DEFAULT = (
    "https://api.github.com/repos/marksixdata/marksix-draws-dataset/contents/data/hkjc.csv"
)
# The final draw of the year falls between December 27 and 31 (2020-2026
# history). From Dec 27 onward the next draw belongs to the new season's 001.
# Actual holiday schedule is announced by HKJC; sync corrects any mismatch.
YEAR_END_ROLLOVER_DAY = 27
THIRD_PARTY_MAX_PAGES_DEFAULT = 60
BACKTEST_COMMIT_EVERY = 25
THIRD_PARTY_URLS_DEFAULT: List[str] = [
    "https://lottolyzer.com/history/hong-kong/mark-six/page/1/per-page/50/summary-view",
]
MINED_CONFIG_KEY = "mined_strategy_config_v3"
MINED_CONFIG_REBUILD_INTERVAL = 50
# Candidate grid / feature semantics version. Stored mining caches from an
# older version must not be reused after feature or candidate changes.
MINED_CANDIDATE_VERSION = 3
LOGGER = logging.getLogger(__name__)
# Rank variance for a uniform random permutation of ranks 0..48:
# (49^2 - 1) / 12 = 200. Ties make the normal approximation slightly
# conservative; the permutation/paired tests remain the primary evidence.
RANK_VAR = 200.0
# Variance of the *mean* rank of the 6 winning numbers, drawn without
# replacement from the 49 ranks: 200 * (49 - 6) / ((49 - 1) * 6) = 29.8611.
# Using RANK_VAR here would inflate the standard error by sqrt(6.7) and hide
# real hot/cold/momentum signals.
AVG_PICK_RANK_VAR = RANK_VAR * (49.0 - 6.0) / ((49.0 - 1.0) * 6.0)
# Shared sentinel z for a deterministic nonzero paired difference (zero SE).
PAIRED_EXACT_Z = 1e9
# Config selection is validated on consecutive out-of-sample folds before a
# mined config is allowed to replace the default one.
MINED_FOLDS = 3
MINED_SELECTION_Z = 2.73  # same Bonferroni-aligned gate as strategy significance
# P1-1: mined config must be stable across OOS folds before adoption.
MINED_MAX_OOS_GAIN_STD = 0.01
# P1-2: bounded candidate pool for constraint-optimal pick search.
PICK_TOP_N_CANDIDATES = 20
# P1-3: adaptive performance weights stay disabled until enough REVIEWED issues.
ADAPTIVE_PERFORMANCE_MIN_REVIEWED = 30
# P0-2: the special number has no independent predictive signal.
SPECIAL_REFERENCE_NOTE = (
    "特别号无可用预测信号，理论命中 1/49≈2.04%，所列号码仅为按主号评分顺位的参考号"
)
SPECIAL_PICK_REASON = "特别号参考号（无预测信号，理论命中1/49≈2.04%）"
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
# Calendar-aware freshness (fixes year-end false alarms): the modal gap to the
# next draw depends on the weekday of the latest draw, measured on the full
# 2020-2026 history (821 draws, transitions <= 4 days):
#   Mon->3, Tue->2, Wed->3, Thu->2, Fri->4, Sat->3, Sun->2  (0=Monday)
FRESHNESS_MODAL_NEXT_GAP_DAYS = {0: 3, 1: 2, 2: 3, 4: 4, 3: 2, 5: 3, 6: 2}
# Extra slack on top of the modal gap before "draw_overdue" is raised, so a
# single rescheduled draw or a one-day source lag does not fire the alarm.
FRESHNESS_CALENDAR_GRACE_DAYS = 2.0
# Season break: the final draw of a year falls between Dec 27 and 31 and the
# next season starts in early January (Jan 2-4), so draws from Dec 27 onward
# expect the Jan 2 new-season draw plus calendar grace instead of the weekly
# pattern.
FRESHNESS_YEAR_END_START = (12, 27)
FRESHNESS_NEW_SEASON_DUE_MONTH = 1
FRESHNESS_NEW_SEASON_DUE_DAY = 2


def _freshness_due_dates(draw_dt: datetime, max_draw_age_days: float) -> Tuple[datetime, str]:
    """Return (overdue deadline, expected next draw date) for the latest draw.

    The deadline never fires earlier than the legacy fixed
    ``max_draw_age_days`` floor, and is extended across the year-end season
    break.
    """
    floor_due = draw_dt + timedelta(days=max(float(max_draw_age_days), 0.0))
    if (draw_dt.month, draw_dt.day) >= FRESHNESS_YEAR_END_START:
        season_due = datetime(
            draw_dt.year + 1,
            FRESHNESS_NEW_SEASON_DUE_MONTH,
            FRESHNESS_NEW_SEASON_DUE_DAY,
            tzinfo=draw_dt.tzinfo,
        )
        season_due_limit = season_due + timedelta(days=FRESHNESS_CALENDAR_GRACE_DAYS)
        return max(floor_due, season_due_limit), season_due.date().isoformat()
    gap = FRESHNESS_MODAL_NEXT_GAP_DAYS.get(draw_dt.weekday(), 3)
    next_expected = draw_dt + timedelta(days=gap)
    return max(floor_due, next_expected + timedelta(days=FRESHNESS_CALENDAR_GRACE_DAYS)), next_expected.date().isoformat()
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
ENSEMBLE_MEMBER_IDS = (
    "balanced_v1",
    "hot_v1",
    "cold_rebound_v1",
    "momentum_v1",
    "pattern_mined_v1",
)


SCORING_CONFIG_KEYS = ("window", "w_freq", "w_omit", "w_mom", "w_pair", "w_zone")


def _config_signature(config: Optional[Dict[str, float]]) -> Tuple[Tuple[str, float], ...]:
    """Canonical hashable signature of scoring weights (P0-1 dedup)."""
    cfg = config or {}
    return tuple(
        (key, float(cfg.get(key, 0.0)))
        for key in SCORING_CONFIG_KEYS
    )


def mined_config_is_default(config: Optional[Dict[str, float]]) -> bool:
    """True when mining produced no distinct config (not adopted or identical)."""
    return _config_signature(config) == _config_signature(_default_mined_config())


def effective_ensemble_member_ids(mined_cfg: Optional[Dict[str, float]] = None) -> List[str]:
    """P0-1: deduplicate ENSEMBLE_MEMBER_IDS by config hash, keeping first occurrence."""
    seen: set = set()
    members: List[str] = []
    for sid in ENSEMBLE_MEMBER_IDS:
        cfg = (
            (mined_cfg or _default_mined_config())
            if sid == "pattern_mined_v1"
            else dict(STRATEGY_SPECS[sid].config or {})
        )
        signature = _config_signature(cfg)
        if signature in seen:
            continue
        seen.add(signature)
        members.append(sid)
    return members


def strategy_display_label(
    strategy: str,
    mining_diag: Optional[Dict[str, object]] = None,
    adaptive_status: Optional[Dict[str, object]] = None,
) -> str:
    """P0-1/P1-1/P1-3: truthful labels for non-adopted mining and adaptive cold start."""
    if strategy == "pattern_mined_v1" and mining_diag is not None and not mining_diag.get("adopted", False):
        return "规律挖掘（默认配置，挖掘未采纳）"
    if strategy in (ADAPTIVE_STRATEGY_ID, ADAPTIVE_ENSEMBLE_STRATEGY_ID) and adaptive_status is not None:
        if not adaptive_status.get("enabled", False):
            return {
                ADAPTIVE_STRATEGY_ID: "一致性集成（性能权重未启用）",
                ADAPTIVE_ENSEMBLE_STRATEGY_ID: "一致性元集成（性能权重未启用）",
            }[strategy]
    return STRATEGY_LABELS.get(strategy, strategy)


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
    if any(
        not isinstance(n, int) or isinstance(n, bool) or not (1 <= n <= 49)
        for n in record.numbers
    ):
        raise ValueError(f"{record.issue_no} contains a main number outside 1-49")
    if (
        not isinstance(record.special_number, int)
        or isinstance(record.special_number, bool)
        or not (1 <= record.special_number <= 49)
    ):
        raise ValueError(f"{record.issue_no} has an invalid special number")
    if record.special_number in record.numbers:
        raise ValueError(f"{record.issue_no} special number duplicates a main number")


def connect_db(db_path: str = DB_PATH_DEFAULT) -> DuckDBDatabase:
    """Open (or create) the Parquet directory through DuckDB read_parquet."""
    return DuckDBDatabase(db_path)


def init_db(conn: DuckDBDatabase) -> None:
    """Ensure the Parquet store has the required tables."""
    if not isinstance(conn, DuckDBDatabase):
        raise TypeError("init_db requires a DuckDBDatabase connection")


def _table_exists(conn: DuckDBDatabase, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'main' AND table_name = ?",
            (table,),
        ).fetchone()
        is not None
    )


def _column_exists(conn: DuckDBDatabase, table: str, column: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = 'main' AND table_name = ? AND column_name = ?",
            (table, column),
        ).fetchone()
        is not None
    )


def validate_database_records(
    conn: DuckDBDatabase, limit: int = 20, allow_incomplete_legacy: bool = False
) -> List[str]:
    """Validate row invariants with DuckDB SQL; strict mode checks completeness."""
    return audit_legacy_tables(
        conn, strict=not allow_incomplete_legacy, limit=limit
    )


def validate_schema_objects(conn: DuckDBDatabase) -> List[str]:
    required_tables = (
        "draws",
        "prediction_runs",
        "prediction_picks",
        "prediction_pools",
        "model_state",
    )
    issues = [
        f"schema object missing: table {table}"
        for table in required_tables
        if not _table_exists(conn, table)
    ]
    return issues


def get_database_status(conn: DuckDBDatabase) -> Dict[str, object]:
    tables = ("draws", "prediction_runs", "prediction_picks", "prediction_pools", "model_state")
    counts = {
        table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        if _table_exists(conn, table)
        else 0
        for table in tables
    }
    issues = validate_database_records(conn)
    return {
        "schema_version": int(conn.execute("PRAGMA user_version").fetchone()[0]),
        "counts": counts,
        "integrity_check": ["ok"] if not issues else list(issues[:5]),
        "foreign_key_check": [],
        "schema_object_issues": validate_schema_objects(conn),
        "record_issues": issues,
        "page_count": 0,
        "freelist_count": 0,
        "journal_mode": str(conn.execute("PRAGMA journal_mode").fetchone()[0]),
        "storage": "parquet",
        "database": conn.db_info,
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
    conn.maybe_commit()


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
    ]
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
      * newest draw past its calendar-based deadline (modal next-draw gap by
        weekday + grace, extended to Jan 2 + grace across the year-end season break;
        never earlier than ``max_draw_age_days``) -> data is behind;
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
    expected_next_draw_date = ""
    overdue_due_date = ""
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
        due_dt, expected_next_draw_date = _freshness_due_dates(draw_dt, max_draw_age_days)
        overdue_due_date = due_dt.date().isoformat()
        if reference > due_dt:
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
        "expected_next_draw_date": expected_next_draw_date,
        "overdue_due_date": overdue_due_date,
        "checked_at": checked_at,
        "check_age_seconds": check_age_seconds,
        "sync_at": str(state.get("last_sync_at") or ""),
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
    conn.maybe_commit()


def get_freshness_state(conn: sqlite3.Connection) -> Dict[str, str]:
    return {
        key: value
        for key in FRESHNESS_STATE_KEYS
        if (value := get_model_state(conn, key)) is not None
    }


def cmd_audit_issues(args: argparse.Namespace) -> None:
    if not database_exists(args.db):
        raise FileNotFoundError(f"Parquet database not found: {args.db}")
    conn = connect_db(args.db)
    try:
        init_db(conn)
        report: Dict[str, object] = audit_issue_continuity(conn)
        report["sql_audit"] = audit_legacy_tables(conn, strict=True, limit=int(args.sql_limit))
        if args.probe_sources:
            report["source_probes"] = probe_data_sources()
    finally:
        conn.close()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    anomalies = report.get("anomalies") or []
    sql_issues = report.get("sql_audit") or []
    if anomalies or sql_issues:
        raise RuntimeError(
            f"Issue audit failed: {len(anomalies)} continuity anomalies, "
            f"{len(sql_issues)} SQL audit issues"
        )


def cmd_freshness(args: argparse.Namespace) -> None:
    if not database_exists(args.db):
        raise FileNotFoundError(f"Parquet database not found: {args.db}")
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
        record = DrawRecord(issue_no=issue_no, draw_date=draw_date, numbers=numbers, special_number=special)
        try:
            validate_draw_record(record)
        except ValueError:
            continue
        out.append(record)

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
        record = DrawRecord(issue_no=issue_no, draw_date=draw_date, numbers=numbers, special_number=extra)
        try:
            validate_draw_record(record)
        except ValueError:
            continue
        out.append(record)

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
    github_dataset_url: str = GITHUB_DATASET_API_DEFAULT,
    prefer_full_history: bool = False,
) -> Tuple[List[DrawRecord], str, str]:
    errors: List[str] = []

    def github_fallback() -> Tuple[List[DrawRecord], str, str]:
        if not github_dataset_url.strip():
            raise RuntimeError("github dataset disabled")
        records = fetch_github_dataset_records(github_dataset_url)
        if not records:
            raise RuntimeError("github dataset parsed 0 records")
        return records, "github_dataset_api", github_dataset_url

    # Empty-database bootstrap wants the widest history available. Current-year
    # sources (lottery.hk 137 rows) would silently cap history, so try the
    # public full-history dataset first unless the caller opts out.
    if prefer_full_history:
        try:
            return github_fallback()
        except Exception as exc:
            errors.append(f"github dataset failed: {exc}")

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

    if not prefer_full_history:
        try:
            return github_fallback()
        except Exception as exc:
            errors.append(f"github dataset failed: {exc}")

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


def sync_from_records(conn: sqlite3.Connection, records: List[DrawRecord], source: str) -> Tuple[int, int, int]:
    if records:
        date_counts: Dict[str, int] = {}
        for r in records:
            if r.draw_date:
                date_counts[r.draw_date] = date_counts.get(r.draw_date, 0) + 1
        dup_dates = sorted(date for date, count in date_counts.items() if count > 1)
        if dup_dates:
            print(
                f"Warning: {source} contains duplicate draw dates "
                f"({len(dup_dates)}): {', '.join(dup_dates[:10])}"
            )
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
    conn.maybe_commit()
    return len(records), inserted, updated


def has_any_draw(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT 1 FROM draws LIMIT 1").fetchone()
    return row is not None


def audit_issue_continuity(conn: sqlite3.Connection) -> Dict[str, object]:
    """Full-dataset issue integrity audit (format/order/continuity/quality).

    Read-only. Complements ``audit_legacy_tables`` (SQL row invariants) with
    sequence-level checks that are awkward in pure SQL: per-year continuity,
    issue/date ordering, year-prefix vs draw-date consistency, duplicate draw
    dates and canonical number order. Returns a JSON-ready report; a healthy
    database yields an empty ``anomalies`` list.
    """
    rows = conn.execute(
        "SELECT issue_no, draw_date, numbers_json, special_number FROM draws "
        "ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall()
    anomalies: List[str] = []
    issue_counts: Dict[str, int] = {}
    date_map: Dict[str, List[str]] = {}
    by_year: Dict[str, List[int]] = {}
    prev_key: Optional[int] = None
    prev_date = ""
    invalid_format = 0
    order_violations = 0
    date_order_violations = 0
    year_mismatches = 0
    invalid_numbers = 0
    non_canonical_order = 0
    first_issue = ""
    last_issue = ""
    for row in rows:
        issue = str(row["issue_no"])
        date_text = str(row["draw_date"] or "")
        if not first_issue:
            first_issue = issue
        last_issue = issue
        parsed = parse_issue(issue)
        if parsed is None:
            invalid_format += 1
            anomalies.append(f"{issue}: invalid issue format")
            continue
        year_s, seq, _ = parsed
        by_year.setdefault(year_s, []).append(seq)
        issue_counts[issue] = issue_counts.get(issue, 0) + 1
        if date_text:
            date_map.setdefault(date_text, []).append(issue)
            date_year = date_text[:4]
            if len(year_s) == 2 and date_year.isdigit() and int(date_year) % 100 != int(year_s):
                year_mismatches += 1
                anomalies.append(f"{issue}: year prefix {year_s} mismatches draw date {date_text}")
        key = issue_sort_key(issue)
        if key is not None:
            if prev_key is not None and key <= prev_key:
                order_violations += 1
                anomalies.append(f"{issue}: issue order violation (previous sort key {prev_key})")
            prev_key = key
        if prev_date and date_text and date_text < prev_date:
            date_order_violations += 1
            anomalies.append(f"{issue}: draw date {date_text} earlier than previous {prev_date}")
        if date_text:
            prev_date = date_text
        try:
            numbers = [int(x) for x in json.loads(row["numbers_json"])]
            special = int(row["special_number"])
        except (TypeError, ValueError):
            numbers, special = [], 0
        if (
            len(numbers) != 6
            or len(set(numbers)) != 6
            or any(not (1 <= n <= 49) for n in numbers)
            or not (1 <= special <= 49)
            or special in numbers
        ):
            invalid_numbers += 1
            anomalies.append(f"{issue}: invalid numbers/special")
        elif numbers != sorted(numbers):
            non_canonical_order += 1
    dup_issues = sorted(issue for issue, count in issue_counts.items() if count > 1)
    for issue in dup_issues:
        anomalies.append(f"{issue}: duplicate issue ({issue_counts[issue]} rows)")
    dup_dates = {date: issues for date, issues in sorted(date_map.items()) if len(issues) > 1}
    for date, issues in dup_dates.items():
        anomalies.append(f"{date}: duplicate draw date ({', '.join(issues)})")
    missing_by_year: Dict[str, List[int]] = {}
    for year in sorted(by_year):
        seqs = sorted(by_year[year])
        present = set(seqs)
        missing = [seq for seq in range(1, max(seqs) + 1) if seq not in present]
        if missing:
            missing_by_year[year] = missing
        for seq in missing:
            anomalies.append(f"{year}/{seq:03d}: missing issue")
    return {
        "total": len(rows),
        "first_issue": first_issue,
        "last_issue": last_issue,
        "anomalies": anomalies,
        "stats": {
            "invalid_issue_format": invalid_format,
            "duplicate_issues": dup_issues,
            "duplicate_draw_dates": dup_dates,
            "missing_issues_by_year": missing_by_year,
            "issue_order_violations": order_violations,
            "date_order_violations": date_order_violations,
            "year_prefix_mismatches": year_mismatches,
            "invalid_number_records": invalid_numbers,
            "non_canonical_number_order": non_canonical_order,
        },
    }


def probe_data_sources(
    *,
    official_url: str = OFFICIAL_URL_DEFAULT,
    third_party_urls: Sequence[str] = THIRD_PARTY_URLS_DEFAULT,
    third_party_max_pages: int = THIRD_PARTY_MAX_PAGES_DEFAULT,
    marksix6_url: str = MARKSIX6_URL_DEFAULT,
    lottery_hk_url: str = LOTTERY_HK_URL_DEFAULT,
    github_dataset_url: str = GITHUB_DATASET_API_DEFAULT,
) -> List[Dict[str, object]]:
    """Health-check every configured remote source (availability + coverage).

    Network-facing helper for ``audit-issues --probe-sources`` and external
    monitoring; never raises, failed sources are reported with their error.
    """
    probes: List[Dict[str, object]] = []

    def probe(name: str, url: str, fetch) -> None:
        entry: Dict[str, object] = {"source": name, "url": url}
        try:
            records = fetch()
            entry.update(
                {
                    "status": "ok",
                    "count": len(records),
                    "first": records[0].issue_no if records else "",
                    "first_draw_date": records[0].draw_date if records else "",
                    "last": records[-1].issue_no if records else "",
                    "last_draw_date": records[-1].draw_date if records else "",
                }
            )
        except Exception as exc:  # noqa: BLE001 - probing must not raise
            entry.update({"status": "error", "error": f"{type(exc).__name__}: {exc}"})
        probes.append(entry)

    if github_dataset_url.strip():
        probe(
            "github_dataset_api",
            github_dataset_url,
            lambda: fetch_github_dataset_records(github_dataset_url),
        )
    if lottery_hk_url.strip():
        probe("lottery_hk_api", lottery_hk_url, lambda: fetch_lottery_hk_records(lottery_hk_url))
    if marksix6_url.strip():
        probe("marksix6_api", marksix6_url, lambda: fetch_marksix6_records(marksix6_url))
    if official_url.strip():
        probe(
            "official_api",
            official_url,
            lambda: fetch_records_from_url(
                official_url, "official source", third_party_max_pages=third_party_max_pages
            ),
        )
    for idx, url in enumerate(third_party_urls):
        if url.strip():
            probe(
                f"third_party_api_{idx + 1}",
                url,
                lambda url=url, idx=idx: fetch_records_from_url(
                    url, f"third-party source #{idx + 1}", third_party_max_pages=third_party_max_pages
                ),
            )
    return probes


def parse_issue(issue_no: str) -> Optional[Tuple[str, int, int]]:
    parts = issue_no.split("/")
    if len(parts) != 2:
        return None
    year_s, seq_s = parts
    if not (year_s.isdigit() and seq_s.isdigit()):
        return None
    if len(year_s) not in (2, 4) or len(seq_s) != 3:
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
    """Omission count per number. ``draws[0]`` is the most recent draw."""
    omission = {n: float(len(draws) + 1) for n in ALL_NUMBERS}
    for i, draw in enumerate(draws):
        for n in draw:
            omission[n] = min(omission[n], float(i + 1))
    return omission


def _momentum_map(draws: List[List[int]]) -> Dict[int, float]:
    """Recency-weighted appearance score. ``draws[0]`` is the most recent draw."""
    m = {n: 0.0 for n in ALL_NUMBERS}
    for i, draw in enumerate(draws):
        w = 1.0 / (1.0 + i)
        for n in draw:
            m[n] += w
    return m


def _pair_affinity_map(draws: List[List[int]], window: int = 200) -> Dict[int, float]:
    """Co-occurrence affinity with the most recent draw, independent of frequency.

    For each number n this measures how often n appears alongside numbers from
    the latest draw (``draws[0]``), as a smoothed lift over the expected overlap
    given the window. Dividing by n's own appearance count removes the pure
    frequency component, so the signal is not collinear with ``frequency``.
    ``draws[0]`` must be the most recent draw.
    """
    w = draws[:window]
    if len(w) < 2:
        return {n: 0.0 for n in ALL_NUMBERS}
    recent = set(w[0])
    if not recent:
        return {n: 0.0 for n in ALL_NUMBERS}
    expected = 5.0 * len(recent) / 48.0
    appearances = {n: 0 for n in ALL_NUMBERS}
    co = {n: 0.0 for n in ALL_NUMBERS}
    for draw in w[1:]:
        s = set(draw)
        overlap = float(len(s & recent))
        for n in s:
            appearances[n] += 1
            co[n] += overlap - (1.0 if n in recent else 0.0)
    smooth = 5.0
    return {
        n: ((co[n] + smooth * expected) / (appearances[n] + smooth)) / expected
        for n in ALL_NUMBERS
    }


def _zone_cold_map(draws: List[List[int]], window: int = 80) -> Dict[int, float]:
    """Zone coldness map: positive values mean fewer appearances in the window.

    ``draws[0]`` is the most recent draw. The business semantics are deliberately
    "cold zone" (positive ``w_zone`` tilts toward under-represented zones), not
    "heat"; keep the sign explicit when tuning configs.
    """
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


# Backwards-compatible alias for callers that still use the old name. The
# returned values are zone *coldness* scores (see _zone_cold_map).
_zone_heat_map = _zone_cold_map


def _odd_even_ok(numbers: Sequence[int]) -> bool:
    odd_count = sum(1 for x in numbers if x % 2 == 1)
    return not (len(numbers) >= 4 and (odd_count == 0 or odd_count == len(numbers)))


def _zone_limit_ok(numbers: Sequence[int]) -> bool:
    zone_counts: Dict[int, int] = {}
    for x in numbers:
        z = min(4, (x - 1) // 10)
        zone_counts[z] = zone_counts.get(z, 0) + 1
    return not any(c >= 4 for c in zone_counts.values())


def _satisfies_constraints(numbers: Sequence[int]) -> bool:
    """Full pick validity: 6 unique numbers, parity, zone and sum range."""
    if len(numbers) != 6 or len(set(numbers)) != 6:
        return False
    if not _odd_even_ok(numbers) or not _zone_limit_ok(numbers):
        return False
    return 95 <= sum(numbers) <= 205


def _pick_top_six(
    scores: Dict[int, float],
    reason: str,
    diagnostics: Optional[Dict[str, object]] = None,
) -> List[Tuple[int, int, float, str]]:
    """Pick six numbers under parity, zone and sum constraints.

    Score order follows score descending. If the sum leaves [95, 205], search
    the bounded top-N candidate pool for the highest-total feasible combination
    and compare with the legacy single/double replacement so the chosen feasible
    set is never worse than the previous implementation. ``diagnostics`` records
    ``constraint_score_loss`` (unconstrained top-6 total minus the chosen total).
    """
    if len(scores) < 6:
        raise ValueError(f"_pick_top_six requires at least 6 scored numbers, got {len(scores)}")
    ranked = sorted(scores.items(), key=lambda x: (-x[1], x[0]))
    unconstrained_total = sum(s for _, s in ranked[:6])

    picked: List[Tuple[int, float]] = []

    def backtrack(start: int) -> bool:
        if len(picked) == 6:
            return True
        for idx in range(start, len(ranked)):
            n, s = ranked[idx]
            proposal = [pn for pn, _ in picked] + [n]
            if not _odd_even_ok(proposal) or not _zone_limit_ok(proposal):
                continue
            picked.append((n, s))
            if backtrack(idx + 1):
                return True
            picked.pop()
        return False

    if not backtrack(0):
        # Constraint-feasible sets always exist for 1..49; this is a defensive
        # guard for non-standard score maps.
        raise ValueError("Unable to select 6 numbers satisfying parity/zone constraints")

    # Sum range adjustment: bounded optimal search over the top-N candidates,
    # with the legacy replacement kept as a guaranteed lower bound.
    top6 = [n for n, _ in picked]
    if not (95 <= sum(top6) <= 205):
        score_by_num = dict(scores)
        picked_set = set(top6)
        alternatives = [n for n, _ in ranked if n not in picked_set]
        replacement: Optional[Dict[int, int]] = None
        # Single replacement, trying lowest-score slots first.
        for i in sorted(range(6), key=lambda idx: (score_by_num[top6[idx]], top6[idx])):
            for alt_n in alternatives:
                candidate = list(top6)
                candidate[i] = alt_n
                if _satisfies_constraints(candidate):
                    replacement = {i: alt_n}
                    break
            if replacement:
                break
        # Double replacement if a single swap cannot satisfy all constraints.
        if replacement is None:
            slots = sorted(range(6), key=lambda idx: (score_by_num[top6[idx]], top6[idx]))
            for a_idx in range(len(slots)):
                for b_idx in range(a_idx + 1, len(slots)):
                    i, j = slots[a_idx], slots[b_idx]
                    for alt_a in alternatives:
                        for alt_b in alternatives:
                            if alt_a == alt_b:
                                continue
                            candidate = list(top6)
                            candidate[i] = alt_a
                            candidate[j] = alt_b
                            if _satisfies_constraints(candidate):
                                replacement = {i: alt_a, j: alt_b}
                                break
                        if replacement:
                            break
                    if replacement:
                        break
                if replacement:
                    break
        legacy_picked = list(picked)
        if replacement:
            for slot, alt_n in replacement.items():
                legacy_picked[slot] = (alt_n, score_by_num[alt_n])
        else:
            LOGGER.warning(
                "Sum-range adjustment failed without breaking parity/zone constraints (sum=%d)",
                sum(top6),
            )
        legacy_total = sum(s for _, s in legacy_picked)

        pool = ranked[:PICK_TOP_N_CANDIDATES]
        n_pool = len(pool)
        prefix_score = [0.0]
        for _, score in pool:
            prefix_score.append(prefix_score[-1] + score)
        # Tight bounds for pruning: achievable score and min/max number sum.
        min_sum = [[math.inf] * 7 for _ in range(n_pool + 1)]
        max_sum = [[-math.inf] * 7 for _ in range(n_pool + 1)]
        for start in range(n_pool):
            suffix = sorted(n for n, _ in pool[start:])
            for k in range(1, min(6, n_pool - start) + 1):
                min_sum[start][k] = sum(suffix[:k])
                max_sum[start][k] = sum(suffix[-k:])
        best_total = -math.inf
        best_key: Optional[Tuple[int, ...]] = None
        best_combo: Optional[List[Tuple[int, float]]] = None

        def search(
            start: int,
            chosen: List[Tuple[int, float]],
            score_sum: float,
            num_sum: int,
            odd_count: int,
            zones: List[int],
        ) -> None:
            nonlocal best_total, best_key, best_combo
            remaining = 6 - len(chosen)
            if remaining == 0:
                if 95 <= num_sum <= 205 and 2 <= odd_count <= 4 and max(zones) < 4:
                    key = tuple(sorted(n for n, _ in chosen))
                    if score_sum > best_total + 1e-12 or (
                        abs(score_sum - best_total) <= 1e-12
                        and (best_key is None or key < best_key)
                    ):
                        best_total = score_sum
                        best_key = key
                        best_combo = list(chosen)
                return
            if start + remaining > n_pool:
                return
            score_bound = prefix_score[start + remaining] - prefix_score[start]
            if best_combo is not None and score_sum + score_bound <= best_total + 1e-12:
                return
            if num_sum + min_sum[start][remaining] > 205 or num_sum + max_sum[start][remaining] < 95:
                return
            for idx in range(start, n_pool - remaining + 1):
                n, s = pool[idx]
                zone = min(4, (n - 1) // 10)
                chosen.append((n, s))
                zones[zone] += 1
                search(idx + 1, chosen, score_sum + s, num_sum + n, odd_count + (n & 1), zones)
                zones[zone] -= 1
                chosen.pop()

        search(0, [], 0.0, 0, 0, [0, 0, 0, 0, 0])
        picked = best_combo if best_combo is not None and best_total >= legacy_total - 1e-12 else legacy_picked

    loss = max(0.0, unconstrained_total - sum(s for _, s in picked))
    if diagnostics is not None:
        diagnostics["constraint_score_loss"] = round(loss, 8)
        diagnostics["constraint_adjusted"] = loss > 1e-12
        diagnostics["constraint_search_pool"] = PICK_TOP_N_CANDIDATES

    # Final ordering is score-descending so rank reflects the actual score map.
    final = sorted(picked, key=lambda item: (-item[1], item[0]))[:6]
    suffix = f" 约束损失={loss:.4f}" if loss > 1e-12 else ""
    return [
        (n, idx + 1, s, f"{reason} score={s:.4f}{suffix}")
        for idx, (n, s) in enumerate(final)
    ]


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


@dataclass(frozen=True)
class StrategySpec:
    """Single source of truth for a strategy's routing and base config."""

    id: str
    kind: str  # weighted | ensemble | adaptive | adaptive_ensemble
    config: Optional[Dict[str, float]] = None
    uses_mined: bool = False
    uses_adaptive: bool = False

    @property
    def label(self) -> str:
        return STRATEGY_LABELS.get(self.id, self.id)


# Base strategy configs live only here; ensembles, diagnostics and validation
# scripts derive their member configs from this registry.
_BASE_STRATEGY_CONFIGS: Dict[str, Dict[str, float]] = {
    "balanced_v1": {
        "window": 80.0,
        "w_freq": 0.40,
        "w_omit": 0.30,
        "w_mom": 0.20,
        "w_pair": 0.05,
        "w_zone": 0.05,
    },
    "hot_v1": {"window": 80.0, "w_freq": 0.8, "w_omit": 0.0, "w_mom": 0.2},
    "cold_rebound_v1": {"window": 80.0, "w_freq": 0.0, "w_omit": 0.7, "w_mom": 0.3},
    "momentum_v1": {"window": 80.0, "w_freq": 0.1, "w_omit": 0.0, "w_mom": 0.9},
}
STRATEGY_SPECS: Dict[str, StrategySpec] = {
    "balanced_v1": StrategySpec("balanced_v1", "weighted", dict(_BASE_STRATEGY_CONFIGS["balanced_v1"])),
    "hot_v1": StrategySpec("hot_v1", "weighted", dict(_BASE_STRATEGY_CONFIGS["hot_v1"])),
    "cold_rebound_v1": StrategySpec(
        "cold_rebound_v1", "weighted", dict(_BASE_STRATEGY_CONFIGS["cold_rebound_v1"])
    ),
    "momentum_v1": StrategySpec("momentum_v1", "weighted", dict(_BASE_STRATEGY_CONFIGS["momentum_v1"])),
    "ensemble_v2": StrategySpec("ensemble_v2", "ensemble", uses_mined=True),
    "pattern_mined_v1": StrategySpec("pattern_mined_v1", "weighted", uses_mined=True),
    ADAPTIVE_STRATEGY_ID: StrategySpec(ADAPTIVE_STRATEGY_ID, "adaptive", uses_adaptive=True),
    ADAPTIVE_ENSEMBLE_STRATEGY_ID: StrategySpec(
        ADAPTIVE_ENSEMBLE_STRATEGY_ID,
        "adaptive_ensemble",
        uses_mined=True,
        uses_adaptive=True,
    ),
}


def get_strategy_spec(strategy: str) -> StrategySpec:
    try:
        return STRATEGY_SPECS[strategy]
    except KeyError as exc:
        raise ValueError(f"Unknown strategy: {strategy}") from exc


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


def _compute_feature_maps(
    draws: List[List[int]],
    window_size: int,
) -> Dict[str, Dict[int, float]]:
    """Compute normalized feature maps for one window size.

    Data contract: ``draws`` must be ordered newest-first (``draws[0]`` is the
    most recent draw before the target issue).
    """
    window = draws[: max(20, window_size)]
    return {
        "freq": _normalize(_freq_map(window)),
        "omission": _normalize(_omission_map(window)),
        "momentum": _normalize(_momentum_map(window)),
        "pair": _normalize(_pair_affinity_map(window, window=min(200, len(window)))),
        "zone": _normalize(_zone_cold_map(window, window=min(80, len(window)))),
    }


def _weighted_score_map(
    features: Dict[str, Dict[int, float]],
    config: Dict[str, float],
) -> Dict[int, float]:
    """Combine precomputed normalized feature maps with a weight config.

    Single implementation shared by ``_apply_weight_config`` (live/backtest)
    and analyze_ensemble / analyze_vote validation so the score formula
    cannot drift between production and analysis.
    """
    freq = features["freq"]
    omission = features["omission"]
    momentum = features["momentum"]
    pair = features["pair"]
    zone = features["zone"]

    w_freq = float(config.get("w_freq", 0.45))
    w_omit = float(config.get("w_omit", 0.35))
    w_mom = float(config.get("w_mom", 0.20))
    w_pair = float(config.get("w_pair", 0.00))
    w_zone = float(config.get("w_zone", 0.00))

    return {
        n: (
            freq[n] * w_freq
            + omission[n] * w_omit
            + momentum[n] * w_mom
            + pair[n] * w_pair
            + zone[n] * w_zone
        )
        for n in ALL_NUMBERS
    }


def _apply_weight_config(
    draws: List[List[int]],
    config: Dict[str, float],
    reason: str,
    feature_cache: Optional[Dict[int, Dict[str, Dict[int, float]]]] = None,
    diagnostics: Optional[Dict[str, object]] = None,
) -> Tuple[List[Tuple[int, int, float, str]], int, float, Dict[int, float]]:
    """Weighted strategy over newest-first history (``draws[0]`` = latest draw).

    ``feature_cache`` optionally maps a window size to precomputed feature maps
    for the same newest-first history, so multiple strategies / configs on one
    issue share the feature work without changing results.
    """
    window_size = int(config.get("window", 80))
    if feature_cache is not None and window_size in feature_cache:
        features = feature_cache[window_size]
    else:
        features = _compute_feature_maps(draws, window_size)
        if feature_cache is not None:
            feature_cache[window_size] = features

    scores = _weighted_score_map(features, config)

    main_picks = _pick_top_six(scores, reason, diagnostics=diagnostics)
    main_set = {n for n, _, _, _ in main_picks}
    special_candidates = [(n, s) for n, s in sorted(scores.items(), key=lambda x: (-x[1], x[0])) if n not in main_set]
    if not special_candidates:
        special_candidates = [(n, s) for n, s in sorted(scores.items(), key=lambda x: (-x[1], x[0]))]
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
    feature_cache: Dict[Tuple[int, int], Dict[str, Dict[int, float]]] = {}
    for i in range(start, end):
        for w in windows:
            hist_start = max(0, i - w)
            history_desc = [parsed_main[j] for j in range(i - 1, hist_start - 1, -1)]
            if len(history_desc) < min_history:
                continue
            key = (i, len(history_desc))
            features = feature_cache.get(key)
            if features is None:
                features = _compute_feature_maps(history_desc, w)
                feature_cache[key] = features
            freq = features["freq"]
            omission = features["omission"]
            momentum = features["momentum"]
            pair = features["pair"]
            zone = features["zone"]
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
    n_folds = max(1, folds)
    span = max(1, len(rows) - start)
    accum = {k: [[0.0, 0] for _ in range(n_folds)] for k in range(len(candidates))}

    def _accumulate(i: int, cid: int, score_map: Dict[int, float]) -> None:
        picks = _pick_top_six(score_map, "规律挖掘")
        picked_main = [n for n, _, _, _ in picks]
        main_set = set(picked_main)
        special_candidates = [
            (n, s)
            for n, s in sorted(score_map.items(), key=lambda x: (-x[1], x[0]))
            if n not in main_set
        ]
        if not special_candidates:
            special_candidates = sorted(score_map.items(), key=lambda x: (-x[1], x[0]))
        special = special_candidates[0][0]
        hit_count = len([n for n in picked_main if n in set(parsed_main[i])])
        special_hit = 1 if int(special) == parsed_special[i] else 0
        fold = min(n_folds - 1, (i - start) * n_folds // span)
        cell = accum[cid][fold]
        cell[0] += hit_count / 6.0 + float(candidates[cid].get("special_bonus", 0.0)) * special_hit
        cell[1] += 1

    try:
        con.register("features", df_features)
        con.register("configs", df_configs)
        cursor = con.execute(
            """
            SELECT f.i, c.cid, f.n,
                   f.freq * c.w_freq + f.omit * c.w_omit + f.mom * c.w_mom
                   + f.pair * c.w_pair + f.zone * c.w_zone AS score
            FROM features f
            JOIN configs c ON f.w = c.window
            ORDER BY f.i, c.cid, f.n
            """
        )
        current_key: Optional[Tuple[int, int]] = None
        score_map: Dict[int, float] = {}
        while True:
            chunk_rows = cursor.fetchmany(20_000)
            if not chunk_rows:
                break
            for row_i, row_cid, row_n, row_score in chunk_rows:
                key = (int(row_i), int(row_cid))
                if key != current_key:
                    if current_key is not None:
                        _accumulate(current_key[0], current_key[1], score_map)
                    current_key = key
                    score_map = {}
                score_map[int(row_n)] = float(row_score)
        if current_key is not None:
            _accumulate(current_key[0], current_key[1], score_map)
    finally:
        con.close()

    return _finalize_fold_scores(accum, folds)


def _python_candidate_scores(
    rows: Sequence[sqlite3.Row],
    candidates: List[Dict[str, float]],
    min_history: int = 20,
    eval_span: int = 500,
    folds: int = 1,
):
    """Pure-Python fallback/reference using a shared per-(issue, window) cache."""
    start = max(min_history, len(rows) - eval_span)
    parsed_main = [json.loads(r["numbers_json"]) for r in rows]
    parsed_special = [int(r["special_number"]) for r in rows]
    n_folds = max(1, folds)
    span = max(1, len(rows) - start)
    windows = sorted({int(c["window"]) for c in candidates})
    features: Dict[Tuple[int, int], Optional[Dict[str, Dict[int, float]]]] = {}
    for i in range(start, len(rows)):
        for w in windows:
            hist_start = max(0, i - w)
            history_desc = [parsed_main[j] for j in range(i - 1, hist_start - 1, -1)]
            if len(history_desc) < min_history:
                features[(i, w)] = None
            else:
                features[(i, w)] = _compute_feature_maps(history_desc, w)

    accum = {k: [[0.0, 0] for _ in range(n_folds)] for k in range(len(candidates))}
    for k, cfg in enumerate(candidates):
        w = int(cfg["window"])
        w_freq = float(cfg["w_freq"])
        w_omit = float(cfg["w_omit"])
        w_mom = float(cfg["w_mom"])
        w_pair = float(cfg["w_pair"])
        w_zone = float(cfg["w_zone"])
        bonus = float(cfg.get("special_bonus", 0.0))
        for i in range(start, len(rows)):
            feat = features.get((i, w))
            if feat is None:
                continue
            freq, omission, momentum = feat["freq"], feat["omission"], feat["momentum"]
            pair, zone = feat["pair"], feat["zone"]
            score_map = {
                n: freq[n] * w_freq + omission[n] * w_omit + momentum[n] * w_mom
                + pair[n] * w_pair + zone[n] * w_zone
                for n in ALL_NUMBERS
            }
            picks = _pick_top_six(score_map, "规律挖掘")
            picked_main = [n for n, _, _, _ in picks]
            main_set = set(picked_main)
            special_candidates = [
                (n, s)
                for n, s in sorted(score_map.items(), key=lambda x: (-x[1], x[0]))
                if n not in main_set
            ]
            if not special_candidates:
                special_candidates = sorted(score_map.items(), key=lambda x: (-x[1], x[0]))
            special = special_candidates[0][0]
            win_main = set(parsed_main[i])
            hit_count = len([n for n in picked_main if n in win_main])
            special_hit = 1 if int(special) == parsed_special[i] else 0
            fold = min(n_folds - 1, (i - start) * n_folds // span)
            cell = accum[k][fold]
            cell[0] += hit_count / 6.0 + bonus * special_hit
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
    gain_var = 0.0
    if len(gains) >= 2:
        gain_var = sum((g - mean_gain) ** 2 for g in gains) / (len(gains) - 1)
        se = math.sqrt(gain_var / len(gains))
        z = mean_gain / se if se > 0 else (math.copysign(PAIRED_EXACT_Z, mean_gain) if mean_gain else 0.0)
    else:
        z = 0.0
    gain_std = math.sqrt(gain_var)
    # P1-1: require all OOS folds to gain in the same direction and keep fold
    # dispersion bounded; a single lucky fold must not adopt a mined config.
    stable = bool(gains) and all(g > 0 for g in gains) and gain_std <= MINED_MAX_OOS_GAIN_STD
    adopted = bool(mean_gain > 0 and z >= MINED_SELECTION_Z and folds >= 3 and stable)
    cfg = candidates[final_pick] if adopted else _default_mined_config()
    if adopted:
        verdict = "样本外显著且折间稳定，采用挖掘配置"
    elif not stable:
        verdict = "样本外折间不稳定，无样本外证据，回退默认配置"
    else:
        verdict = "无样本外证据，回退默认配置"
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
        "stable": stable,
        "oos_gain_std": gain_std,
        "stability_threshold": MINED_MAX_OOS_GAIN_STD,
        "oos_gains": [round(g, 6) for g in gains],
        "chosen_per_fold": chosen,
        "verdict": verdict,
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

    # DuckDB is optional: fall back to the pure-Python path when the backend is
    # unavailable or fails for dependency/resource reasons. Unexpected data
    # errors still propagate so corrupt inputs are never silently masked.
    scoring_engine = "duckdb"
    fallback_reason = ""
    try:
        scores = _duckdb_candidate_scores(rows, candidates, min_history, eval_span, folds=folds)
    except (ImportError, ModuleNotFoundError) as exc:
        scoring_engine, fallback_reason = "python", str(exc)
        scores = _python_candidate_scores(rows, candidates, min_history, eval_span, folds=folds)
    except Exception as exc:
        module_root = type(exc).__module__.split(".")[0]
        if module_root in ("duckdb", "pandas", "pyarrow") or isinstance(exc, MemoryError):
            scoring_engine = "python"
            fallback_reason = f"{type(exc).__name__}: {exc}"
            LOGGER.warning("Mining DuckDB backend failed (%s); falling back to Python", fallback_reason)
            scores = _python_candidate_scores(rows, candidates, min_history, eval_span, folds=folds)
        else:
            raise

    # Tolerate a 1-D return from patched/legacy scorers (single fold).
    if scores and not isinstance(scores[0], (list, tuple)):
        scores = [[float(s)] for s in scores]
        folds = 1
    cfg, diag = _select_mined_config(candidates, scores, folds, baseline_idx)
    diag["eval_issues"] = eval_span
    diag["scoring_engine"] = scoring_engine
    diag["candidate_version"] = MINED_CANDIDATE_VERSION
    if fallback_reason:
        diag["fallback_reason"] = fallback_reason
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


def _mined_refit_boundary(rows: Sequence[sqlite3.Row]) -> Tuple[int, str]:
    """Return (training length, through_issue) for the shared 50-issue bucket.

    Both live prediction and backtest use the same rule: train on the first
    ``(len(rows)//50)*50`` draws, so a config is refit only when a new draw
    crosses a 50-issue boundary.
    """
    refit_count = (len(rows) // MINED_CONFIG_REBUILD_INTERVAL) * MINED_CONFIG_REBUILD_INTERVAL
    through_issue = ""
    if refit_count > 0:
        row = rows[refit_count - 1]
        try:
            through_issue = str(row["issue_no"])
        except (KeyError, IndexError, TypeError):
            through_issue = ""
    return refit_count, through_issue


def ensure_mined_pattern_config(conn: sqlite3.Connection, force: bool = False) -> Dict[str, float]:
    rows = _draws_ordered_asc(conn)
    refit_count, through_issue = _mined_refit_boundary(rows)
    cache_meta = {
        "through_issue": through_issue,
        "refit_count": refit_count,
        "candidate_version": MINED_CANDIDATE_VERSION,
        "key": MINED_CONFIG_KEY,
    }
    if not force:
        cached = get_model_state(conn, MINED_CONFIG_KEY)
        if cached:
            try:
                obj = json.loads(cached)
                if (
                    isinstance(obj, dict)
                    and obj.get("through_issue") == through_issue
                    and obj.get("refit_count") == refit_count
                    and obj.get("candidate_version") == MINED_CANDIDATE_VERSION
                    and obj.get("key") == MINED_CONFIG_KEY
                ):
                    cfg = obj.get("config")
                    if isinstance(cfg, dict):
                        return cfg
            except (TypeError, ValueError):
                pass

    if refit_count < 120:
        cfg = _default_mined_config()
        diag: Dict[str, object] = {
            "folds": 0,
            "adopted": False,
            "verdict": "历史不足，使用默认配置",
            "training_issues": refit_count,
        }
    else:
        try:
            result = mined_config_for_history(rows, with_diagnostics=True)
            if isinstance(result, tuple):
                cfg, diag = result
            else:  # patched/legacy shim returning only the config
                cfg, diag = result, {}
            if not isinstance(diag, dict):
                diag = {}
        except Exception as exc:
            LOGGER.warning("Mining failed (%s); using default config", exc)
            cfg = _default_mined_config()
            diag = {
                "folds": 0,
                "adopted": False,
                "verdict": f"挖掘失败，回退默认配置: {type(exc).__name__}: {exc}",
                "training_issues": refit_count,
                "error": f"{type(exc).__name__}: {exc}",
            }
    set_model_state(
        conn,
        MINED_CONFIG_KEY,
        json.dumps(
            {**cache_meta, "config": cfg, "diagnostics": diag},
            ensure_ascii=False,
        ),
    )
    conn.maybe_commit()
    return cfg


def cached_mined_config(conn: sqlite3.Connection) -> Dict[str, float]:
    """Read the last persisted mining config without recomputing (read-only)."""
    cached = get_model_state(conn, MINED_CONFIG_KEY)
    if cached:
        try:
            obj = json.loads(cached)
            cfg = obj.get("config") if isinstance(obj, dict) else None
            if isinstance(cfg, dict):
                return {**_default_mined_config(), **cfg}
        except (TypeError, ValueError):
            pass
    return _default_mined_config()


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
    """Live ensemble rule: Borda full-rank vote (single implementation shared)."""
    return _vote_score_by_rule(score_maps, "borda_full")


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


ADAPTIVE_VARIANCE_COEF = 0.15
ADAPTIVE_CONSENSUS_COEF = 0.05
ADAPTIVE_CONSENSUS_THRESHOLD = 0.60


def _adaptive_performance_history(
    conn: sqlite3.Connection,
    target_issue: str,
) -> Dict[str, Dict[str, List[float]]]:
    """Reviewed main/special histories per expert, most recent first.

    P1-3: uses the composite ``(draw_date, issue_no)`` order so two draws on
    the same date neither mask each other nor leak future issues.
    """
    placeholders = ",".join("?" for _ in ADAPTIVE_EXPERT_IDS)
    target = conn.execute(
        "SELECT draw_date FROM draws WHERE issue_no = ?",
        (target_issue,),
    ).fetchone()
    params: List[object] = list(ADAPTIVE_EXPERT_IDS)
    date_filter = ""
    if target:
        date_filter = "AND (d.draw_date < ? OR (d.draw_date = ? AND r.issue_no < ?))"
        params.extend((str(target["draw_date"]), str(target["draw_date"]), target_issue))
    params.append(ADAPTIVE_PERFORMANCE_WINDOW)
    rows = conn.execute(
        f"""
        WITH ranked AS (
          SELECT r.strategy, r.hit_rate, COALESCE(r.special_hit, 0) AS special_hit,
                 d.draw_date, r.issue_no,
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
        SELECT strategy, hit_rate, special_hit, draw_date, issue_no
        FROM ranked
        WHERE recency <= ?
        """,
        params,
    ).fetchall()

    # Deterministic composite sort; issue_sort_key guards zero-padding widths.
    rows = sorted(
        rows,
        key=lambda row: (
            str(row["draw_date"]),
            issue_sort_key(str(row["issue_no"])) or -1,
            str(row["issue_no"]),
        ),
        reverse=True,
    )
    history: Dict[str, Dict[str, List[float]]] = {
        "main": {strategy: [] for strategy in ADAPTIVE_EXPERT_IDS},
        "special": {strategy: [] for strategy in ADAPTIVE_EXPERT_IDS},
    }
    for row in rows:
        strategy = str(row["strategy"])
        if len(history["main"][strategy]) >= ADAPTIVE_PERFORMANCE_WINDOW:
            continue
        history["main"][strategy].append(float(row["hit_rate"]))
        history["special"][strategy].append(float(row["special_hit"]))
    return history


def adaptive_performance_status(
    history: Dict[str, Dict[str, List[float]]],
) -> Dict[str, object]:
    """P1-3: report cold-start status of adaptive performance weights."""
    counts = {strategy: len(history["main"].get(strategy, [])) for strategy in ADAPTIVE_EXPERT_IDS}
    reviewed = min(counts.values()) if counts else 0
    enabled = reviewed >= ADAPTIVE_PERFORMANCE_MIN_REVIEWED
    return {
        "enabled": enabled,
        "reviewed_issues": reviewed,
        "min_required": ADAPTIVE_PERFORMANCE_MIN_REVIEWED,
        "note": "" if enabled else "性能权重未启用，仅一致性权重（复盘样本 <30 期）",
    }


def adaptive_cold_start_report(
    conn: sqlite3.Connection,
    target_issue: Optional[str] = None,
) -> Dict[str, object]:
    """Read-only cold-start status for the target (or latest) issue."""
    if target_issue is None:
        row = conn.execute(
            "SELECT issue_no FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1"
        ).fetchone()
        target_issue = str(row["issue_no"]) if row else ""
    if not target_issue:
        return adaptive_performance_status(
            {"main": {s: [] for s in ADAPTIVE_EXPERT_IDS}, "special": {s: [] for s in ADAPTIVE_EXPERT_IDS}}
        )
    return adaptive_performance_status(_adaptive_performance_history(conn, target_issue))


def _performance_logit(
    values: Sequence[float],
    baseline: float,
    *,
    decay: float = ADAPTIVE_PERFORMANCE_DECAY,
    prior: float = ADAPTIVE_PRIOR_STRENGTH,
) -> float:
    if not values:
        return 0.0
    decay_weights = [decay ** index for index in range(len(values))]
    weight_sum = sum(decay_weights)
    mean = sum(weight * value for weight, value in zip(decay_weights, values)) / weight_sum
    effective_n = weight_sum * weight_sum / sum(weight * weight for weight in decay_weights)
    shrunk_excess = (mean - baseline) * effective_n / (effective_n + prior)
    return max(-1.0, min(1.0, 100.0 * shrunk_excess))


def _adaptive_performance_weights_from_history(
    history: Dict[str, List[float]],
    *,
    metric: str,
    decay: float = ADAPTIVE_PERFORMANCE_DECAY,
    prior: float = ADAPTIVE_PRIOR_STRENGTH,
) -> Dict[str, float]:
    baseline = 6.0 / 49.0 if metric == "main" else 1.0 / 49.0
    logits = {
        strategy: _performance_logit(
            history.get(strategy, []), baseline, decay=decay, prior=prior
        )
        for strategy in ADAPTIVE_EXPERT_IDS
    }
    return _softmax_weights(logits)


def _adaptive_performance_weights(
    conn: sqlite3.Connection,
    target_issue: str,
    metric: str,
) -> Dict[str, float]:
    histories = _adaptive_performance_history(conn, target_issue)
    return _adaptive_performance_weights_from_history(histories[metric], metric=metric)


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
    beta: float = ADAPTIVE_COHERENCE_BETA,
) -> Dict[str, float]:
    mixed = {
        strategy: (1.0 - beta) * performance[strategy] + beta * coherence[strategy]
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


def adaptive_fusion_scores(
    rank_maps: Dict[str, Dict[int, float]],
    weights: Dict[str, float],
    *,
    var_coef: float = ADAPTIVE_VARIANCE_COEF,
    cons_coef: float = ADAPTIVE_CONSENSUS_COEF,
    consensus_threshold: float = ADAPTIVE_CONSENSUS_THRESHOLD,
) -> Dict[int, float]:
    """Pure fusion scoring shared by live prediction and validation scripts."""
    scores: Dict[int, float] = {}
    for number in ALL_NUMBERS:
        mean = sum(weights[s] * rank_maps[s][number] for s in ADAPTIVE_EXPERT_IDS)
        variance = sum(
            weights[s] * (rank_maps[s][number] - mean) ** 2
            for s in ADAPTIVE_EXPERT_IDS
        )
        consensus = sum(
            weights[s]
            for s in ADAPTIVE_EXPERT_IDS
            if rank_maps[s][number] >= consensus_threshold
        )
        scores[number] = mean - var_coef * variance + cons_coef * consensus
    return scores


def generate_adaptive_strategy(
    conn: sqlite3.Connection,
    target_issue: str,
    expert_score_maps: Dict[str, Dict[int, float]],
    diagnostics: Optional[Dict[str, object]] = None,
) -> Tuple[List[Tuple[int, int, float, str]], int, float, Dict[int, float]]:
    rank_maps = {
        strategy: _percentile_rank_map(expert_score_maps[strategy])
        for strategy in ADAPTIVE_EXPERT_IDS
    }
    histories = _adaptive_performance_history(conn, target_issue)
    status = adaptive_performance_status(histories)
    if diagnostics is not None:
        diagnostics["adaptive_performance"] = status
    # P1-3: cold start uses coherence weights only, never claims full adaptation.
    beta = ADAPTIVE_COHERENCE_BETA if status["enabled"] else 1.0
    coherence = _adaptive_coherence_weights(rank_maps)
    main_weights = _combine_adaptive_weights(
        _adaptive_performance_weights_from_history(histories["main"], metric="main"),
        coherence,
        beta=beta,
    )
    special_weights = _combine_adaptive_weights(
        _adaptive_performance_weights_from_history(histories["special"], metric="special"),
        coherence,
        beta=beta,
    )

    scores = adaptive_fusion_scores(rank_maps, main_weights)
    picked = _pick_top_six(
        scores,
        strategy_display_label(ADAPTIVE_STRATEGY_ID, adaptive_status=status),
        diagnostics=diagnostics,
    )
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
    feature_cache: Optional[Dict[int, Dict[str, Dict[int, float]]]] = None,
    diagnostics: Optional[Dict[str, object]] = None,
) -> Tuple[List[Tuple[int, int, float, str]], int, float, Dict[int, float]]:
    member_ids = ("hot_v1", "cold_rebound_v1", "momentum_v1", "balanced_v1")
    member_results = [
        _apply_weight_config(
            draws,
            dict(STRATEGY_SPECS[sid].config or {}),
            STRATEGY_SPECS[sid].label,
            feature_cache=feature_cache,
        )
        for sid in member_ids
    ]
    # P0-1: deduplicate ensemble members by config hash so a non-adopted mined
    # config (identical to balanced_v1) is not counted twice in the vote.
    seen_signatures = {
        _config_signature(dict(STRATEGY_SPECS[sid].config or {})) for sid in member_ids
    }
    mined = mined_cfg or _default_mined_config()
    mined_signature = _config_signature(mined)
    if diagnostics is not None:
        diagnostics["ensemble_member_ids"] = effective_ensemble_member_ids(mined)
    if mined_signature not in seen_signatures:
        member_results.append(
            _apply_weight_config(
                draws,
                mined,
                STRATEGY_SPECS["pattern_mined_v1"].label,
                feature_cache=feature_cache,
            )
        )

    score_maps = [result[3] for result in member_results]
    if adaptive_score_map is not None:
        score_maps.append(adaptive_score_map)

    voted = _rank_vote_score(score_maps)
    picked = _pick_top_six(voted, "集成投票", diagnostics=diagnostics)
    main_set = {n for n, _, _, _ in picked}
    candidates = [
        (n, s)
        for n, s in sorted(voted.items(), key=lambda x: (-x[1], x[0]))
        if n not in main_set
    ]
    if not candidates:
        candidates = sorted(voted.items(), key=lambda x: (-x[1], x[0]))
    special_number, special_score = candidates[0]
    return picked, special_number, special_score, voted


def generate_strategy(
    draws: List[List[int]],
    strategy: str,
    mined_config: Optional[Dict[str, float]] = None,
    adaptive_score_map: Optional[Dict[int, float]] = None,
    feature_cache: Optional[Dict[int, Dict[str, Dict[int, float]]]] = None,
    diagnostics: Optional[Dict[str, object]] = None,
) -> Tuple[List[Tuple[int, int, float, str]], int, float, Dict[int, float]]:
    spec = get_strategy_spec(strategy)
    if spec.kind == "weighted":
        cfg = (
            (mined_config or _default_mined_config())
            if spec.uses_mined
            else dict(spec.config or {})
        )
        return _apply_weight_config(
            draws, cfg, spec.label, feature_cache=feature_cache, diagnostics=diagnostics
        )
    if spec.kind == "ensemble":
        return _ensemble_strategy(
            draws, mined_config, feature_cache=feature_cache, diagnostics=diagnostics
        )
    if spec.kind == "adaptive_ensemble":
        if adaptive_score_map is None:
            raise ValueError("Adaptive ensemble strategy requires the adaptive expert score map")
        return _ensemble_strategy(
            draws,
            mined_config,
            adaptive_score_map=adaptive_score_map,
            feature_cache=feature_cache,
            diagnostics=diagnostics,
        )
    if spec.kind == "adaptive":
        raise ValueError(
            "coherence_adaptive_v3 requires generate_adaptive_strategy with expert score maps"
        )
    raise ValueError(f"Unsupported strategy kind for {strategy}: {spec.kind}")


def load_draw_rows_before_issue(conn: sqlite3.Connection, issue_no: str) -> List[sqlite3.Row]:
    target_key = issue_sort_key(issue_no)
    if target_key is None:
        raise ValueError(f"Invalid issue number: {issue_no}")
    return [
        row
        for row in _draws_ordered_asc(conn)
        if (issue_sort_key(str(row["issue_no"])) or -1) < target_key
    ]


def prune_stale_pending_runs(conn: sqlite3.Connection, target_issue: str) -> int:
    """Drop PENDING runs superseded by ``target_issue`` (e.g. year-end rollover).

    Only parseable issue numbers strictly older than the active target are
    pruned; REVIEWED history and future issues are never touched.
    """
    target_key = issue_sort_key(target_issue)
    if target_key is None:
        return 0
    stale_ids: List[int] = []
    for row in conn.execute(
        "SELECT id, issue_no FROM prediction_runs WHERE status = 'PENDING'"
    ).fetchall():
        key = issue_sort_key(str(row["issue_no"]))
        if key is not None and key < target_key:
            stale_ids.append(int(row["id"]))
    if not stale_ids:
        return 0
    placeholders = ",".join("?" for _ in stale_ids)
    conn.execute(f"DELETE FROM prediction_picks WHERE run_id IN ({placeholders})", stale_ids)
    conn.execute(f"DELETE FROM prediction_pools WHERE run_id IN ({placeholders})", stale_ids)
    conn.execute(f"DELETE FROM prediction_runs WHERE id IN ({placeholders})", stale_ids)
    return len(stale_ids)


def generate_predictions(conn: sqlite3.Connection, issue_no: Optional[str] = None) -> str:
    row = conn.execute(
        "SELECT issue_no, draw_date FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1"
    ).fetchone()
    if not row:
        raise RuntimeError("No draws found. Run sync/bootstrap first.")
    latest_issue = str(row["issue_no"])
    target_issue = issue_no or next_issue(latest_issue, str(row["draw_date"]))
    as_of_rows = load_draw_rows_before_issue(conn, target_issue)
    # Strategy functions require newest-first history (draws[0] = latest draw).
    raw_rows = as_of_rows[-200:]
    draws = [json.loads(r["numbers_json"]) for r in reversed(raw_rows)]
    if len(draws) < 20:
        raise RuntimeError("Need at least 20 draws to generate predictions.")
    latest_key = issue_sort_key(latest_issue)
    target_key = issue_sort_key(target_issue)
    prune_stale_pending_runs(conn, target_issue)
    if latest_key is not None and target_key is not None and target_key <= latest_key:
        mined_cfg = mined_config_for_history(as_of_rows)
    else:
        mined_cfg = ensure_mined_pattern_config(conn, force=False)
    issue_feature_cache: Dict[int, Dict[str, Dict[int, float]]] = {}

    expert_score_maps: Dict[str, Dict[int, float]] = {}
    for strategy in STRATEGY_IDS:
        now = utc_now()
        existing = conn.execute(
            "SELECT id, status FROM prediction_runs WHERE issue_no = ? AND strategy = ?",
            (target_issue, strategy),
        ).fetchone()
        if existing and str(existing["status"]) == "REVIEWED":
            if strategy in ADAPTIVE_EXPERT_IDS:
                expert_score_maps[strategy] = generate_strategy(
                    draws,
                    strategy,
                    mined_config=mined_cfg,
                    feature_cache=issue_feature_cache,
                )[3]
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
                feature_cache=issue_feature_cache,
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
            + [(run_id, "SPECIAL", special_number, 1, special_score, SPECIAL_PICK_REASON)],
        )
        # Build 6/10/14/20 pools from the strategy score ordering.
        # Use pick scores as primary signal and fill with remaining numbers by score rank.
        pools = _build_candidate_pools(score_map, main_numbers)
        _save_prediction_pools(conn, int(run_id), pools)
    conn.maybe_commit()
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
    main_lists = [json.loads(draw["numbers_json"]) for draw in draws]
    winning_specials = [int(draw["special_number"]) for draw in draws]
    max_history_window = 200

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

        # Slice only the maximum window any strategy can read, newest-first.
        history_desc = main_lists[i - 1 : max(-1, i - 1 - max_history_window) : -1]
        winning_main = set(main_lists[i])
        winning_special = winning_specials[i]
        issue_feature_cache: Dict[int, Dict[str, Dict[int, float]]] = {}

        # One mined config per issue bucket, shared by every strategy (F2/F3).
        bucket = i // MINED_CONFIG_REBUILD_INTERVAL
        if bucket not in mined_cfg_cache:
            mined_cfg_cache[bucket] = mined_config_for_history(draws[:i])
        mined_cfg = mined_cfg_cache[bucket]

        expert_score_maps: Dict[str, Dict[int, float]] = {}
        expert_results: Dict[str, Tuple[List[Tuple[int, int, float, str]], int, float, Dict[int, float]]] = {}
        needs_adaptive = (
            ADAPTIVE_STRATEGY_ID in strategies_to_process
            or ADAPTIVE_ENSEMBLE_STRATEGY_ID in strategies_to_process
        )
        if needs_adaptive:
            for expert in ADAPTIVE_EXPERT_IDS:
                result = generate_strategy(
                    history_desc,
                    expert,
                    mined_config=mined_cfg,
                    feature_cache=issue_feature_cache,
                )
                expert_results[expert] = result
                expert_score_maps[expert] = result[3]
            if ADAPTIVE_STRATEGY_ID not in strategies_to_process:
                result = generate_adaptive_strategy(
                    conn,
                    issue_no,
                    expert_score_maps,
                )
                expert_results[ADAPTIVE_STRATEGY_ID] = result
                expert_score_maps[ADAPTIVE_STRATEGY_ID] = result[3]

        for strategy in strategies_to_process:
            if strategy == ADAPTIVE_STRATEGY_ID:
                main_picks, special_number, special_score, score_map = generate_adaptive_strategy(
                    conn,
                    issue_no,
                    expert_score_maps,
                )
            elif strategy in expert_results:
                main_picks, special_number, special_score, score_map = expert_results[strategy]
            else:
                main_picks, special_number, special_score, score_map = generate_strategy(
                    history_desc,
                    strategy,
                    mined_config=mined_cfg,
                    adaptive_score_map=expert_score_maps.get(ADAPTIVE_STRATEGY_ID),
                    feature_cache=issue_feature_cache,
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
                + [(run_id, "SPECIAL", special_number, 1, special_score, SPECIAL_PICK_REASON)],
            )
            _save_prediction_pools(conn, run_id, pools)
            runs_processed += 1

        issues_processed += 1
        if issues_processed % BACKTEST_COMMIT_EVERY == 0:
            conn.maybe_commit()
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

    conn.maybe_commit()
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
    conn.maybe_commit()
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
        ORDER BY avg_rate DESC, strategy ASC
        """
    ).fetchall()


# Random-selection baselines for a 6/49 draw (6 main numbers + 1 special).
RANDOM_MAIN_RATE = 6.0 / 49.0
RANDOM_MAIN_HITS = 6.0 * RANDOM_MAIN_RATE
RANDOM_SPECIAL_RATE = 1.0 / 49.0
SIGNIFICANCE_Z_THRESHOLD = 2.73  # Bonferroni-corrected for 8 strategies at alpha=0.05


def strategy_significance(conn: sqlite3.Connection) -> List[Dict[str, object]]:
    """Compare each reviewed strategy with the random-selection baseline.

    Uses the exact hypergeometric null variance (``NULL_HIT_VARIANCE``) so this
    table and the Monte Carlo diagnostics share one authoritative null. The
    legacy Bernoulli approximation is kept only as ``z_legacy`` in
    ``mc_null_diagnostics`` for comparison.
    """
    variance = NULL_HIT_VARIANCE
    rows = conn.execute(
        """
        SELECT strategy, COUNT(*) AS c, AVG(hit_count) AS avg_hit
        FROM prediction_runs WHERE status='REVIEWED'
        GROUP BY strategy ORDER BY avg_hit DESC, strategy ASC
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


def special_rate_diagnostics(count: int, special_rate: float) -> Dict[str, float]:
    """P0-2: deviation and z of a reviewed special-hit rate against 1/49."""
    deviation = float(special_rate) - RANDOM_SPECIAL_RATE
    se = (
        math.sqrt(RANDOM_SPECIAL_RATE * (1.0 - RANDOM_SPECIAL_RATE) / count)
        if count > 0
        else 0.0
    )
    return {
        "baseline": RANDOM_SPECIAL_RATE,
        "deviation": deviation,
        "z": deviation / se if se > 0 else 0.0,
    }


def constraint_coverage_stats(draws: Sequence[Sequence[int]]) -> Dict[str, object]:
    """P1-2/P2: coverage of the pick constraints on historical winning numbers."""
    total = len(draws)
    parity_violations = 0
    zone_violations = 0
    sum_violations = 0
    covered = 0
    for numbers in draws:
        if not _odd_even_ok(numbers):
            parity_violations += 1
        if not _zone_limit_ok(numbers):
            zone_violations += 1
        if not (95 <= sum(numbers) <= 205):
            sum_violations += 1
        if _satisfies_constraints(numbers):
            covered += 1
    return {
        "total": total,
        "covered": covered,
        "coverage_rate": covered / total if total else 0.0,
        "parity_violations": parity_violations,
        "zone_violations": zone_violations,
        "sum_violations": sum_violations,
    }


def summary_stats(conn: sqlite3.Connection) -> Dict[str, object]:
    """P0-3: baselines, 95% CI, corrected z and time-stratified z per strategy."""
    rows = conn.execute(
        """
        SELECT r.strategy, r.hit_count, r.hit_count_10, r.hit_count_14, r.hit_count_20,
               COALESCE(r.special_hit, 0) AS special_hit,
               SUBSTR(d.draw_date, 1, 4) AS year
        FROM prediction_runs r
        LEFT JOIN draws d ON d.issue_no = r.issue_no
        WHERE r.status = 'REVIEWED'
        """
    ).fetchall()
    grouped: Dict[str, List[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault(str(row["strategy"]), []).append(row)

    strategies: List[Dict[str, object]] = []
    for strategy in sorted(grouped):
        items = grouped[strategy]
        n = len(items)
        avg_hit = sum(float(r["hit_count"] or 0) for r in items) / n
        se = math.sqrt(NULL_HIT_VARIANCE / n)
        z = (avg_hit - RANDOM_MAIN_HITS) / se if se > 0 else 0.0
        ci_half = 1.96 * se
        special_rate = sum(float(r["special_hit"] or 0) for r in items) / n
        special_diag = special_rate_diagnostics(n, special_rate)
        pool_avgs = {
            size: sum(float(r[f"hit_count_{size}"] or 0) for r in items) / n
            for size in (10, 14, 20)
        }
        period_z: Dict[str, Optional[float]] = {}
        for start_year, end_year, label in PERIOD_STRATA:
            subset = [
                r for r in items
                if r["year"] and start_year <= int(str(r["year"])) <= end_year
            ]
            if not subset:
                period_z[label] = None
                continue
            period_avg = sum(float(r["hit_count"] or 0) for r in subset) / len(subset)
            period_se = math.sqrt(NULL_HIT_VARIANCE / len(subset))
            period_z[label] = (period_avg - RANDOM_MAIN_HITS) / period_se if period_se > 0 else 0.0
        strategies.append(
            {
                "strategy": strategy,
                "count": n,
                "avg_hit": avg_hit,
                "ci95_low": avg_hit - ci_half,
                "ci95_high": avg_hit + ci_half,
                "excess": avg_hit - RANDOM_MAIN_HITS,
                "z": z,
                "significant": abs(z) >= SIGNIFICANCE_Z_THRESHOLD,
                "prize_3plus_rate": sum(1 for r in items if int(r["hit_count"] or 0) >= 3) / n,
                "pool_avg_hits": pool_avgs,
                "special_rate": special_rate,
                "special_deviation": special_diag["deviation"],
                "special_z": special_diag["z"],
                "period_z": period_z,
            }
        )
    return {
        "baselines": {
            "avg_hits": RANDOM_MAIN_HITS,
            "hit_variance": NULL_HIT_VARIANCE,
            "prize_3plus": PRIZE3_BASELINE,
            "pool_hits": dict(POOL_BASELINE_HITS),
            "special_rate": RANDOM_SPECIAL_RATE,
            "bonferroni_z": SIGNIFICANCE_Z_THRESHOLD,
            "strategy_count": len(STRATEGY_IDS),
        },
        "strategies": strategies,
    }


# Exact hypergeometric null for main-6 hits of any fixed 6-number pool:
# N=49 total numbers, K=6 chosen numbers, n=6 drawn without replacement.
# Var = n*(K/N)*(1-K/N)*(N-n)/(N-1), smaller than the Bernoulli approximation
# by factor (N-n)/(N-1) = 43/48, so the legacy z is ~5.6% conservative.
LEGACY_HIT_VARIANCE = 6.0 * RANDOM_MAIN_RATE * (1.0 - RANDOM_MAIN_RATE)
NULL_HIT_VARIANCE = LEGACY_HIT_VARIANCE * (43.0 / 48.0)
# P0-3: exact hypergeometric baselines for review/overview display.
PRIZE3_BASELINE = sum(math.comb(6, k) * math.comb(43, 6 - k) for k in range(3, 7)) / math.comb(49, 6)
POOL_BASELINE_HITS = {size: size * RANDOM_MAIN_RATE for size in (6, 10, 14, 20)}
PERIOD_STRATA = ((2020, 2022, "2020-22"), (2023, 2024, "2023-24"), (2025, 2026, "2025-26"))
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
        GROUP BY strategy ORDER BY avg_hit DESC, strategy ASC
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
        GROUP BY strategy ORDER BY avg_hit DESC, strategy ASC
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
        reference_ids = ADAPTIVE_EXPERT_IDS if ens == ADAPTIVE_STRATEGY_ID else ENSEMBLE_MEMBER_IDS
        diffs: List[float] = []
        for issue, scores in by_issue.items():
            if ens not in scores:
                continue
            members = [scores[s] for s in reference_ids if s in scores]
            if len(members) < len(reference_ids):
                continue
            diffs.append(scores[ens] - sum(members) / len(members))
        n = len(diffs)
        if n < 2:
            continue
        mean_diff = sum(diffs) / n
        var = sum((d - mean_diff) ** 2 for d in diffs) / (n - 1)
        se = math.sqrt(var / n)
        # Zero variance with a nonzero mean is a deterministic gain/loss.
        z = mean_diff / se if se else (math.copysign(PAIRED_EXACT_Z, mean_diff) if mean_diff else 0.0)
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
        z = mean / se if se else (math.copysign(PAIRED_EXACT_Z, mean) if mean else 0.0)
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
    if not ad_pairs:
        ad_stats = {"n": 0, "gain": 0.0, "z": 0.0}
    else:
        ad_stats = pair_stats(ad_pairs)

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

    v3_verdict = verdict(v3_stats)
    adaptive_verdict = verdict(ad_stats)
    if v3_stats["n"] < 2 or ad_stats["n"] < 2:
        overall = "样本不足，暂维持当前元集成结构"
    elif v3_verdict == "增益显著" or adaptive_verdict == "增益显著":
        overall = f"检测到显著增益（v3={v3_verdict}，自适应={adaptive_verdict}），建议进一步样本外验证"
    else:
        overall = f"无显著增益（v3={v3_verdict}，自适应={adaptive_verdict}），维持当前元集成结构"
    return {
        "v3_vs_v2": v3_stats,
        "v3_verdict": v3_verdict,
        "adaptive_vs_base": ad_stats,
        "adaptive_verdict": adaptive_verdict,
        "verdict": overall,
    }


def _expert_history_desc(main: List[List[int]], position: int, window: int = 200) -> List[List[int]]:
    """Newest-first slice strictly before ``main[position]`` (ascending input)."""
    if position <= 0:
        return []
    return [main[j] for j in range(position - 1, max(-1, position - 1 - window), -1)]


def coherence_structure_diagnostics(conn: sqlite3.Connection) -> Dict[str, object]:
    """Descriptive snapshot of the adaptive ensemble's coherence weights.

    Recomputes each expert's full 49-number score map from draws strictly before
    the issue (newest-first, no look-ahead), converts it to the full percentile
    rank map and computes coherence weights with the exact
    ``_adaptive_coherence_weights`` rule used by generate_adaptive_strategy.
    Reports WHO the current conformist rule rewards; out-of-sample direction /
    coefficient tests live in analyze_coherence.py.
    """
    placeholders = ",".join("?" for _ in ADAPTIVE_EXPERT_IDS)
    issue_rows = conn.execute(
        f"""
        SELECT issue_no
        FROM prediction_runs
        WHERE status='REVIEWED' AND strategy IN ({placeholders})
        GROUP BY issue_no
        HAVING COUNT(DISTINCT strategy) = ?
        ORDER BY issue_no
        """,
        list(ADAPTIVE_EXPERT_IDS) + [len(ADAPTIVE_EXPERT_IDS)],
    ).fetchall()
    if not issue_rows:
        return {}
    draw_rows = conn.execute(
        "SELECT issue_no, numbers_json FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall()
    main = [json.loads(row["numbers_json"]) for row in draw_rows]
    position = {str(row["issue_no"]): idx for idx, row in enumerate(draw_rows)}

    weight_sums = {strategy: 0.0 for strategy in ADAPTIVE_EXPERT_IDS}
    issues_used = 0
    for item in issue_rows:
        issue = str(item["issue_no"])
        idx = position.get(issue)
        if idx is None:
            continue
        history_desc = _expert_history_desc(main, idx)
        feature_cache: Dict[int, Dict[str, Dict[int, float]]] = {}
        rank_maps = {
            strategy: _percentile_rank_map(
                generate_strategy(
                    history_desc, strategy, feature_cache=feature_cache
                )[3]
            )
            for strategy in ADAPTIVE_EXPERT_IDS
        }
        weights = _adaptive_coherence_weights(rank_maps)
        for strategy in ADAPTIVE_EXPERT_IDS:
            weight_sums[strategy] += weights[strategy]
        issues_used += 1

    if issues_used == 0:
        return {}
    avg = {strategy: weight_sums[strategy] / issues_used for strategy in ADAPTIVE_EXPERT_IDS}
    top = max(avg, key=avg.get) if hasattr(avg, "get") else max(avg, key=lambda k: avg[k])
    spread = max(avg.values()) - min(avg.values())
    if issues_used < 10:
        verdict = f"样本不足（{issues_used} 期），维持当前结构"
    elif spread < 0.01:
        verdict = "各专家权重接近均匀，维持当前结构"
    else:
        verdict = (
            f"当前结构奖励从众，{STRATEGY_LABELS.get(top, top)} 平均权重最高"
            f"（{avg[top]:.3f}）；方向/系数显著性以 analyze_coherence.py 配对检验为准"
        )
    return {
        "issues": issues_used,
        "weights": avg,
        "top_strategy": top,
        "direction": "conformist",
        "verdict": verdict,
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
        history = _expert_history_desc(main, t, 80)  # newest-first, 80 draws before t
        om = _omission_map(history)
        ranked = sorted(om.items(), key=lambda x: x[1], reverse=True)
        win_set = set(main[t])
        win_ranks = [rank for rank, (num, _) in enumerate(ranked) if num in win_set]
        if win_ranks:
            ranks.append(sum(win_ranks) / len(win_ranks))
    if not ranks:
        return {}
    mean_rank = sum(ranks) / len(ranks)
    se = math.sqrt(AVG_PICK_RANK_VAR / len(ranks))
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
        history = _expert_history_desc(main, t, 80)  # newest-first, 80 draws before t
        mom = _momentum_map(history)
        ranked = sorted(mom.items(), key=lambda x: x[1], reverse=True)
        win_set = set(main[t])
        win_ranks = [rank for rank, (num, _) in enumerate(ranked) if num in win_set]
        if win_ranks:
            ranks.append(sum(win_ranks) / len(win_ranks))
    if not ranks:
        return {}
    mean_rank = sum(ranks) / len(ranks)
    se = math.sqrt(AVG_PICK_RANK_VAR / len(ranks))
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
        history = _expert_history_desc(main, t, 80)  # newest-first, 80 draws before t
        freq = _freq_map(history)
        ranked = sorted(freq.items(), key=lambda x: x[1], reverse=True)
        win_set = set(main[t])
        win_ranks = [rank for rank, (num, _) in enumerate(ranked) if num in win_set]
        if win_ranks:
            ranks.append(sum(win_ranks) / len(win_ranks))
    if not ranks:
        return {}
    mean_rank = sum(ranks) / len(ranks)
    se = math.sqrt(AVG_PICK_RANK_VAR / len(ranks))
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
_VOTE_MEMBER_ORDER = ("hot_v1", "cold_rebound_v1", "momentum_v1", "balanced_v1")


def _vote_member_configs(
    mined_cfg: Optional[Dict[str, float]] = None,
) -> Tuple[Dict[str, float], ...]:
    configs = [
        dict(STRATEGY_SPECS[strategy].config or {})
        for strategy in _VOTE_MEMBER_ORDER
    ]
    configs.append(dict(mined_cfg) if mined_cfg is not None else _default_mined_config())
    return tuple(configs)


_VOTE_MEMBER_CONFIGS: Tuple[Dict[str, float], ...] = _vote_member_configs()


def _vote_score_by_rule(score_maps: Sequence[Dict[int, float]], rule: str) -> Dict[int, float]:
    """Aggregate equal-weight member score maps into votes under `rule`.

    Single implementation of every candidate aggregation rule; live ensemble
    uses ``borda_full`` via ``_rank_vote_score`` and analyze_vote.py imports
    this helper.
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
    member_configs = _vote_member_configs(cached_mined_config(conn))
    max_window = max(20, max(int(cfg.get("window", 80)) for cfg in member_configs))
    pairs: Dict[str, List[Tuple[int, int]]] = {r: [] for r in rules}
    for t in range(start, len(main)):
        history = _expert_history_desc(main, t, max_window)
        feature_cache: Dict[int, Dict[str, Dict[int, float]]] = {}
        score_maps = [
            _apply_weight_config(history, cfg, "vote", feature_cache=feature_cache)[3]
            for cfg in member_configs
        ]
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
        z = mean / se if se else (math.copysign(PAIRED_EXACT_Z, mean) if mean else 0.0)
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
    history_cache: Dict[str, Tuple[List[sqlite3.Row], List[List[int]]]] = {}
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
            # Newest-first history, same contract as generate_predictions.
            history_cache[issue_no] = (rows, [json.loads(r["numbers_json"]) for r in reversed(rows[-200:])])
        available_rows, draws = history_cache[issue_no]
        if len(draws) < 20:
            continue

        mains = conn.execute(
            "SELECT number FROM prediction_picks WHERE run_id = ? AND (pick_type = 'MAIN' OR pick_type IS NULL)",
            (run_id,),
        ).fetchall()
        main_set = {int(r["number"]) for r in mains}
        strategy_name = str(run["strategy"])
        get_strategy_spec(strategy_name)  # reject unknown strategies explicitly
        if issue_no not in mined_cache:
            mined_cache[issue_no] = mined_config_for_history(available_rows)
        cfg = mined_cache[issue_no]

        feature_cache: Dict[int, Dict[str, Dict[int, float]]] = {}
        if strategy_name == ADAPTIVE_STRATEGY_ID:
            expert_maps = {
                expert: generate_strategy(
                    draws, expert, mined_config=cfg, feature_cache=feature_cache
                )[3]
                for expert in ADAPTIVE_EXPERT_IDS
            }
            result = generate_adaptive_strategy(conn, issue_no, expert_maps)
        elif strategy_name == ADAPTIVE_ENSEMBLE_STRATEGY_ID:
            expert_maps = {
                expert: generate_strategy(
                    draws, expert, mined_config=cfg, feature_cache=feature_cache
                )[3]
                for expert in ADAPTIVE_EXPERT_IDS
            }
            adaptive_map = generate_adaptive_strategy(conn, issue_no, expert_maps)[3]
            result = generate_strategy(
                draws,
                strategy_name,
                mined_config=cfg,
                adaptive_score_map=adaptive_map,
                feature_cache=feature_cache,
            )
        else:
            result = generate_strategy(draws, strategy_name, mined_config=cfg)
        _, special_number, special_score, _ = result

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
        conn.maybe_commit()
    return patched


def print_recommendation_sheet(conn: sqlite3.Connection, limit: int = 8) -> None:
    rows = get_pending_runs(conn, limit=limit)
    print(f"\n6/10/14/20 推荐单（{SPECIAL_REFERENCE_NOTE}）:")
    if not rows:
        print("  (空)")
        return

    mining_diag = mining_diagnostics(conn)
    adaptive_status = adaptive_cold_start_report(conn)
    for r in rows:
        mains, special = get_picks_for_run(conn, int(r["id"]))
        pool6 = [int(n) for n in mains]
        pool10 = [int(n) for n in (get_pool_numbers_for_run(conn, int(r["id"]), 10) or pool6)]
        pool14 = [int(n) for n in (get_pool_numbers_for_run(conn, int(r["id"]), 14) or pool6)]
        pool20 = [int(n) for n in (get_pool_numbers_for_run(conn, int(r["id"]), 20) or pool6)]
        strategy_name = strategy_display_label(str(r["strategy"]), mining_diag, adaptive_status)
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

    diag = mining_diagnostics(conn)
    adaptive_status = adaptive_cold_start_report(conn)
    if not adaptive_status["enabled"]:
        print(f"\n自适应状态: {adaptive_status['note']}")
    print("\n策略平均主号命中率（命中数/6）:")
    print(
        f"  随机基准: 命中率6={RANDOM_MAIN_RATE * 100:.2f}% ({RANDOM_MAIN_HITS:.4f} 个/期) "
        f"| 特别号={RANDOM_SPECIAL_RATE * 100:.2f}% | N号池=N/49"
    )
    print(
        f"  精确基线: 平均命中={RANDOM_MAIN_HITS:.4f} 池10/14/20="
        f"{POOL_BASELINE_HITS[10]:.3f}/{POOL_BASELINE_HITS[14]:.3f}/{POOL_BASELINE_HITS[20]:.3f} "
        f"| P(X>=3)={PRIZE3_BASELINE * 100:.3f}% | 特别号={RANDOM_SPECIAL_RATE:.4f} "
        f"| Bonferroni 门槛({len(STRATEGY_IDS)} 策略)={SIGNIFICANCE_Z_THRESHOLD:g}"
    )
    stats = get_review_stats(conn)
    if not stats:
        print("  (暂无复盘)")
    for s in stats:
        strategy_name = strategy_display_label(str(s["strategy"]), diag, adaptive_status)
        special_diag = special_rate_diagnostics(int(s["c"]), float(s["special_rate"] or 0))
        print(
            f"  - {strategy_name}: 次数={s['c']} 平均命中={s['avg_hit']:.2f} "
            f"命中率6={s['avg_rate'] * 100:.2f}% 10={float(s['avg_rate_10'] or 0) * 100:.2f}% "
            f"14={float(s['avg_rate_14'] or 0) * 100:.2f}% 20={float(s['avg_rate_20'] or 0) * 100:.2f}% "
            f"特别号命中率={s['special_rate'] * 100:.2f}% (偏差={special_diag['deviation'] * 100:+.2f}% "
            f"z={special_diag['z']:+.2f}) 至少中1个={s['hit1_rate'] * 100:.2f}% 至少中2个={s['hit2_rate'] * 100:.2f}%"
        )
    print(f"\n相对随机基准的显著性检验 (Bonferroni 门槛 {SIGNIFICANCE_Z_THRESHOLD:g}, 附 95% CI 与时段分层 z):")
    summary = summary_stats(conn)
    summary_by_strategy = {str(item["strategy"]): item for item in summary["strategies"]}
    for sig in strategy_significance(conn):
        key = str(sig["strategy"])
        label = strategy_display_label(key, diag, adaptive_status)
        item = summary_by_strategy.get(key, {})
        strata = " ".join(
            f"{period}={('n/a' if item.get('period_z', {}).get(period) is None else format(float(item['period_z'][period]), '+.2f'))}"
            for _, _, period in PERIOD_STRATA
        )
        print(
            f"  - {label}: 命中={float(sig['avg_hit']):.3f} "
            f"95%CI=[{float(item.get('ci95_low', 0)):.3f}, {float(item.get('ci95_high', 0)):.3f}] "
            f"超额={float(sig['excess']):+.3f} z={float(sig['z']):+.2f} {sig['verdict']} | {strata}"
        )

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
            f"z={float(diag.get('z', 0) or 0):+.2f} "
            f"折间稳定={diag.get('stable', '--')} 增益标准差={float(diag.get('oos_gain_std', 0) or 0):.4f} "
            f"| {diag.get('verdict', '--')}"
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
    # One unit of work: mining config, review, optional backtest and the next
    # prediction are committed together; any failure rolls the whole refresh
    # back instead of leaving a half-updated prediction state.
    with conn.batch():
        mined_cfg = ensure_mined_pattern_config(conn, force=remine)
        reviewed = review_latest(conn)
        bt_issues, bt_runs = 0, 0
        if with_backtest:
            bt_issues, bt_runs = run_historical_backtest(conn, rebuild=False)
        issue = generate_predictions(conn)
        patched = backfill_missing_special_picks(conn)
    return mined_cfg, reviewed, bt_issues, bt_runs, issue, patched


def _verify_review_fields(conn: sqlite3.Connection) -> List[str]:
    """P2: recompute every REVIEWED hit field from picks/pools (no future data)."""
    draws = {
        str(row["issue_no"]): (set(json.loads(row["numbers_json"])), int(row["special_number"]))
        for row in conn.execute("SELECT issue_no, numbers_json, special_number FROM draws").fetchall()
    }
    runs = conn.execute(
        """
        SELECT id, issue_no, strategy, hit_count, hit_rate,
               hit_count_10, hit_rate_10, hit_count_14, hit_rate_14,
               hit_count_20, hit_rate_20, special_hit
        FROM prediction_runs WHERE status = 'REVIEWED'
        """
    ).fetchall()
    diffs: List[str] = []
    for run in runs:
        draw = draws.get(str(run["issue_no"]))
        if draw is None:
            diffs.append(f"run {run['id']}: missing draw {run['issue_no']}")
            continue
        winning, winning_special = draw
        mains, special = get_picks_for_run(conn, int(run["id"]))
        expected = {
            "hit_count": sum(1 for n in mains if n in winning),
            "hit_rate": round(sum(1 for n in mains if n in winning) / 6.0, 4),
            "hit_count_10": _pool_hit_count(get_pool_numbers_for_run(conn, int(run["id"]), 10) or mains, winning),
            "hit_count_14": _pool_hit_count(get_pool_numbers_for_run(conn, int(run["id"]), 14) or mains, winning),
            "hit_count_20": _pool_hit_count(get_pool_numbers_for_run(conn, int(run["id"]), 20) or mains, winning),
            "special_hit": 1 if (special is not None and int(special) == winning_special) else 0,
        }
        expected["hit_rate_10"] = round(expected["hit_count_10"] / 6.0, 4)
        expected["hit_rate_14"] = round(expected["hit_count_14"] / 6.0, 4)
        expected["hit_rate_20"] = round(expected["hit_count_20"] / 6.0, 4)
        for field, value in expected.items():
            actual = run[field]
            if actual is None or abs(float(actual) - float(value)) > 1e-9:
                diffs.append(f"run {run['id']} ({run['issue_no']}/{run['strategy']}) {field}: {actual} != {value}")
    return diffs


def _prediction_snapshot(conn: sqlite3.Connection, issue_no: str) -> Dict[str, Dict[str, object]]:
    rows = conn.execute(
        "SELECT id, strategy FROM prediction_runs WHERE issue_no = ? ORDER BY strategy",
        (issue_no,),
    ).fetchall()
    snapshot: Dict[str, Dict[str, object]] = {}
    for row in rows:
        run_id = int(row["id"])
        picks = conn.execute(
            "SELECT pick_type, number, rank, score FROM prediction_picks WHERE run_id = ? ORDER BY rank ASC",
            (run_id,),
        ).fetchall()
        main_picks = [
            (int(p["number"]), int(p["rank"]), round(float(p["score"]), 9))
            for p in picks if p["pick_type"] in (None, "MAIN")
        ]
        special_picks = [
            (int(p["number"]), round(float(p["score"]), 9))
            for p in picks if p["pick_type"] == "SPECIAL"
        ]
        snapshot[str(row["strategy"])] = {
            "main": main_picks,
            "special": special_picks,
            "pools": {
                size: get_pool_numbers_for_run(conn, run_id, size)
                for size in POOL_SIZES
            },
        }
    return snapshot


def cmd_verify_predictions(args: argparse.Namespace) -> None:
    """P2: verify reproducibility, review fields, constraint coverage and baselines."""
    if not database_exists(args.db):
        raise FileNotFoundError(f"Parquet database not found: {args.db}")
    conn = connect_db(args.db)
    try:
        audit = audit_legacy_tables(conn, limit=args.sql_limit)
        latest = get_latest_draw(conn)
        if not latest:
            raise RuntimeError("No draws found in database")
        target_issue = args.issue or next_issue(str(latest["issue_no"]), str(latest["draw_date"]))

        # Reproduce live predictions on an isolated copy (never mutate the real DB).
        with tempfile.TemporaryDirectory(prefix="marksix_verify_") as tmp_dir:
            copy_db = os.path.join(tmp_dir, "parquet_data")
            shutil.copytree(args.db, copy_db)
            copy_conn = connect_db(copy_db)
            try:
                reproduced_issue = generate_predictions(copy_conn, target_issue)
                real_snapshot = _prediction_snapshot(conn, target_issue)
                copy_snapshot = _prediction_snapshot(copy_conn, reproduced_issue)
            finally:
                copy_conn.close()
        mismatches: List[str] = []
        if set(real_snapshot) != set(copy_snapshot):
            mismatches.append(
                f"strategy set drift: real={sorted(real_snapshot)} copy={sorted(copy_snapshot)}"
            )
        for strategy in sorted(set(real_snapshot) & set(copy_snapshot)):
            for field in ("main", "special", "pools"):
                if real_snapshot[strategy][field] != copy_snapshot[strategy][field]:
                    mismatches.append(f"{target_issue}/{strategy} {field} mismatch")
        print(f"[verify] 可复现 {len(real_snapshot) - len(mismatches)}/{len(real_snapshot)} (期号 {target_issue})")

        review_diffs = _verify_review_fields(conn)
        print(f"[verify] 复盘差异 {len(review_diffs)}")
        for item in (mismatches + review_diffs)[:20]:
            print(f"  - {item}")
        for finding in audit:
            print(f"  - SQL 审计异常: {finding}")

        draws = [json.loads(r["numbers_json"]) for r in _draws_ordered_asc(conn)]
        coverage = constraint_coverage_stats(draws)
        print(
            f"[verify] 约束覆盖 {coverage['covered']}/{coverage['total']} "
            f"({coverage['coverage_rate'] * 100:.2f}%) | 奇偶违规={coverage['parity_violations']} "
            f"分区违规={coverage['zone_violations']} 和值违规={coverage['sum_violations']}"
        )

        summary = summary_stats(conn)
        base = summary["baselines"]
        print(
            f"[verify] 基线对比表: 平均命中={base['avg_hits']:.4f} "
            f"池10/14/20={base['pool_hits'][10]:.3f}/{base['pool_hits'][14]:.3f}/{base['pool_hits'][20]:.3f} "
            f"P(X>=3)={base['prize_3plus'] * 100:.3f}% 特别号={base['special_rate']:.4f} "
            f"Bonferroni(8策略)={base['bonferroni_z']:g}"
        )
        for item in summary["strategies"]:
            strata = " ".join(
                f"{period}={('n/a' if item['period_z'][period] is None else format(float(item['period_z'][period]), '+.2f'))}"
                for _, _, period in PERIOD_STRATA
            )
            print(
                f"  - {strategy_display_label(item['strategy'])}: n={item['count']} "
                f"命中={item['avg_hit']:.4f} 95%CI=[{item['ci95_low']:.4f}, {item['ci95_high']:.4f}] "
                f"z={item['z']:+.2f} P(X>=3)={item['prize_3plus_rate'] * 100:.3f}% "
                f"特别号={item['special_rate'] * 100:.2f}% (z={item['special_z']:+.2f}) | {strata}"
            )
        if mismatches or review_diffs or audit:
            raise SystemExit(1)
    finally:
        conn.close()


def cmd_check(args: argparse.Namespace) -> None:
    if not database_exists(args.db):
        raise FileNotFoundError(f"Parquet database not found: {args.db}")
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
        if args.vacuum:
            # Rewrite all Parquet files with ZSTD compression.
            conn.compact()
        else:
            conn.maybe_commit()
        status = get_database_status(conn)
    finally:
        conn.close()
    print(json.dumps(status, ensure_ascii=False, indent=2))
    if (
        status["integrity_check"] != ["ok"]
        or status["foreign_key_check"]
        or status["schema_object_issues"]
        or status["record_issues"]
    ):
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
        elif args.source == "github":
            records = fetch_github_dataset_records(args.github_dataset_url)
            total, inserted, updated = sync_from_records(conn, records, source="github_dataset_api")
        elif args.source == "auto":
            records, source_label, used_url = fetch_online_records_with_multi_fallback(
                args.official_url,
                third_party_urls,
                third_party_max_pages=args.third_party_max_pages,
                marksix6_url=args.marksix6_url,
                lottery_hk_url=args.lottery_hk_url,
                github_dataset_url=getattr(args, "github_dataset_url", GITHUB_DATASET_API_DEFAULT),
                prefer_full_history=not has_any_draw(conn),
            )
            total, inserted, updated = sync_from_records(conn, records, source=source_label)
            print(f"Bootstrap source: {used_url}")
        else:
            raise ValueError(f"Unsupported bootstrap source: {args.source}")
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
        elif args.source == "github":
            records = fetch_github_dataset_records(args.github_dataset_url)
            if args.require_continuity:
                missing = missing_issues_since_latest(conn, records)
                if missing:
                    raise RuntimeError(
                        f"Continuity check failed. Missing {len(missing)} issues, sample={','.join(missing[:10])}"
                    )
            total, inserted, updated = sync_from_records(conn, records, source="github_dataset_api")
            source_label = "github_dataset_api"
            used_source_url = args.github_dataset_url
        elif args.source in ("auto", "latest"):
            was_empty = not has_any_draw(conn)
            if args.source == "latest" and not was_empty:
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
            if args.require_continuity:
                missing = missing_issues_since_latest(conn, records)
                if missing:
                    raise RuntimeError(
                        f"Continuity check failed. Missing {len(missing)} issues, sample={','.join(missing[:10])}"
                    )
            total, inserted, updated = sync_from_records(conn, records, source=source_label)
        else:
            raise ValueError(f"Unsupported sync source: {args.source}")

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


def sync_latest_once(conn: sqlite3.Connection, args: argparse.Namespace) -> bool:
    configured_urls = parse_url_list(args.third_party_url or [])
    third_party_urls = configured_urls if configured_urls else THIRD_PARTY_URLS_DEFAULT
    if not has_any_draw(conn):
        set_model_state(conn, REFRESH_REQUIRED_KEY, "1")
        conn.maybe_commit()
        try:
            boot_records, _, _ = fetch_online_records_with_multi_fallback(
                args.official_url,
                third_party_urls,
                third_party_max_pages=args.third_party_max_pages,
                marksix6_url=args.marksix6_url,
                lottery_hk_url=args.lottery_hk_url,
                github_dataset_url=getattr(args, "github_dataset_url", GITHUB_DATASET_API_DEFAULT),
                prefer_full_history=True,
            )
            sync_from_records(conn, boot_records, source="online_bootstrap")
        except Exception as exc:
            conn.rollback()
            print(f"[watch] empty database bootstrap failed: {exc}", flush=True)
            return False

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
        # Direct-write DB semantics: roll back the failed transaction so the
        # committed data stays at the newest successfully written issue.
        conn.rollback()
        print(f"[watch] sync failed: {type(exc).__name__}: {exc}", flush=True)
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
    conn.maybe_commit()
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
    print(f"[watch] started interval={args.interval:g}s source=latest", flush=True)
    polls = 0
    while True:
        # Open a fresh connection for each poll: the storage layer reads an
        # immutable snapshot, so a long-lived connection would never see draws
        # committed by other writers (and would clobber them on its next write).
        conn = connect_db(args.db)
        try:
            init_db(conn)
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
        finally:
            conn.close()
        polls += 1
        if args.once or (args.max_polls > 0 and polls >= args.max_polls):
            break
        time.sleep(args.interval)
    print("[watch] stopped", flush=True)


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
        if args.remine:
            # Backtest mines each 50-issue bucket itself; --remine only clears
            # the persistent cache so the next live ensure recomputes it.
            set_model_state(conn, MINED_CONFIG_KEY, "")
            conn.maybe_commit()
        issues, runs = run_historical_backtest(
            conn,
            min_history=args.min_history,
            rebuild=args.rebuild,
            progress_every=args.progress_every,
        )
        print(f"Backtest done. issues={issues}, strategy_runs={runs}, rebuild={args.rebuild}")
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
    p = argparse.ArgumentParser(description="Local Mark Six predictor (Python + Parquet/DuckDB)")
    p.add_argument("--db", default=DB_PATH_DEFAULT, help=f"Parquet data directory (default: {DB_PATH_DEFAULT})")
    p.add_argument("--update", action="store_true", help="Quick sync (same as sync)")
    p.add_argument("--updata", action="store_true", help=argparse.SUPPRESS)
    p.add_argument(
        "--source",
        choices=["official", "third_party", "marksix6", "github", "latest", "auto"],
        default="auto",
        help="Data source mode: latest=Marksix6/official first with continuity-aware history fallback; github=full public dataset",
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

    p_boot = sub.add_parser("bootstrap", help="Import online history into Parquet and generate next issue predictions")
    p_boot.add_argument(
        "--source",
        choices=["official", "third_party", "marksix6", "github", "auto"],
        default="auto",
        help="Data source mode (github imports the full public history dataset)",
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

    p_sync = sub.add_parser("sync", help="Sync draws into Parquet, review latest, generate next prediction")
    p_sync.add_argument(
        "--source",
        choices=["official", "third_party", "marksix6", "github", "latest", "auto"],
        default="auto",
        help="Data source mode (github imports the full public history dataset)",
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

    p_watch = sub.add_parser("watch", help="Poll latest online data and keep predictions fresh")
    p_watch.add_argument("--interval", type=float, default=300, help="Seconds between checks (default: 300)")
    p_watch.add_argument("--once", action="store_true", help="Run one check and exit")
    p_watch.add_argument("--max-polls", type=int, default=0, help="Stop after N checks (0 = unlimited)")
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

    p_freshness = sub.add_parser("freshness", help="Report data freshness (newest draw age and sync/check liveness)")
    p_freshness.add_argument("--strict", action="store_true", help="Exit non-zero when data is stale or unknown")
    p_freshness.add_argument("--no-record", action="store_true", help="Do not persist the verdict to model_state")
    p_freshness.set_defaults(func=cmd_freshness)

    p_audit = sub.add_parser(
        "audit-issues",
        help="Audit issue continuity: format, ordering, gaps, duplicates, cross-field consistency",
    )
    p_audit.add_argument("--sql-limit", type=int, default=20, help="Max rows per SQL audit check (default: 20)")
    p_audit.add_argument(
        "--probe-sources",
        action="store_true",
        help="Also health-check all configured remote sources (network access)",
    )
    p_audit.set_defaults(func=cmd_audit_issues)

    p_verify = sub.add_parser(
        "verify-predictions",
        help="Verify prediction reproducibility, review fields, constraint coverage and baselines",
    )
    p_verify.add_argument("--issue", help="Target issue to reproduce (default: next issue)")
    p_verify.add_argument("--sql-limit", type=int, default=20, help="Max rows per SQL audit check (default: 20)")
    p_verify.set_defaults(func=cmd_verify_predictions)

    p_check = sub.add_parser("check", help="Check Parquet integrity and strict record invariants")
    p_check.set_defaults(func=cmd_check)

    p_maintain = sub.add_parser("maintain", help="Validate the store and optionally rewrite Parquet files")
    p_maintain.add_argument("--vacuum", action="store_true", help="Rewrite all Parquet files with ZSTD compression")
    p_maintain.set_defaults(func=cmd_maintain)

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if args.update or args.updata:
        cmd_sync(args)
        return
    if not args.command:
        parser.error("Please provide a subcommand, or use --update.")
    args.func(args)


if __name__ == "__main__":
    main()
