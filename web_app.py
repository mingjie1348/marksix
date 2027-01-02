#!/usr/bin/env python3
from __future__ import annotations

import argparse
import html
import json
import logging
import math
import os
import re
import sys
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import marksix_db
from marksix_db import DuckDBAuditError, DuckDBDatabase
from marksix.constants import (
    DB_PATH_DEFAULT,
    GITHUB_DATASET_API_DEFAULT,
    FRESHNESS_MAX_CHECK_AGE_SECONDS,
    LOTTERY_HK_URL_DEFAULT,
    MARKSIX6_URL_DEFAULT,
    MINED_SELECTION_Z,
    MINED_CONFIG_KEY,
    OFFICIAL_URL_DEFAULT,
    SPECIAL_REFERENCE_NOTE,
    STRATEGY_IDS,
    STRATEGY_LABELS,
    THIRD_PARTY_MAX_PAGES_DEFAULT,
)
from marksix.domain import (
    display_issue,
)
from marksix.queries import (
    assess_freshness,
    connect_db,
    get_draw_issues_desc,
    get_latest_draw,
    get_pending_runs,
    get_picks_for_run,
    get_picks_for_runs,
    get_pools_for_runs,
    get_pool_numbers_for_run,
    get_recent_reviews,
    get_reviewed_runs_for_issue,
    get_review_stats,
    get_freshness_state,
    get_model_state,
    get_sync_state,
    record_freshness_state,
)
from marksix.strategies import (
    adaptive_cold_start_report,
    mining_diagnostics,
    strategy_display_label,
)
from marksix.diagnostics import (
    BAYES_DEFAULT_PRIOR_ALPHA,
    BAYES_DEFAULT_PRIOR_SD,
    BAYES_DEFAULT_RISK_AVERSION,
    DEFAULT_JACKPOT_HKD,
    DEFAULT_TICKET_STAKE_HKD,
    LEGACY_HIT_VARIANCE,
    MC_DEFAULT_SEED,
    NULL_HIT_VARIANCE,
    PERIOD_STRATA,
    POOL_BASELINE_HITS,
    PRIZE3_BASELINE,
    RANDOM_MAIN_HITS,
    RANDOM_MAIN_RATE,
    RANDOM_SPECIAL_RATE,
    SIGNIFICANCE_Z_THRESHOLD,
    bayes_decision_diagnostics,
    bayes_strategy_shrinkage,
    bayes_uniformity_diagnostics,
    coherence_structure_diagnostics,
    cold_rebound_diagnostics,
    ensemble_integration_diagnostics,
    hot_diagnostics,
    mc_bankroll_diagnostics,
    mc_null_diagnostics,
    mc_pool_diagnostics,
    momentum_diagnostics,
    meta_ensemble_diagnostics,
    special_rate_diagnostics,
    strategy_significance,
    summary_stats,
    vote_aggregation_diagnostics,
)
from marksix.services import (
    sync_latest_once,
)


ISSUE_PICKER_LIMIT = 400
LOGGER = logging.getLogger(__name__)
# Keep page-level MC modest; full-precision diagnostics stay in `python3 marksix_local.py mc`.
PAGE_MC_RUNS = 1000
PAGE_DIAGNOSTICS_CACHE: dict[str, tuple[int, dict[str, object], tuple]] = {}
_PAGE_DIAGNOSTICS_LOCK = threading.Lock()

# Visit-triggered sync: keep at most one sync in flight and avoid re-hitting
# the network on every page refresh. A failed attempt is also throttled so a
# temporarily unreachable source cannot stall every request.
DEFAULT_SYNC_COOLDOWN = 300.0


def database_exists(db_path: str) -> bool:
    """The Parquet directory is usable once every table file is present."""
    return marksix_db.database_exists(db_path)


@contextmanager
def _open_db(db_path: str, shared: DuckDBDatabase | None = None):
    """Yield a short-lived connection, or reuse one supplied by the caller."""
    if shared is not None:
        yield shared
        return
    conn = connect_db(db_path)
    try:
        yield conn
    finally:
        conn.close()


class AutoSyncManager:
    """Throttled, thread-safe sync-on-visit state shared by request handlers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._attempts: dict[str, float] = {}
        self._last_attempt: float | None = None
        self._last_success: float = 0.0
        self._last_error: str = ""

    def maybe_sync(self, db_path: str, args: argparse.Namespace, cooldown: float) -> None:
        now = time.monotonic()
        with self._lock:
            if self._last_attempt is None:
                self._attempts.clear()
            last = self._attempts.get(db_path)
            if last is not None and now - last < cooldown:
                return
            self._attempts[db_path] = now
            self._last_attempt = now
        try:
            conn = connect_db(db_path)
            try:
                sync_latest_once(conn, args)
            finally:
                conn.close()
        except Exception as exc:  # network/source failures must not break the page
            with self._lock:
                self._last_error = f"{type(exc).__name__}: {exc}"
            print(f"[web] auto-sync failed: {exc}", file=sys.stderr, flush=True)
        else:
            with self._lock:
                self._last_success = time.monotonic()
                self._last_error = ""

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "last_attempt": self._last_attempt,
                "last_success": self._last_success,
                "last_error": self._last_error,
            }


AUTO_SYNC = AutoSyncManager()

# Background freshness detection runs without page visits, so an idle server
# still notices lapsed syncs and stale draws.
DEFAULT_FRESHNESS_INTERVAL = 600.0


def _freshness_state_matches(conn: DuckDBDatabase, report: dict) -> bool:
    """True when the persisted verdict already equals the live report."""
    persisted = get_freshness_state(conn)
    return (
        persisted.get("freshness_status") == str(report.get("status") or "unknown")
        and persisted.get("freshness_reason")
        == ",".join(str(r) for r in (report.get("reasons") or []))
        and persisted.get("freshness_latest_issue") == str(report.get("latest_issue") or "")
    )


class FreshnessMonitor:
    """Periodic local freshness checks with automatic stale-data recovery."""

    def __init__(
        self,
        db_path: str,
        interval: float,
        auto_sync: AutoSyncManager,
        sync_cooldown: float,
        *,
        sync_enabled: bool = True,
    ) -> None:
        self.db_path = db_path
        self.interval = max(1.0, interval)
        self.auto_sync = auto_sync
        self.sync_cooldown = sync_cooldown
        self.sync_enabled = sync_enabled
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._checks = 0
        self._sync_triggered = 0
        self._last_status = ""
        self._last_report: dict = {}
        self._last_error = ""

    def check_once(self) -> dict:
        if not database_exists(self.db_path):
            return {"status": "unknown", "reasons": ["no_database"]}
        with closing(connect_db(self.db_path)) as conn:
            report = assess_freshness(conn)
            # Avoid a WAL write every interval when the verdict is unchanged.
            if not _freshness_state_matches(conn, report):
                record_freshness_state(conn, report)
        status = str(report["status"])
        with self._lock:
            self._checks += 1
            self._last_status = status
            self._last_report = dict(report)
            self._last_error = ""
        if status == "stale" and self.sync_enabled:
            self.auto_sync.maybe_sync(
                self.db_path, build_sync_args(self.db_path), self.sync_cooldown
            )
            with self._lock:
                self._sync_triggered += 1
        return report

    def _loop(self) -> None:
        # Detect immediately on startup instead of waiting a whole interval.
        while not self._stop.is_set():
            try:
                self.check_once()
            except Exception as exc:  # monitor failures must not kill the server
                with self._lock:
                    self._last_error = f"{type(exc).__name__}: {exc}"
                print(f"[freshness] check failed: {exc}", file=sys.stderr, flush=True)
            if self._stop.wait(self.interval):
                break

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="freshness-monitor", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "checks": self._checks,
                "sync_triggered": self._sync_triggered,
                "last_status": self._last_status,
                "last_error": self._last_error,
                "interval": self.interval,
                "running": self._thread is not None and self._thread.is_alive(),
            }


def build_sync_args(db_path: str) -> argparse.Namespace:
    """Build sync options from built-in defaults, independent of CLI parsing.

    The web layer owns its sync configuration so a change to CLI arguments or
    defaults cannot silently alter dashboard sync behaviour.
    """
    return argparse.Namespace(
        command=None,
        db=db_path,
        source="auto",
        official_url=OFFICIAL_URL_DEFAULT,
        marksix6_url=MARKSIX6_URL_DEFAULT,
        lottery_hk_url=LOTTERY_HK_URL_DEFAULT,
        github_dataset_url=GITHUB_DATASET_API_DEFAULT,
        third_party_url=[],
        third_party_max_pages=THIRD_PARTY_MAX_PAGES_DEFAULT,
        require_continuity=True,
        remine=False,
        with_backtest=False,
        update=False,
        updata=False,
    )


class SyncWorker:
    """Single background worker for visit/freshness-triggered syncs.

    Request threads only call :meth:`trigger` (non-blocking); the worker runs
    the throttled network + review + prediction pipeline off the request path.
    """

    def __init__(
        self,
        db_path: str,
        auto_sync: AutoSyncManager,
        cooldown: float,
        *,
        enabled: bool = True,
    ) -> None:
        self.db_path = db_path
        self.auto_sync = auto_sync
        self.cooldown = max(0.0, float(cooldown))
        self.enabled = enabled
        self._event = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._pending = False
        self._runs = 0
        self._last_error = ""

    def trigger(self) -> bool:
        if not self.enabled:
            return False
        with self._lock:
            self._pending = True
        self._event.set()
        return True

    def _loop(self) -> None:
        while not self._stop.is_set():
            if not self._event.wait(0.5):
                continue
            self._event.clear()
            with self._lock:
                self._pending = False
            try:
                self.auto_sync.maybe_sync(
                    self.db_path, build_sync_args(self.db_path), self.cooldown
                )
            except Exception as exc:  # pragma: no cover - defensive
                with self._lock:
                    self._last_error = f"{type(exc).__name__}: {exc}"
            else:
                with self._lock:
                    self._runs += 1
                    self._last_error = ""

    def start(self) -> None:
        if not self.enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="sync-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._event.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "enabled": self.enabled,
                "pending": self._pending,
                "runs": self._runs,
                "running": self._thread is not None and self._thread.is_alive(),
                "last_error": self._last_error,
            }


@dataclass
class AppConfig:
    """Explicit application configuration (no module-level mutable globals)."""

    db_path: str = DB_PATH_DEFAULT
    host: str = "127.0.0.1"
    port: int = 8081
    auto_sync_enabled: bool = True
    sync_cooldown: float = DEFAULT_SYNC_COOLDOWN
    freshness_monitor_enabled: bool = True
    freshness_interval: float = DEFAULT_FRESHNESS_INTERVAL
    background_sync: bool = True


class AppState:
    """Owns the per-server sync worker, freshness monitor and auto-sync state."""

    def __init__(self, config: AppConfig, auto_sync: AutoSyncManager | None = None) -> None:
        self.config = config
        self.auto_sync = auto_sync or AutoSyncManager()
        cooldown = max(0.0, float(config.sync_cooldown))
        self.monitor = FreshnessMonitor(
            config.db_path,
            config.freshness_interval,
            self.auto_sync,
            cooldown,
            sync_enabled=config.auto_sync_enabled,
        )
        self.sync_worker = SyncWorker(
            config.db_path,
            self.auto_sync,
            cooldown,
            enabled=config.auto_sync_enabled,
        )

    def start(self) -> None:
        if self.config.freshness_monitor_enabled:
            self.monitor.start()
        if self.config.background_sync and self.config.auto_sync_enabled:
            self.sync_worker.start()

    def stop(self) -> None:
        self.sync_worker.stop()
        self.monitor.stop()


def create_app(
    config: AppConfig | None = None,
    *,
    auto_sync: AutoSyncManager | None = None,
) -> tuple[ThreadingHTTPServer, AppState]:
    """Build an isolated server + handler class bound to ``config``.

    The legacy ``Handler`` class attributes remain as defaults for tests and
    embedders that instantiate ``Handler`` directly; production callers use
    this factory instead of mutating globals.
    """
    config = config or AppConfig()
    state = AppState(config, auto_sync=auto_sync)
    handler_cls = type(
        "ConfiguredHandler",
        (Handler,),
        {
            "db_path": config.db_path,
            "auto_sync_enabled": config.auto_sync_enabled,
            "sync_cooldown": max(0.0, float(config.sync_cooldown)),
            "freshness_monitor": state.monitor,
            "app_state": state,
        },
    )
    server = ThreadingHTTPServer((config.host, config.port), handler_cls)
    return server, state


def _fmt_num(n: int) -> str:
    return str(n).zfill(2)


def _issue_picker(
    issues: list[str],
    selected_issue: str,
    *,
    target: str,
) -> str:
    options_html = "".join(
        f"<option value='{html.escape(i)}' {'selected' if i == selected_issue else ''}>{html.escape(display_issue(i))}</option>"
        for i in issues
    )
    # The home page always renders the newest draw; historical issues are
    # opened through the dedicated /issue route so stale links cannot pin
    # the dashboard to an old issue.
    action = "/review" if target == "review" else "/issue"
    form_attrs = f"action='{action}'"
    return (
        f"<div class='card'><form method='get' {form_attrs} class='picker'>"
        "<label>选择开奖期数：</label>"
        f"<select name='issue'>{options_html}</select>"
        "<button type='submit'>查看</button>"
        "</form></div>"
    )


def _pool_line(
    label: str,
    nums: list[int],
    winning_main: set[int] | None = None,
    hit_count: int | None = None,
    hit_rate: float | None = None,
    special: int | None = None,
    special_text: str | None = None,
    matched_text: str | None = None,
) -> str:
    chips = []
    for i, n in enumerate(nums):
        cls = "pool-num pool-hit" if winning_main and int(n) in winning_main else "pool-num"
        chips.append(f"<span class='{cls}' style='--d:{i * 0.03:.2f}s'>{_fmt_num(int(n))}</span>")
    meta = []
    if special is not None:
        meta.append(f"特别号 {_fmt_num(int(special))}")
    if hit_count is not None:
        hit_text = f"命中 {hit_count}/6"
        if matched_text:
            hit_text += f" {matched_text}"
        meta.append(hit_text)
    if hit_rate is not None:
        meta.append(f"命中率 {hit_rate * 100:.2f}%")
    if special_text:
        meta.append(f"特别号 {html.escape(special_text)}")
    meta_html = " <span class='pool-meta'>｜ " + " ｜ ".join(meta) + "</span>" if meta else ""
    bar = _rate_bar(hit_rate) if hit_rate is not None else ""
    return (
        "<div class='pool-row'>"
        f"<div class='pool-row-top'><span class='pool-label'>{html.escape(label)}</span>"
        f"<span class='pool-nums'>{''.join(chips)}</span>{meta_html}</div>{bar}</div>"
    )


# 设计令牌层唯一真源：design_tokens.css（与 web_app.py 同目录，随仓库提交）。
# 采用「后加载覆盖」注入 <style>：令牌层的 24 个兼容别名覆盖 _BASE_CSS 内联
# :root 中的同名变量，语义/组件层随之生效，实现渐进迁移而零改动旧规则。
# 文件缺失时返回空串，内联 :root 自动兜底，单文件拷贝或异常部署下页面仍完整可用。
DESIGN_TOKENS_PATH = Path(__file__).with_name("design_tokens.css")


def _load_design_tokens() -> str:
    try:
        return DESIGN_TOKENS_PATH.read_text(encoding="utf-8")
    except OSError:
        return ""


_DESIGN_TOKENS_CSS = _load_design_tokens()


_BASE_CSS = """
    :root {
      --bg:#eef2f9; --bg2:#f7f9fd; --surface:#ffffff; --surface2:#f5f8fd;
      --line:#e3e9f3; --line-strong:#cbd5e1; --text:#16223c; --text2:#48587a;
      --muted:#7b89a5; --accent:#3b5bdb; --accent2:#4263eb; --accent-soft:#e9efff;
      --teal:#0ca678; --amber:#f08c00; --red:#e03131;
      --hit:#f59f00; --hit-special:#e03131;
      --shadow-sm:0 1px 2px rgba(16,24,40,.06),0 1px 3px rgba(16,24,40,.04);
      --shadow:0 4px 8px -2px rgba(16,24,40,.08),0 12px 28px -10px rgba(16,24,40,.14);
      --radius:16px; --radius-sm:10px;
      --ease:cubic-bezier(.22,.61,.36,1);
      --glow:rgba(59,91,219,.26);
      --grad:linear-gradient(135deg,#4263eb,#3b5bdb 55%,#5b7cf0);
    }
    * { box-sizing:border-box; }
    html { scroll-behavior:smooth; }
    #ms-progress { position:fixed; top:0; left:0; height:3px; width:0; z-index:200;
      background:linear-gradient(90deg,var(--accent),var(--teal)); box-shadow:0 0 12px var(--glow);
      transition:width .12s linear; }
    .motion-ready .app-header { animation:ms-rise-in .6s var(--ease) both; }
    .skip-link { position:absolute; left:-9999px; top:0; z-index:100; background:var(--accent); color:var(--fx-white); padding:8px 14px; border-radius:0 0 8px 0; text-decoration:none; }
    .skip-link:focus { left:0; }
    html { -webkit-text-size-adjust:100%; }
    body { margin:0; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;
      background:linear-gradient(160deg,var(--bg) 0%,var(--bg2) 100%); background-attachment:fixed;
      color:var(--text); line-height:1.55; -webkit-font-smoothing:antialiased; }
    a { color:var(--accent); text-decoration:none; }
    .wrap { max-width:1180px; margin:0 auto; padding:24px 18px 48px; }

    .app-header { position:relative; isolation:isolate; overflow:hidden;
      display:flex; justify-content:space-between; align-items:center; gap:18px; flex-wrap:wrap;
      margin-bottom:22px; padding:18px 22px; border:1px solid var(--line);
      border-radius:var(--radius); box-shadow:var(--shadow);
      background:var(--header-bg); }
    .app-header::before { content:''; position:absolute; left:0; right:0; top:0; height:3px;
      background:var(--brand-gradient); }
    .app-header::after { content:''; position:absolute; z-index:-1; right:-46px; top:-74px;
      width:220px; height:220px; border-radius:50%;
      background:var(--fx-header-halo);
      animation:ms-breathe 6s ease-in-out infinite; }
    .brand { display:flex; align-items:center; gap:14px; }
    .brand-mark { flex:none; width:52px; height:52px; border-radius:15px; display:flex; align-items:center;
      justify-content:center; font-size:17px; font-weight:800; letter-spacing:-.5px; color:var(--fx-white);
      background:var(--grad); box-shadow:var(--fx-brand-mark-shadow);
      animation:ms-mark-float 5s ease-in-out infinite; }
    .brand-mark span { opacity:.65; margin:0 1px; }
    .brand-text h1 { margin:0; font-size:clamp(18px,2.4vw,24px); letter-spacing:-.3px; }
    .brand-sub { margin:2px 0 0; color:var(--muted); font-size:12px; }
    .nav { display:flex; flex-wrap:wrap; gap:6px; background:var(--surface2); padding:5px;
      border:1px solid var(--line); border-radius:999px; }
    .nav a { padding:8px 18px; border-radius:999px; font-size:14px; font-weight:600; color:var(--text2);
      transition:background .18s,color .18s; }
    .nav a:hover { background:var(--accent-soft); color:var(--accent); }
    .nav a.active { background:var(--accent); color:var(--fx-white); box-shadow:var(--fx-nav-active-shadow); }

    .kpi-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:14px; margin-bottom:20px; }
    .kpi-card { background:var(--kpi-bg); border:1px solid var(--line); border-radius:var(--radius);
      padding:16px 18px; box-shadow:var(--shadow-sm); position:relative; overflow:hidden; }
    .kpi-card::after { content:''; position:absolute; right:-22px; bottom:-26px; width:86px; height:86px;
      border-radius:50%; background:var(--fx-kpi-halo); pointer-events:none; }
    .kpi-card::before { content:''; position:absolute; left:0; top:0; bottom:0; width:3px; background:var(--accent); }
    .kpi-card.kpi-teal::before { background:var(--teal); }
    .kpi-card.kpi-amber::before { background:var(--amber); }
    .kpi-card.kpi-red::before { background:var(--red); }
    .kpi-label { font-size:12px; color:var(--muted); font-weight:600; letter-spacing:.3px; }
    .kpi-value { font-size:clamp(20px,2.6vw,28px); font-weight:800; margin-top:4px; letter-spacing:-.5px; line-height:1.2; }
    /* 首批合规色替换：数值为文字，改用 *-text token（fill 仅用于图形，见 ::before） */
    .kpi-card.kpi-teal .kpi-value { color:var(--badge-teal-color); }
    .kpi-card.kpi-amber .kpi-value { color:var(--badge-amber-color); }
    .kpi-card.kpi-red .kpi-value { color:var(--color-danger-text); }
    .kpi-hint { font-size:12px; color:var(--muted); margin-top:3px; }

    .section-head { display:flex; align-items:baseline; gap:10px; flex-wrap:wrap; margin:22px 0 12px; }
    .section-head h3 { margin:0; font-size:17px; letter-spacing:-.2px; }
    .section-hint { font-size:12px; color:var(--muted); }
    /* 策略卡片排序控件（Component 层令牌，无写死色值） */
    .sort-bar { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin:-4px 0 12px; }
    .sort-bar label { font-size:var(--text-sm); color:var(--text2); font-weight:600; }
    .sort-bar select, .sort-bar button { font-size:var(--text-sm); padding:7px 12px; border:1px solid var(--line-strong);
      border-radius:var(--radius-sm); background:var(--surface); color:var(--text); }
    .sort-bar button { background:var(--accent-soft); color:var(--accent); border-color:var(--accent);
      font-weight:700; cursor:pointer; }
    .sort-bar button:hover { background:var(--accent2); color:var(--fx-white); }
    .sort-status { font-size:var(--text-xs); color:var(--muted); }
    .rank-badge { display:inline-flex; min-width:28px; height:20px; padding:0 6px; margin-right:8px;
      border-radius:var(--radius-sm); background:var(--accent-soft); color:var(--accent);
      font-size:var(--text-2xs); font-weight:700; align-items:center; justify-content:center; }
    .sort-flash .strategy-card { animation:ms-sort-flash .45s var(--ease); }
    .card { background:var(--surface); border:1px solid var(--line); border-radius:var(--radius);
      padding:16px 18px; margin-bottom:14px; box-shadow:var(--shadow-sm); }
    .card-title { font-weight:700; font-size:15px; margin-bottom:4px; }
    .card-head { display:flex; justify-content:space-between; align-items:baseline; gap:10px; flex-wrap:wrap; margin-bottom:10px; }
    .grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(280px,1fr)); gap:14px; }
    .grid5 { display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:10px; }
    .stack { display:flex; flex-direction:column; gap:12px; }
    .muted { color:var(--muted); font-size:12.5px; }
    .badge { display:inline-block; padding:3px 10px; border-radius:999px; font-size:11px; font-weight:700;
      background:var(--accent-soft); color:var(--accent); }
    .badge-teal { background:var(--badge-teal-bg); color:var(--badge-teal-color); }
    .badge-amber { background:var(--badge-amber-bg); color:var(--badge-amber-color); }

    .ball-row { display:flex; flex-wrap:wrap; gap:7px; margin-top:10px; }
    .ball { position:relative; overflow:hidden; display:inline-flex; width:36px; height:36px; border-radius:50%;
      background:var(--ball-bg); color:var(--fx-white); align-items:center;
      justify-content:center; font-weight:800; font-size:14px;
      box-shadow:var(--fx-ball-shadow); }
    .ball::after { content:''; position:absolute; inset:0; border-radius:50%; pointer-events:none; opacity:.5;
      background:var(--fx-ball-shine);
      background-size:220% 100%; animation:ms-shine 5s linear infinite; }
    .special { background:var(--ball-special-bg); box-shadow:var(--fx-ball-special-shadow); }
    .hit { background:var(--ball-hit-bg); color:var(--color-hit-text); box-shadow:var(--fx-ball-hit-shadow); }
    .hit-special { background:var(--ball-hit-special-bg); color:var(--fx-white); box-shadow:var(--fx-ball-hit-special-shadow); }
    .ball-sm { width:28px; height:28px; font-size:12px; }

    .pool-list { display:flex; flex-direction:column; gap:10px; margin-top:10px; }
    .pool-row { font-size:13.5px; color:var(--text2); }
    .pool-row-top { display:flex; align-items:flex-start; gap:8px; flex-wrap:wrap; }
    .pool-label { color:var(--text); font-weight:700; flex:none; min-width:46px; }
    .pool-nums { display:flex; flex-wrap:wrap; gap:5px; }
    .pool-num { display:inline-flex; min-width:28px; height:28px; padding:0 6px; border-radius:8px;
      background:var(--surface2); border:1px solid var(--line); align-items:center; justify-content:center;
      text-align:center; font-weight:700; font-size:12px; color:var(--text); }
    .pool-hit { background:var(--color-hit-bg); border-color:var(--fx-pool-hit-border); color:var(--color-hit-bg-text); }
    .pool-meta { color:var(--muted); font-size:12px; }
    .rate-bar { height:6px; border-radius:999px; background:var(--surface2); margin-top:6px; overflow:hidden; border:1px solid var(--line); }
    .rate-bar-fill { position:relative; overflow:hidden; height:100%; border-radius:999px;
      background:linear-gradient(90deg,var(--teal),var(--accent)); transition:width .3s; }
    .rate-bar-fill::after { content:''; position:absolute; inset:0; pointer-events:none;
      background:var(--fx-rate-shine);
      background-size:200% 100%; animation:ms-shine 2.8s linear infinite; }
    .rate-bar-fill.rate-low { background:var(--rate-low-bg); }
    .rate-bar-fill.rate-mid { background:var(--rate-mid-bg); }

    .table-wrap { width:100%; overflow-x:auto; -webkit-overflow-scrolling:touch; border-radius:var(--radius-sm); }
    table { width:100%; border-collapse:separate; border-spacing:0; background:var(--surface);
      border:1px solid var(--line); border-radius:var(--radius-sm); overflow:hidden; }
    th, td { padding:10px 12px; text-align:left; font-size:13px; border-bottom:1px solid var(--line); }
    th { background:var(--surface2); color:var(--text2); font-weight:700; white-space:nowrap; font-size:12px; }
    tbody tr:last-child td { border-bottom:none; }
    tbody tr:nth-child(even) { background:var(--surface2); }

    .picker { display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
    .picker label { font-size:14px; font-weight:600; color:var(--text2); }
    .picker select, .picker button { font-size:14px; padding:9px 14px; border:1px solid var(--line-strong);
      border-radius:9px; background:var(--surface); color:var(--text); }
    .picker button { background:var(--accent); color:var(--fx-white); border-color:var(--accent); font-weight:600; cursor:pointer; }
    .picker button:hover { background:var(--accent2); }
    .page-btn { display:inline-flex; min-width:34px; height:34px; padding:0 10px; border-radius:8px;
      background:var(--surface); border:1px solid var(--line); align-items:center; justify-content:center;
      font-size:13px; font-weight:600; color:var(--text2); margin-right:5px; }
    a.page-btn:hover { background:var(--accent-soft); color:var(--accent); border-color:var(--accent); }
    .page-btn.page-current { background:var(--accent); color:var(--fx-white); border-color:var(--accent); }
    .empty-state { color:var(--muted); font-size:13px; padding:6px 0; }
    .app-footer { text-align:center; color:var(--muted); font-size:11px; margin-top:28px; }

    /* Motion: progressive enhancement, activated by JS via .motion-ready */
    @keyframes ms-rise-in { from { opacity:0; transform:translateY(14px); } to { opacity:1; transform:none; } }
    @keyframes ms-pop-in { 0% { opacity:0; transform:scale(.4); } 70% { opacity:1; transform:scale(1.12); } 100% { transform:scale(1); } }
    @keyframes ms-bar-grow { from { transform:scaleX(0); } to { transform:scaleX(1); } }
    @keyframes ms-shine { 0% { background-position:0% 50%; } 100% { background-position:200% 50%; } }
    @keyframes ms-breathe { 0%,100% { opacity:.75; transform:scale(1); } 50% { opacity:.35; transform:scale(1.12); } }
    @keyframes ms-mark-float { 0%,100% { transform:translateY(0); } 50% { transform:translateY(-3px); } }
    @keyframes ms-sort-flash { from { box-shadow:0 0 0 2px var(--accent); } to { box-shadow:var(--shadow-sm); } }
    /* Scroll reveal: elements start hidden only after JS opts in, with stagger via --rd */
    .motion-ready .ms-reveal { opacity:0; transform:translateY(20px);
      transition:opacity .66s var(--ease), transform .66s var(--ease); transition-delay:var(--rd,0s); }
    .motion-ready .ms-reveal.in-view { opacity:1; transform:none; }
    .motion-ready .app-header { animation:ms-rise-in .6s var(--ease) both; }
    .motion-ready .kpi-grid .kpi-card:nth-child(1) { --rd:.04s; }
    .motion-ready .kpi-grid .kpi-card:nth-child(2) { --rd:.09s; }
    .motion-ready .kpi-grid .kpi-card:nth-child(3) { --rd:.14s; }
    .motion-ready .kpi-grid .kpi-card:nth-child(4) { --rd:.19s; }
    .motion-ready .grid .card:nth-child(1) { --rd:.05s; }
    .motion-ready .grid .card:nth-child(2) { --rd:.1s; }
    .motion-ready .grid .card:nth-child(3) { --rd:.15s; }
    .motion-ready .grid .card:nth-child(4) { --rd:.2s; }
    .motion-ready .grid .card:nth-child(5) { --rd:.25s; }
    .motion-ready .grid .card:nth-child(6) { --rd:.3s; }
    .motion-ready .grid .card:nth-child(n+7) { --rd:.34s; }
    .motion-ready .ms-reveal.in-view .ball-row .ball,
    .motion-ready .ms-reveal.in-view .pool-num { animation:ms-pop-in .38s cubic-bezier(.34,1.56,.64,1) both; animation-delay:calc(var(--rd,0s) + var(--d,0s)); }
    .motion-ready .ms-reveal.in-view .rate-bar-fill { transform-origin:left; animation:ms-bar-grow .9s var(--ease) both; animation-delay:calc(var(--rd,0s) + var(--d,0s)); }
    .ball { transition:transform .18s ease, box-shadow .18s ease; }
    .ball:hover { transform:translateY(-3px) scale(1.1); box-shadow:var(--fx-ball-hover-shadow); }
    .kpi-card { transition:transform .2s ease, box-shadow .2s ease; }
    .kpi-card:hover { transform:translateY(-3px); box-shadow:var(--shadow); }
    .card { transition:box-shadow .2s ease; }
    .card:hover { box-shadow:var(--shadow); }
    .nav a { transition:background .18s,color .18s; }
    .badge { transition:transform .18s ease; }
    tbody tr { transition:background .15s ease; }
    tbody tr:hover { background:var(--accent-soft); }
    a.page-btn, .page-btn { transition:transform .15s ease, background .15s ease, color .15s ease; }
    a.page-btn:hover { transform:translateY(-2px); }
    .count-up { font-variant-numeric:tabular-nums; }
    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after { animation:none !important; transition:none !important; }
    }

    @media (max-width: 768px) {
      .wrap { padding:14px 12px 32px; }
      .app-header { padding:14px; }
      .nav { width:100%; border-radius:var(--radius-sm); justify-content:space-between; }
      .nav a { flex:1; text-align:center; padding:8px 6px; }
      .card { padding:14px; border-radius:var(--radius-sm); }
      .grid { grid-template-columns:1fr; }
      .grid5 { grid-template-columns:repeat(2,minmax(0,1fr)); }
      .kpi-grid { grid-template-columns:repeat(2,minmax(0,1fr)); gap:10px; }
      .picker { align-items:stretch; }
      .picker select, .picker button { width:100%; }
      th, td { padding:8px 6px; font-size:12px; white-space:nowrap; }
      .ball { width:30px; height:30px; font-size:13px; }
    }
    @media (max-width: 520px) {
      .grid5 { grid-template-columns:1fr; }
      .kpi-grid { grid-template-columns:1fr 1fr; }
      .brand-sub { display:none; }
    }
"""

_MOTION_JS = """
<script>
(function () {
  try {
    var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    var root = document.documentElement;

    // Reading progress — available regardless of motion preference.
    var prog = document.createElement('div');
    prog.id = 'ms-progress';
    prog.setAttribute('aria-hidden', 'true');
    document.body.appendChild(prog);
    function onScroll() {
      var h = document.documentElement;
      var max = h.scrollHeight - h.clientHeight;
      prog.style.width = (max > 0 ? (h.scrollTop / max) * 100 : 0) + '%';
    }
    window.addEventListener('scroll', onScroll, {passive:true});
    window.addEventListener('resize', onScroll);
    onScroll();

    // Highlight the active navigation entry.
    var path = (location.pathname || '').toLowerCase();
    var links = document.querySelectorAll('.nav a');
    for (var n = 0; n < links.length; n++) {
      var href = (links[n].getAttribute('href') || '').toLowerCase();
      var isHome = path.indexOf('review') < 0 && path.indexOf('history') < 0;
      if ((isHome && (href === '/' || href.indexOf('index') >= 0)) ||
          (path.indexOf('review') >= 0 && href.indexOf('review') >= 0) ||
          (path.indexOf('history') >= 0 && href.indexOf('history') >= 0)) {
        links[n].classList.add('active');
      }
    }

    // 策略卡片按命中率动态排序：服务端已输出默认（6 号池命中率 高→低）顺序，
    // 这里允许切换命中率口径与方向；reduced-motion 下同样可用（只禁用装饰动画）。
    var sortSelect = document.getElementById('strategy-sort');
    var sortGrid = document.getElementById('strategy-grid');
    if (sortSelect && sortGrid) {
      var dirBtn = document.getElementById('strategy-sort-dir');
      var sortStatus = document.getElementById('strategy-sort-status');
      var sortLabels = {'6':'6 号池命中率','10':'10 号池命中率','14':'14 号池命中率','20':'20 号池命中率'};
      function applySort() {
        var key = sortSelect.value;
        var desc = !dirBtn || dirBtn.getAttribute('data-dir') !== 'asc';
        var nodes = Array.prototype.slice.call(sortGrid.querySelectorAll('.strategy-card'));
        nodes.sort(function (a, b) {
          var av = parseFloat(a.getAttribute('data-rate-' + key));
          var bv = parseFloat(b.getAttribute('data-rate-' + key));
          if (isNaN(av)) av = -1;
          if (isNaN(bv)) bv = -1;
          if (av < 0) return 1;      // 无命中率数据的卡片始终垫底
          if (bv < 0) return -1;
          if (bv !== av) return desc ? bv - av : av - bv;
          return (a.getAttribute('data-strategy') || '').localeCompare(b.getAttribute('data-strategy') || '');
        });
        for (var s = 0; s < nodes.length; s++) {
          sortGrid.appendChild(nodes[s]);
          var slot = nodes[s].querySelector('[data-rank-slot]');
          if (slot) slot.textContent = '#' + (s + 1);
        }
        if (sortStatus) sortStatus.textContent = '按 ' + (sortLabels[key] || key) + ' · ' + (desc ? '高 → 低' : '低 → 高');
        sortGrid.classList.remove('sort-flash');
        void sortGrid.offsetWidth;
        sortGrid.classList.add('sort-flash');
      }
      sortSelect.addEventListener('change', applySort);
      if (dirBtn) dirBtn.addEventListener('click', function () {
        var asc = dirBtn.getAttribute('data-dir') === 'asc';
        dirBtn.setAttribute('data-dir', asc ? 'desc' : 'asc');
        dirBtn.textContent = asc ? '高 → 低' : '低 → 高';
        applySort();
      });
    }

    if (reduce) return;
    root.classList.add('motion-ready');

    // Scroll-triggered reveal with per-container stagger.
    var targets = document.querySelectorAll('.app-header, .kpi-card, .card, .section-head, .table-wrap, .picker');
    var seq = new WeakMap();
    for (var i = 0; i < targets.length; i++) {
      var el = targets[i];
      if (el.classList.contains('app-header')) continue;
      el.classList.add('ms-reveal');
      var parent = el.parentElement;
      var idx = parent ? (seq.get(parent) || 0) : 0;
      if (parent) seq.set(parent, idx + 1);
      el.style.setProperty('--rd', (Math.min(idx, 6) * 0.055).toFixed(3) + 's');
    }
    var reveal = document.querySelectorAll('.ms-reveal');
    function showAll() {
      for (var q = 0; q < reveal.length; q++) reveal[q].classList.add('in-view');
    }
    if ('IntersectionObserver' in window) {
      var io = new IntersectionObserver(function (entries) {
        entries.forEach(function (e) {
          if (e.isIntersecting) { e.target.classList.add('in-view'); io.unobserve(e.target); }
        });
      }, {threshold:0.06, rootMargin:'0px 0px -24px 0px'});
      for (var r = 0; r < reveal.length; r++) io.observe(reveal[r]);
      // Safety net: never leave content hidden if scrolling never happens
      // (static snapshots, print, embedded previews).
      setTimeout(showAll, 1200);
    } else {
      showAll();
    }

    // Count-up for plain integer KPIs.
    var nodes = document.querySelectorAll('[data-count]');
    for (var c = 0; c < nodes.length; c++) {
      (function (el) {
        var target = parseInt(el.getAttribute('data-count'), 10);
        if (isNaN(target)) return;
        var dur = 950, start = null;
        function step(ts) {
          if (start === null) start = ts;
          var p = Math.min(1, (ts - start) / dur);
          var eased = 1 - Math.pow(1 - p, 3);
          el.textContent = String(Math.round(target * eased));
          if (p < 1) requestAnimationFrame(step);
          else el.textContent = String(target);
        }
        requestAnimationFrame(step);
      })(nodes[c]);
    }
  } catch (e) {}
})();
</script>
"""


def _kpi(label: str, value: str, hint: str = "", tone: str = "") -> str:
    tone_cls = f" kpi-{tone}" if tone else ""
    hint_html = f"<div class='kpi-hint'>{html.escape(str(hint))}</div>" if hint else ""
    text = str(value)
    # Only animate plain integers; keep issue numbers, dates and "--" static.
    count_attrs = ""
    shown = html.escape(text)
    if re.fullmatch(r"\d+", text):
        count_attrs = f" data-count='{text}'"
    return (
        f"<div class='kpi-card{tone_cls}'>"
        f"<div class='kpi-label'>{html.escape(str(label))}</div>"
        f"<div class='kpi-value count-up'{count_attrs}>{shown}</div>"
        f"{hint_html}</div>"
    )


def _section(title: str, hint: str = "") -> str:
    hint_html = f"<span class='section-hint'>{html.escape(str(hint))}</span>" if hint else ""
    return f"<div class='section-head'><h3>{html.escape(str(title))}</h3>{hint_html}</div>"


def _rate_bar(rate: float, delay: float = 0.0) -> str:
    pct = max(0.0, min(1.0, float(rate)))
    tone = "rate-low" if pct < 0.12 else ("rate-mid" if pct < 0.25 else "")
    d = f"--d:{delay:.2f}s;" if delay else ""
    return (
        "<div class='rate-bar' title='主号命中率（命中数/6）'>"
        f"<div class='rate-bar-fill {tone}' style='{d}width:{pct * 100:.1f}%'></div></div>"
    )


def _ball_row(nums: list[int], special: int | None = None, hits: set[int] | None = None) -> str:
    balls = []
    for i, n in enumerate(nums):
        cls = "ball hit" if hits and int(n) in hits else "ball"
        balls.append(f"<span class='{cls}' style='--d:{i * 0.04:.2f}s'>{_fmt_num(int(n))}</span>")
    if special is not None:
        balls.append(
            f"<span class='ball special' style='--d:{len(nums) * 0.04:.2f}s'>{_fmt_num(int(special))}</span>"
        )
    return "<div class='ball-row'>" + "".join(balls) + "</div>"


def _layout(title: str, body: str) -> str:
    home_href, review_href, history_href = "/", "/review", "/history"
    assessment_href = "/assessment"
    return f"""<!doctype html>
<html lang=\"zh-HK\">
<head>
  <meta charset=\"utf-8\" />
  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
  <meta name=\"description\" content=\"香港六合彩本地数据分析看板：开奖、预测、复盘与历史统计\" />
  <meta name=\"theme-color\" content=\"#3b5bdb\" />
  <meta name=\"color-scheme\" content=\"light\" />
  <meta property=\"og:type\" content=\"website\" />
  <meta property=\"og:title\" content=\"{html.escape(title)} · 香港六合彩本地看板\" />
  <meta property=\"og:description\" content=\"香港六合彩本地数据分析看板：开奖、预测、复盘与历史统计\" />
  <link rel=\"icon\" href=\"data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 64 64%22><rect width=%2264%22 height=%2264%22 rx=%2214%22 fill=%22%233b5bdb%22/><text x=%2232%22 y=%2243%22 font-size=%2234%22 text-anchor=%22middle%22 fill=%22%23fff%22 font-family=%22sans-serif%22>6</text></svg>\" />
  <title>{html.escape(title)}</title>
  <style>{_BASE_CSS}
{_DESIGN_TOKENS_CSS}</style>
</head>
<body>
  <a class=\"skip-link\" href=\"#main-content\">跳转到主要内容</a>
  <div class=\"wrap\">
    <header class=\"app-header\">
      <div class=\"brand\">
        <div class=\"brand-mark\">6<span>/</span>49</div>
        <div class=\"brand-text\">
          <h1>香港六合彩本地看板</h1>
          <p class=\"brand-sub\">Mark Six · 本地数据分析与预测</p>
        </div>
      </div>
      <nav class=\"nav\" aria-label=\"主导航\">
        <a href=\"{home_href}\">预测看板</a>
        <a href=\"{review_href}\">复盘总览</a>
        <a href=\"{history_href}\">历史开奖</a>
        <a href=\"{assessment_href}\">评估报告</a>
      </nav>
    </header>
    <main id=\"main-content\">{body}</main>
    <footer class=\"app-footer\">本地数据看板 · 仅供数据分析参考，不构成任何投注建议</footer>
  </div>
{_MOTION_JS}</body>
</html>"""


ASSESSMENT_TEMPLATE = Path(__file__).with_name("assessment.html")


def render_assessment() -> str:
    """Render the external-feature feasibility report as a site page."""
    template = ASSESSMENT_TEMPLATE.read_text(encoding="utf-8")
    links = {
        "__HOME_HREF__": "/",
        "__REVIEW_HREF__": "/review",
        "__HISTORY_HREF__": "/history",
        "__ASSESSMENT_HREF__": "/assessment",
    }
    for placeholder, href in links.items():
        template = template.replace(placeholder, href)
    # 令牌层后加载覆盖报告页自身的 :root，与看板共用唯一真源。
    return template.replace("__DESIGN_TOKENS_CSS__", _DESIGN_TOKENS_CSS)


def render_home(
    db_path: str,
    issue_no: str = "",
    *,
    _conn: DuckDBDatabase | None = None,
) -> str:
    with _open_db(db_path, _conn) as conn:
        latest = get_latest_draw(conn)
        sync_state = get_sync_state(conn)
        issues = get_draw_issues_desc(conn, limit=400)
        selected_issue = issue_no if issue_no in issues else (issues[0] if issues else "")

        selected_draw = None
        if selected_issue:
            selected_draw = conn.execute(
                "SELECT issue_no, draw_date, numbers_json, special_number FROM draws WHERE issue_no = ?",
                (selected_issue,),
            ).fetchone()
        selected_runs = (
            conn.execute(
                """
                SELECT
                  id, issue_no, strategy, status,
                  hit_count, hit_rate,
                  hit_count_10, hit_rate_10,
                  hit_count_14, hit_rate_14,
                  hit_count_20, hit_rate_20,
                  COALESCE(special_hit, 0) AS special_hit
                FROM prediction_runs
                WHERE issue_no = ?
                ORDER BY strategy ASC
                """,
                (selected_issue,),
            ).fetchall()
            if selected_issue
            else []
        )
        pending_all = get_pending_runs(conn, limit=40)
        next_issue = str(pending_all[0]["issue_no"]) if pending_all else ""
        next_runs = [r for r in pending_all if str(r["issue_no"]) == next_issue]
        home_run_ids = [int(r["id"]) for r in selected_runs] + [int(r["id"]) for r in next_runs]
        home_picks = get_picks_for_runs(conn, home_run_ids)
        home_pools = get_pools_for_runs(conn, home_run_ids, (10, 14, 20))
        mining_diag = mining_diagnostics(conn)
        adaptive_status = adaptive_cold_start_report(conn)
        special_note_html = f"<div class='muted' style='margin:0 0 12px'>{html.escape(SPECIAL_REFERENCE_NOTE)}</div>"
        adaptive_note_html = (
            f"<div class='muted' style='margin:0 0 12px'>{html.escape(str(adaptive_status['note']))}</div>"
            if not adaptive_status.get("enabled", False)
            else ""
        )

        latest_html = "<p class='muted'>暂无开奖数据</p>"
        if latest:
            nums = [int(n) for n in json.loads(latest["numbers_json"])]
            latest_html = (
                f"<div class='card'><div class='card-head'><span class='card-title'>最新开奖 · "
                f"{html.escape(display_issue(latest['issue_no']))}</span><span class='muted'>{html.escape(latest['draw_date'])}</span></div>"
                + _ball_row(nums, int(latest["special_number"]))
                + "<div class='muted'>最后一个红球为特别号</div></div>"
            )

        sync_at = str(sync_state.get("last_sync_at") or "") if sync_state else ""
        sync_source = str(sync_state.get("last_sync_source") or "--") if sync_state else "--"
        kpi_html = (
            "<div class='kpi-grid'>"
            + _kpi("最新开奖期号", display_issue(str(latest["issue_no"])) if latest else "--",
                   str(latest["draw_date"]) if latest else "暂无数据", tone="teal")
            + _kpi("下期预测", display_issue(next_issue) or "--", f"{len(next_runs)} 个策略待开奖", tone="amber")
            + _kpi("本期策略数", str(len(selected_runs)), "策略回测/预测", tone="")
            + _kpi("最近同步", sync_at[:10] if sync_at else "--", f"数据源 {sync_source}", tone="")
            + "</div>"
        )

        # Freshness is recomputed on every render, so the badge always reflects
        # the real state even if no request-triggered sync has run recently.
        freshness_report = assess_freshness(conn)
        freshness_status = str(freshness_report["status"])
        reason_labels = {
            "draw_overdue": "开奖数据滞后",
            "check_overdue": f"检测信号超过 {FRESHNESS_MAX_CHECK_AGE_SECONDS / 3600:.0f} 小时",
            "no_check_signal": "尚无同步/检查记录",
            "no_draws": "暂无开奖数据",
            "invalid_draw_date": "开奖日期异常",
        }
        reasons = [str(r) for r in freshness_report["reasons"]]
        if freshness_status == "fresh":
            status_badge = "<span class='badge badge-teal'>数据新鲜</span>"
            draw_age = freshness_report["draw_age_days"]
            status_hint = (
                f"距最近开奖 {draw_age:.1f} 天"
                if isinstance(draw_age, (int, float))
                else ""
            )
        elif freshness_status == "stale":
            status_badge = "<span class='badge badge-amber'>待更新</span>"
            status_hint = "、".join(reason_labels.get(r, r) for r in reasons)
        else:
            status_badge = "<span class='badge'>暂无数据</span>"
            status_hint = "、".join(reason_labels.get(r, r) for r in reasons)

        freshness_parts = []
        if sync_state:
            if sync_state.get("last_sync_at"):
                freshness_parts.append(
                    f"最近同步: {html.escape(sync_state['last_sync_at'])} "
                    f"({html.escape(sync_state.get('last_sync_source', '--'))}, "
                    f"{html.escape(display_issue(sync_state.get('last_sync_issue', '--')))}"
                    ")"
                )
            if sync_state.get("last_check_at"):
                freshness_parts.append(
                    f"最近检查: {html.escape(sync_state['last_check_at'])} "
                    f"({html.escape(sync_state.get('last_check_source', '--'))})"
                )
        display_parts = ([status_hint] if status_hint else []) + freshness_parts
        if not display_parts:
            display_parts = ["暂无同步记录"]
        freshness_html = (
            "<div class='muted' style='margin:-8px 0 14px'>"
            + status_badge
            + " 数据更新："
            + " ｜ ".join(display_parts)
            + "</div>"
        )

        picker_html = _issue_picker(
            issues,
            selected_issue,
            target="home",
        )

        draw_html = "<div class='card'>暂无该期开奖数据</div>"
        winning_main: set[int] = set()
        winning_special: int | None = None
        selected_date_text = ""
        selected_is_latest = bool(latest and selected_issue and str(latest["issue_no"]) == str(selected_issue))
        if selected_is_latest:
            latest_html = ""
        if selected_draw:
            nums = [int(n) for n in json.loads(selected_draw["numbers_json"])]
            winning_main = set(nums)
            winning_special = int(selected_draw["special_number"])
            selected_date_text = str(selected_draw["draw_date"])
            draw_html = (
                f"<div class='card'><div class='card-head'><span class='card-title'>开奖期号 · "
                f"{html.escape(display_issue(selected_draw['issue_no']))}</span>"
                f"<span class='muted'>{html.escape(selected_draw['draw_date'])}</span></div>"
                + _ball_row(nums, winning_special)
                + "</div>"
            )

        cards = []
        for r in selected_runs:
            run_id = int(r["id"])
            mains, special = home_picks.get(run_id, ([], None))
            run_pools = home_pools.get(run_id, {})
            pool6 = [int(n) for n in mains]
            pool10 = [int(n) for n in (run_pools.get(10) or pool6)]
            pool14 = [int(n) for n in (run_pools.get(14) or pool6)]
            pool20 = [int(n) for n in (run_pools.get(20) or pool6)]
            strategy_name = strategy_display_label(str(r["strategy"]), mining_diag, adaptive_status)
            # 排序键：依次为 6/10/14/20 号池命中率；-1 表示暂无命中率数据。
            rates: list[float | None] = [-1.0, -1.0, -1.0, -1.0]
            matched = sorted([int(n) for n in pool6 if int(n) in winning_main])
            matched_text = "｜".join(_fmt_num(n) for n in matched) if matched else "--"
            special_hit = special is not None and winning_special is not None and int(special) == winning_special
            if str(r["status"]) == "REVIEWED":
                hit_count = int(r["hit_count"] or 0)
                hit_rate: float | None = float(r["hit_rate"] or 0)
                hit_rate_10: float | None = None if r["hit_rate_10"] is None else float(r["hit_rate_10"])
                hit_rate_14: float | None = None if r["hit_rate_14"] is None else float(r["hit_rate_14"])
                hit_rate_20: float | None = None if r["hit_rate_20"] is None else float(r["hit_rate_20"])

                # Fallback: for old reviewed records without pool-rate columns, recompute from saved pools.
                if winning_main:
                    if hit_rate_10 is None:
                        hit_rate_10 = len([n for n in pool10 if int(n) in winning_main]) / 6.0 if pool10 else None
                    if hit_rate_14 is None:
                        hit_rate_14 = len([n for n in pool14 if int(n) in winning_main]) / 6.0 if pool14 else None
                    if hit_rate_20 is None:
                        hit_rate_20 = len([n for n in pool20 if int(n) in winning_main]) / 6.0 if pool20 else None
                hit_count_10 = len([n for n in pool10 if int(n) in winning_main]) if winning_main else None
                hit_count_14 = len([n for n in pool14 if int(n) in winning_main]) if winning_main else None
                hit_count_20 = len([n for n in pool20 if int(n) in winning_main]) if winning_main else None
                pool_rows = (
                    _pool_line(
                        "6号池",
                        pool6,
                        winning_main=winning_main if winning_main else None,
                        hit_count=hit_count,
                        hit_rate=hit_rate,
                        special=special,
                        special_text=("命中" if int(r["special_hit"] or 0) == 1 else "未中"),
                        matched_text=matched_text,
                    )
                    + _pool_line(
                        "10号池",
                        pool10,
                        winning_main=winning_main if winning_main else None,
                        hit_count=hit_count_10,
                        hit_rate=hit_rate_10,
                        special=special,
                        special_text=("命中" if int(r["special_hit"] or 0) == 1 else "未中"),
                    )
                    + _pool_line(
                        "14号池",
                        pool14,
                        winning_main=winning_main if winning_main else None,
                        hit_count=hit_count_14,
                        hit_rate=hit_rate_14,
                        special=special,
                        special_text=("命中" if int(r["special_hit"] or 0) == 1 else "未中"),
                    )
                    + _pool_line(
                        "20号池",
                        pool20,
                        winning_main=winning_main if winning_main else None,
                        hit_count=hit_count_20,
                        hit_rate=hit_rate_20,
                        special=special,
                        special_text=("命中" if int(r["special_hit"] or 0) == 1 else "未中"),
                    )
                )
                rates = [hit_rate, hit_rate_10, hit_rate_14, hit_rate_20]
            else:
                pool_rows = (
                    _pool_line("6号池", pool6, special=special, special_text="待开奖")
                    + _pool_line("10号池", pool10, special=special, special_text="待开奖")
                    + _pool_line("14号池", pool14, special=special, special_text="待开奖")
                    + _pool_line("20号池", pool20, special=special, special_text="待开奖")
                )
            reviewed_badge = (
                "<span class='badge badge-teal'>已开奖</span>"
                if str(r["status"]) == "REVIEWED"
                else "<span class='badge badge-amber'>待开奖</span>"
            )
            rate_values = [-1.0 if v is None else float(v) for v in rates]
            rate_attrs = " ".join(
                f"data-rate-{size}='{value:.6f}'"
                for size, value in zip((6, 10, 14, 20), rate_values)
            )
            cards.append(
                {
                    "html": (
                        f"<div class='card strategy-card' data-strategy='{html.escape(str(r['strategy']))}' {rate_attrs}>"
                        f"<div class='card-head'><span class='card-title'>"
                        f"<span class='rank-badge' data-rank-slot>#__RANK__</span>{html.escape(strategy_name)}</span>"
                        f"{reviewed_badge}</div>"
                        f"<div class='muted'>期号 {html.escape(display_issue(r['issue_no']))}</div>"
                        f"<div class='pool-list'>{pool_rows}</div></div>"
                    ),
                    "rates": rate_values,
                    "name": str(r["strategy"]),
                }
            )

        if not cards:
            cards_html = "<div class='card'>该期暂无预测记录，请先执行 sync/backtest。</div>"
            sort_html = ""
        else:
            # 服务端默认按 6 号池命中率降序输出（无数据垫底，同名按策略 id 稳定排序）。
            ordered = sorted(
                cards,
                key=lambda c: (0 if c["rates"][0] >= 0 else 1, -c["rates"][0], c["name"]),
            )
            cards_html = "".join(
                card["html"].replace("__RANK__", str(rank))
                for rank, card in enumerate(ordered, 1)
            )
            sortable = sum(1 for c in cards if c["rates"][0] >= 0) > 1
            sort_html = (
                "<div class='sort-bar' role='group' aria-label='策略卡片排序'>"
                "<label for='strategy-sort'>排序依据</label>"
                "<select id='strategy-sort' aria-label='选择命中率口径'>"
                "<option value='6' selected>6 号池命中率</option>"
                "<option value='10'>10 号池命中率</option>"
                "<option value='14'>14 号池命中率</option>"
                "<option value='20'>20 号池命中率</option>"
                "</select>"
                "<button type='button' id='strategy-sort-dir' data-dir='desc' "
                "aria-label='切换排序方向'>高 → 低</button>"
                "<span class='sort-status' id='strategy-sort-status' aria-live='polite'>"
                "按 6 号池命中率 · 高 → 低</span>"
                "</div>"
            ) if sortable else ""

        next_cards = []
        for r in next_runs:
            run_id = int(r["id"])
            mains, special = home_picks.get(run_id, ([], None))
            run_pools = home_pools.get(run_id, {})
            pool6 = [int(n) for n in mains]
            pool10 = [int(n) for n in (run_pools.get(10) or pool6)]
            pool14 = [int(n) for n in (run_pools.get(14) or pool6)]
            pool20 = [int(n) for n in (run_pools.get(20) or pool6)]
            strategy_name = strategy_display_label(str(r["strategy"]), mining_diag, adaptive_status)
            pool_rows = (
                _pool_line("6号池", pool6, special=special, special_text="待开奖")
                + _pool_line("10号池", pool10, special=special, special_text="待开奖")
                + _pool_line("14号池", pool14, special=special, special_text="待开奖")
                + _pool_line("20号池", pool20, special=special, special_text="待开奖")
            )
            next_cards.append(
                "<div class='card'>"
                f"<div class='card-head'><span class='card-title'>{html.escape(strategy_name)}</span>"
                "<span class='badge'>待开奖</span></div>"
                f"<div class='muted'>期号 {html.escape(display_issue(r['issue_no']))}（下期预测）</div>"
                f"<div class='pool-list'>{pool_rows}</div>"
                "</div>"
            )

    next_section = ""
    if next_cards:
        next_section = (
            _section("下期预测", f"期号 {display_issue(next_issue)}")
            + adaptive_note_html
            + special_note_html
            + "<div class='grid'>"
            + "".join(next_cards)
            + "</div>"
        )
    body = (
        kpi_html
        + picker_html
        + latest_html
        + freshness_html
        + draw_html
        + _section("本期回测结果", selected_date_text or "")
        + adaptive_note_html
        + special_note_html
        + sort_html
        + "<div class='grid' id='strategy-grid'>"
        + cards_html
        + "</div>"
        + next_section
    )
    return _layout("预测看板", body)


def render_history(
    db_path: str,
    page: int = 1,
    sort_mode: str = "rate",
    *,
    _conn: DuckDBDatabase | None = None,
) -> str:
    with _open_db(db_path, _conn) as conn:
        page_size = 50
        total = int(conn.execute("SELECT COUNT(*) FROM draws").fetchone()[0])
        total_pages = max(1, (total + page_size - 1) // page_size)
        safe_page = min(max(page, 1), total_pages)
        offset = (safe_page - 1) * page_size
        rows = conn.execute(
            """
            SELECT issue_no, draw_date, numbers_json, special_number
            FROM draws
            ORDER BY draw_date DESC, issue_no DESC
            LIMIT ? OFFSET ?
            """,
            (page_size, offset),
        ).fetchall()
        oldest = conn.execute(
            "SELECT issue_no, draw_date FROM draws ORDER BY draw_date ASC, issue_no ASC LIMIT 1"
        ).fetchone()
        newest = conn.execute(
            "SELECT issue_no, draw_date FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1"
        ).fetchone()
        count_rows = conn.execute(
            "SELECT special_number, COUNT(*) AS count FROM draws GROUP BY special_number"
        ).fetchall()
        counts = {int(row["special_number"]): int(row["count"]) for row in count_rows}
        stats = [
            (number, counts.get(number, 0), (counts.get(number, 0) / total * 100.0) if total else 0.0)
            for number in range(1, 50)
        ]
        if sort_mode == "number":
            stats.sort(key=lambda item: item[0])
        else:
            stats.sort(key=lambda item: (-item[2], -item[1], item[0]))

        stat_rows = "".join(
            "<tr>"
            f"<td><span class='badge'>{_fmt_num(number)}</span></td>"
            f"<td>{count}</td>"
            f"<td><div class='rate-bar' style='min-width:80px;margin-top:0'><div class='rate-bar-fill' style='width:{min(100.0, percentage * 4):.1f}%'></div></div> {percentage:.2f}%</td>"
            "</tr>"
            for number, count, percentage in stats
        )
        draw_rows = []
        for row in rows:
            numbers = [int(n) for n in json.loads(row["numbers_json"])]
            balls = "".join(f"<span class='ball ball-sm'>{_fmt_num(number)}</span>" for number in numbers)
            special = f"<span class='ball ball-sm special'>{_fmt_num(int(row['special_number']))}</span>"
            draw_rows.append(
                f"<tr><td>{html.escape(display_issue(str(row['issue_no'])))}</td>"
                f"<td>{html.escape(str(row['draw_date']))}</td>"
                f"<td>{balls}</td><td>{special}</td></tr>"
            )
        if not draw_rows:
            draw_rows.append("<tr><td colspan='4'>暂无历史数据</td></tr>")

        def history_href(target_page: int, target_sort: str) -> str:
            return f"/history?page={target_page}&sort={target_sort}"

        page_numbers = range(max(1, safe_page - 2), min(total_pages, safe_page + 2) + 1)
        page_links = "".join(
            (f"<a class='page-btn page-current' href='{history_href(number, sort_mode)}'>{number}</a>"
             if number == safe_page
             else f"<a class='page-btn' href='{history_href(number, sort_mode)}'>{number}</a>")
            for number in page_numbers
        )
        previous = (
            f"<a class='page-btn' href='{history_href(safe_page - 1, sort_mode)}'>上一页</a>"
            if safe_page > 1
            else "<span class='page-btn'>上一页</span>"
        )
        next_link = (
            f"<a class='page-btn' href='{history_href(safe_page + 1, sort_mode)}'>下一页</a>"
            if safe_page < total_pages
            else "<span class='page-btn'>下一页</span>"
        )
        start = 0 if total == 0 else offset + 1
        end = min(total, offset + len(rows))
        hottest = max(stats, key=lambda item: item[1]) if stats else (0, 0, 0.0)
        history_kpi = (
            "<div class='kpi-grid'>"
            + _kpi("历史期数", str(total), "已导入开奖记录", tone="teal")
            + _kpi("最早期号", display_issue(str(oldest["issue_no"])) if oldest else "--",
                   str(oldest["draw_date"]) if oldest else "暂无数据")
            + _kpi("最近期号", display_issue(str(newest["issue_no"])) if newest else "--",
                   str(newest["draw_date"]) if newest else "暂无数据", tone="amber")
            + _kpi("最热特别号", _fmt_num(int(hottest[0])), f"出现 {hottest[1]} 次 ({hottest[2]:.2f}%)", tone="red")
            + "</div>"
        )
        body = (
            history_kpi
            + f"<div class='card'><div class='card-title'>历史开奖数据</div>"
            f"<div class='muted'>共 {total} 期｜最早 {html.escape(display_issue(str(oldest['issue_no'])) if oldest else '-')}"
            f"｜最近 {html.escape(display_issue(str(newest['issue_no'])) if newest else '-')}</div></div>"
            "<div class='card'><div class='card-head'><span class='card-title'>特别号码出现统计</span>"
            f"<span class='muted'><a href='{history_href(safe_page, 'rate')}'>按占比排序</a>｜"
            f"<a href='{history_href(safe_page, 'number')}'>按号码排序</a></span></div>"
            "<div class='table-wrap' style='max-height:320px;overflow:auto'><table>"
            "<thead><tr><th>号码</th><th>次数</th><th>占比</th></tr></thead>"
            f"<tbody>{stat_rows}</tbody></table></div></div>"
            "<div class='card'><div class='card-head'><span class='card-title'>历史开奖列表</span>"
            f"<span class='muted'>显示 {start}-{end} / {total}｜50 条 / 页</span></div>"
            "<div class='table-wrap'><table>"
            "<thead><tr><th>期号</th><th>日期</th><th>正码</th><th>特别号</th></tr></thead>"
            f"<tbody>{''.join(draw_rows)}</tbody></table></div>"
            f"<div style='margin-top:12px'>{previous} {page_links} {next_link}</div></div>"
        )
    return _layout("历史开奖", body)


def _compute_review_diagnostics(conn: DuckDBDatabase) -> dict[str, object]:
    """Compute every deterministic diagnostic shown on the review page."""
    return {
        "mc_null": mc_null_diagnostics(conn, runs=PAGE_MC_RUNS, seed=MC_DEFAULT_SEED),
        "mc_pools": mc_pool_diagnostics(conn, runs=PAGE_MC_RUNS, seed=MC_DEFAULT_SEED),
        "mc_bankroll": mc_bankroll_diagnostics(conn, runs=PAGE_MC_RUNS, seed=MC_DEFAULT_SEED),
        "bayes_uniformity": bayes_uniformity_diagnostics(conn, alpha=BAYES_DEFAULT_PRIOR_ALPHA),
        "bayes_shrinkage": bayes_strategy_shrinkage(conn, prior_sd=BAYES_DEFAULT_PRIOR_SD),
        "bayes_decision": bayes_decision_diagnostics(
            conn,
            jackpot=DEFAULT_JACKPOT_HKD,
            stake=DEFAULT_TICKET_STAKE_HKD,
            risk_aversion=BAYES_DEFAULT_RISK_AVERSION,
        ),
        "significance": strategy_significance(conn),
        "mining": mining_diagnostics(conn),
        "ensemble": ensemble_integration_diagnostics(conn),
        "meta": meta_ensemble_diagnostics(conn),
        "coherence": coherence_structure_diagnostics(conn),
        "cold": cold_rebound_diagnostics(conn),
        "momentum": momentum_diagnostics(conn),
        "hot": hot_diagnostics(conn),
        "vote": vote_aggregation_diagnostics(conn),
    }


def _review_data_signature(conn: DuckDBDatabase) -> tuple:
    """Cheap fingerprint of the data that the review diagnostics actually read.

    Any committed write bumps ``db_revision`` (including ``model_state``
    bookkeeping such as sync timestamps/freshness), but the heavy diagnostics
    only depend on draws, prediction runs and the mined-strategy config. Keying
    the cache by this signature avoids recomputing everything on unrelated
    writes while still invalidating immediately when inputs change.
    """
    draws_row = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), '') AS updated, "
        "COALESCE(MAX(draw_date), '') AS last_date, "
        "COALESCE(SUM(special_number), 0) AS special_sum, "
        "COALESCE(SUM(LENGTH(numbers_json)), 0) AS numbers_len "
        "FROM draws"
    ).fetchone()
    runs_row = conn.execute(
        "SELECT COUNT(*) AS n, "
        "COALESCE(SUM(CASE WHEN status='REVIEWED' THEN 1 ELSE 0 END), 0) AS reviewed, "
        "COALESCE(SUM(hit_count), 0) AS hit_sum, COALESCE(MAX(id), 0) AS max_id, "
        "COALESCE(MAX(reviewed_at), '') AS last_review "
        "FROM prediction_runs"
    ).fetchone()
    mined = get_model_state(conn, MINED_CONFIG_KEY) or ""

    def _val(row, key: str) -> str:
        if row is None:
            return ""
        try:
            return str(row[key])
        except (KeyError, IndexError, TypeError):
            return ""

    return (
        _val(draws_row, "n"),
        _val(draws_row, "updated"),
        _val(draws_row, "last_date"),
        _val(draws_row, "special_sum"),
        _val(draws_row, "numbers_len"),
        _val(runs_row, "n"),
        _val(runs_row, "reviewed"),
        _val(runs_row, "hit_sum"),
        _val(runs_row, "max_id"),
        _val(runs_row, "last_review"),
        mined,
    )


def _review_diagnostics(conn: DuckDBDatabase, db_path: str) -> dict[str, object]:
    """Cached review diagnostics keyed by the reviewed data signature.

    ``db_revision`` still guards against caching a payload computed from a
    concurrently changed database, but unchanged inputs (draws, reviewed runs,
    mined config) reuse the previous payload even if unrelated model_state
    bookkeeping bumped the revision. Computation runs outside the lock
    (double-checked) so a cold render cannot block concurrent readers.
    """
    payload: dict[str, object] = {}
    for _ in range(3):
        key = conn.db_revision
        signature = _review_data_signature(conn)
        with _PAGE_DIAGNOSTICS_LOCK:
            cached = PAGE_DIAGNOSTICS_CACHE.get(db_path)
            if cached is not None and len(cached) >= 3 and cached[2] == signature:
                return cached[1]
        payload = _compute_review_diagnostics(conn)
        with _PAGE_DIAGNOSTICS_LOCK:
            if conn.db_revision == key:
                if len(PAGE_DIAGNOSTICS_CACHE) > 8:
                    PAGE_DIAGNOSTICS_CACHE.clear()
                PAGE_DIAGNOSTICS_CACHE[db_path] = (key, payload, signature)
                return payload
    return payload


def _mc_bayes_cards(diag: dict[str, object]) -> str:
    """Render exact-null MC, Bayesian shrinkage and pool/bankroll risk cards."""
    mc_null = diag["mc_null"]
    mc_pools = diag["mc_pools"]
    mc_bank = diag["mc_bankroll"]
    bayes_u = diag["bayes_uniformity"]
    bayes_s = diag["bayes_shrinkage"]
    bayes_d = diag["bayes_decision"]

    def _bf_odds(log_bf: float) -> str:
        if log_bf < 0:
            return f"均匀优势 {math.exp(min(-log_bf, 700)):.3g}:1"
        return f"有偏优势 {math.exp(min(log_bf, 700)):.3g}:1"

    # 1) Exact hypergeometric null + MC multiplicity correction
    null_rows = "".join(
        (
            "<tr>"
            f"<td>{html.escape(str(i['label']))}</td>"
            f"<td>{int(i['count'])}</td>"
            f"<td>{float(i['z_exact']):+.2f}</td>"
            f"<td>{float(i['z_legacy']):+.2f}</td>"
            f"<td>{float(i['p_one_sided']):.4f}</td>"
            f"<td>{float(i['p_fwer']):.4f}</td>"
            f"<td>{float(i['p_holm']):.4f}</td>"
            f"<td>{html.escape(str(i['verdict']))}</td>"
            "</tr>"
        )
        for i in (mc_null.get("strategies") or [])
    ) or "<tr><td colspan='8'>暂无复盘数据</td></tr>"
    null_card = (
        "<div class='card'><div class='card-head'>"
        "<span class='card-title'>精确零假设与多重比较 MC 诊断</span>"
        f"<span class='muted'>Hypergeometric(49,6,6) · {int(mc_null.get('runs', PAGE_MC_RUNS))} 次抽样</span></div>"
        f"<div class='muted'>精确方差 {float(mc_null.get('null_variance', NULL_HIT_VARIANCE)):.4f} "
        f"（旧 Bernoulli 近似 {float(mc_null.get('legacy_variance', LEGACY_HIT_VARIANCE)):.4f}，"
        f"z 修正 ×{float(mc_null.get('z_inflation', 1.0)):.4f}）；"
        f"Max-T 经验门槛 |z| ≥ {float(mc_null.get('fwer_z_threshold', SIGNIFICANCE_Z_THRESHOLD)):.2f} "
        f"（Bonferroni {SIGNIFICANCE_Z_THRESHOLD:g}）。</div>"
        "<div class='table-wrap'><table><thead><tr>"
        "<th>策略</th><th>期数</th><th>z 精确</th><th>z 旧</th>"
        "<th>p 单侧</th><th>p FWER</th><th>p Holm</th><th>判定</th>"
        "</tr></thead><tbody>" + null_rows + "</tbody></table></div></div>"
    )

    # 2) Bayesian uniformity + hierarchical shrinkage
    main_u = bayes_u["main"]
    spec_u = bayes_u["special"]
    shrinkage_rows = "".join(
        (
            "<tr>"
            f"<td>{html.escape(str(i['label']))}</td>"
            f"<td>{float(i['excess']):+.4f}</td>"
            f"<td>{float(i['posterior_mean']):+.4f}</td>"
            f"<td>[{float(i['cri_low']):+.4f}, {float(i['cri_high']):+.4f}]</td>"
            f"<td>{float(i['p_positive']):.4f}</td>"
            f"<td>{float(i['bf01']):.2f}</td>"
            f"<td>{html.escape(str(i['verdict']))}</td>"
            "</tr>"
        )
        for i in (bayes_s.get("strategies") or [])
    ) or "<tr><td colspan='7'>暂无复盘数据</td></tr>"
    bayes_card = (
        "<div class='card'><div class='card-head'>"
        "<span class='card-title'>贝叶斯模型比较与策略收缩</span>"
        "<span class='muted'>Dirichlet-Multinomial BF · 怀疑先验 N(0, 0.02²) · Savage-Dickey BF01</span></div>"
        f"<div class='muted'>均匀性（{bayes_u['draws']} 期）：主号 log BF={float(main_u['log_bf']):+.2f}"
        f"（{_bf_odds(float(main_u['log_bf']))}，P(M_biased|D)={float(main_u['posterior_prob_biased']):.2e}）；"
        f"特别号 log BF={float(spec_u['log_bf']):+.2f}（{_bf_odds(float(spec_u['log_bf']))}）。"
        f"后验号码概率 {float(spec_u['bottom_posterior_prob'])*100:.3f}%–"
        f"{float(main_u['top_posterior_prob'])*100:.3f}%（均匀 {100.0/49:.3f}%）。</div>"
        "<div class='table-wrap'><table><thead><tr>"
        "<th>策略</th><th>观测超额</th><th>后验均值</th><th>95% 可信区间</th>"
        "<th>P(超额&gt;0)</th><th>BF01</th><th>判定</th>"
        "</tr></thead><tbody>" + shrinkage_rows + "</tbody></table></div>"
        + (
            f"<div class='muted' style='margin-top:8px'>族层面：最强 P(超额&gt;0)="
            f"{float(bayes_s['max_p_positive']):.4f}，{len(bayes_s['strategies'])} 策略 Bonferroni 上界="
            f"{float(bayes_s['family_p_positive_bound']):.4f}（BF01&gt;1 支持零超额）。</div>"
            if bayes_s.get("strategies")
            else ""
        )
        + "</div>"
    )

    # 3) Candidate pool coverage + bankroll variance / CARA decision
    pool_rows = "".join(
        (
            "<tr>"
            f"<td>{int(p['pool_size'])} 码池</td>"
            f"<td>{float(p['obs_mean']):.4f}</td>"
            f"<td>{float(p['null_mean']):.4f}</td>"
            f"<td>{float(p['z']):+.2f}</td>"
            f"<td>{html.escape(str(p['verdict']))}</td>"
            "</tr>"
        )
        for p in (mc_pools.get("pools") or [])
    )
    sp = mc_pools.get("special") or {}
    if sp:
        pool_rows += (
            "<tr>"
            "<td>特别号</td>"
            f"<td>{float(sp['obs_rate'])*100:.2f}%</td>"
            f"<td>{float(sp['null_rate'])*100:.2f}%</td>"
            f"<td>{float(sp['z']):+.2f}</td>"
            "<td>与随机无异</td>"
            "</tr>"
        )
    if not pool_rows:
        pool_rows = "<tr><td colspan='5'>暂无复盘数据</td></tr>"
    ce_text = " | ".join(
        f"γ={g}: CE={v:+.2f}" for g, v in bayes_d["ce_by_gamma"].items()
    )
    pool_card = (
        "<div class='card'><div class='card-head'>"
        "<span class='card-title'>候选池覆盖、资金方差与决策论</span>"
        "<span class='muted'>精确超几何 · HK$10 单式 · CARA 期望效用</span></div>"
        "<div class='table-wrap'><table><thead><tr>"
        "<th>候选池</th><th>实测覆盖/命中率</th><th>精确期望</th><th>z 值</th><th>判定</th>"
        "</tr></thead><tbody>" + pool_rows + "</tbody></table></div>"
        f"<div class='muted' style='margin-top:8px'>资金：单注精确净期望=HK${float(bayes_d['net_mean']):+.4f}"
        f"｜派彩标准差=HK${float(bayes_d['sd_payout']):,.2f}"
        f"｜头奖占单注方差={float(mc_bank['jackpot_var_share'])*100:.2f}%"
        f"｜常规奖级 ROI={float(mc_bank['reg_roi_mean'])*100:.2f}%"
        f"、亏损概率={float(mc_bank['loss_prob'])*100:.2f}%</div>"
        f"<div class='muted' style='margin-top:4px'>决策：确定性等价（HKD/注）{ce_text}"
        f"｜风险中性盈亏平衡参考头奖≈HK${float(bayes_d['break_even_jackpot']):,.0f}"
        f"｜最优投注数={bayes_d['optimal_tickets']}（{html.escape(str(bayes_d['verdict']))}）。"
        "参考头奖不含多宝累积，仅作分布与方差对比。</div></div>"
    )
    return null_card + bayes_card + pool_card


def render_review(
    db_path: str,
    *,
    _conn: DuckDBDatabase | None = None,
) -> str:
    with _open_db(db_path, _conn) as conn:
        stats = get_review_stats(conn)
        recents = get_recent_reviews(conn, limit=30)
        diag = _review_diagnostics(conn, db_path)
        significance = diag["significance"]
        mc_bayes_cards = _mc_bayes_cards(diag)
        mining_diag = diag["mining"]
        ens_diag = diag["ensemble"]
        meta_diag = diag["meta"]
        coh_diag = diag["coherence"]
        cold_diag = diag["cold"]
        mom_diag = diag["momentum"]
        hot_diag = diag["hot"]
        vote_diag = diag["vote"]
        issues = get_draw_issues_desc(conn, limit=ISSUE_PICKER_LIMIT)
        adaptive_status = adaptive_cold_start_report(conn)
        summary = summary_stats(conn)
        summary_by = {str(item["strategy"]): item for item in summary["strategies"]}

        stat_rows = "".join(
            (
                "<tr>"
                f"<td><b>{html.escape(strategy_display_label(str(s['strategy']), mining_diag, adaptive_status))}</b></td>"
                f"<td>{int(s['c'])}</td>"
                f"<td>{float(s['avg_hit'] or 0):.2f}</td>"
                f"<td>{_rate_bar(float(s['avg_rate'] or 0))} {float(s['avg_rate'] or 0) * 100:.2f}%</td>"
                f"<td>{float(s['avg_rate_10'] or 0) * 100:.2f}%</td>"
                f"<td>{float(s['avg_rate_14'] or 0) * 100:.2f}%</td>"
                f"<td>{float(s['avg_rate_20'] or 0) * 100:.2f}%</td>"
                + (
                    lambda sp: (
                        f"<td>{float(s['special_rate'] or 0) * 100:.2f}% "
                        f"<span class='muted'>(偏差 {sp['deviation'] * 100:+.2f}%, z={sp['z']:+.2f})</span></td>"
                    )
                )(special_rate_diagnostics(int(s["c"]), float(s["special_rate"] or 0)))
                + f"<td>{float(s['hit1_rate'] or 0) * 100:.2f}%</td>"
                f"<td>{float(s['hit2_rate'] or 0) * 100:.2f}%</td>"
                "</tr>"
            )
            for s in stats
        )

        recent_rows = "".join(
            (
                "<tr>"
                f"<td>{html.escape(display_issue(r['issue_no']))}</td>"
                f"<td>{html.escape(strategy_display_label(str(r['strategy']), mining_diag, adaptive_status))}</td>"
                f"<td>{int(r['hit_count'] or 0)}</td>"
                f"<td>{float(r['hit_rate'] or 0) * 100:.2f}%</td>"
                f"<td>{'命中' if int(r['special_hit'] or 0) == 1 else '未中'}</td>"
                "</tr>"
            )
            for r in recents
        )

        sig_rows = "".join(
            (
                "<tr>"
                f"<td>{html.escape(strategy_display_label(str(s['strategy']), mining_diag, adaptive_status))}</td>"
                f"<td>{int(s['count'])}</td>"
                f"<td>{float(s['avg_hit']):.3f} "
                f"<span class='muted'>[{float(summary_by.get(str(s['strategy']), {}).get('ci95_low', 0)):.3f}, "
                f"{float(summary_by.get(str(s['strategy']), {}).get('ci95_high', 0)):.3f}]</span></td>"
                f"<td>{float(s['excess']):+.3f}</td>"
                f"<td>{float(s['z']):+.2f}</td>"
                f"<td>{html.escape(str(s['verdict']))}</td>"
                + "".join(
                    "<td>"
                    + (
                        "n/a"
                        if summary_by.get(str(s["strategy"]), {}).get("period_z", {}).get(label) is None
                        else f"{float(summary_by[str(s['strategy'])]['period_z'][label]):+.2f}"
                    )
                    + "</td>"
                    for _, _, label in PERIOD_STRATA
                )
                + "</tr>"
            )
            for s in significance
        )
        if not sig_rows:
            sig_rows = "<tr><td colspan='9'>暂无复盘数据</td></tr>"

        if not stat_rows:
            stat_rows = "<tr><td colspan='10'>暂无复盘数据</td></tr>"
        if not recent_rows:
            recent_rows = "<tr><td colspan='5'>暂无复盘记录</td></tr>"

    picker_html = _issue_picker(
        issues,
        issues[0] if issues else "",
        target="review",
    )
    total_reviews = sum(int(s["c"]) for s in stats)
    best = max(stats, key=lambda s: float(s["avg_rate"] or 0)) if stats else None
    review_kpi = (
        "<div class='kpi-grid'>"
        + _kpi("策略数量", str(len(stats)), "参与复盘的策略", tone="teal")
        + _kpi("复盘总次数", str(total_reviews), "累计复盘记录", tone="")
        + _kpi("最优策略", strategy_display_label(str(best["strategy"]), mining_diag, adaptive_status) if best else "--",
               f"命中率 {float(best['avg_rate'] or 0) * 100:.2f}%" if best else "暂无数据", tone="amber")
        + _kpi("可复盘期数", str(len(issues)), "已开奖期号", tone="")
        + "</div>"
    )
    if mining_diag:
        diag_row = (
            "<tr>"
            f"<td>{int(mining_diag.get('folds', 0) or 0)}</td>"
            f"<td>{int(mining_diag.get('candidates', 0) or 0)}</td>"
            f"<td>{html.escape(str(mining_diag.get('eval_issues', '--')))}</td>"
            f"<td>{float(mining_diag.get('final_rate', 0) or 0) * 100:.2f}%</td>"
            f"<td>{float(mining_diag.get('baseline_rate', 0) or 0) * 100:.2f}%</td>"
            f"<td>{float(mining_diag.get('mean_oos_gain', 0) or 0):+.4f}</td>"
            f"<td>{float(mining_diag.get('z', 0) or 0):+.2f}</td>"
            f"<td>{html.escape(str(mining_diag.get('verdict', '--')))}</td>"
            "</tr>"
        )
    else:
        diag_row = "<tr><td colspan='8'>暂无挖掘记录</td></tr>"
    diag_card = (
        "<div class='card'><div class='card-head'><span class='card-title'>规律挖掘诊断</span>"
        f"<span class='muted'>walk-forward 选参验证 · 需 z ≥ {MINED_SELECTION_Z:g}</span></div>"
        "<div class='muted'>每次选参先在多折样本外区间验证；无显著增益时自动回退默认配置，避免采用噪声冠军。</div>"
        "<div class='table-wrap'><table><thead><tr>"
        "<th>折数</th><th>候选数</th><th>评估期数</th><th>选中命中率</th><th>默认命中率</th>"
        "<th>样本外增益</th><th>z 值</th><th>判定</th>"
        "</tr></thead><tbody>" + diag_row + "</tbody></table></div></div>"
    )
    if ens_diag:
        ens_rows = "".join(
            (
                "<tr>"
                f"<td>{html.escape(str(d['label']))}</td>"
                f"<td>{int(d['count'])}</td>"
                f"<td>{float(d['gain']):+.4f}</td>"
                f"<td>{float(d['z']):+.2f}</td>"
                f"<td>{html.escape(str(d['verdict']))}</td>"
                "</tr>"
            )
            for d in ens_diag
        )
    else:
        ens_rows = "<tr><td colspan='5'>暂无组合策略复盘数据</td></tr>"
    ens_card = (
        "<div class='card'><div class='card-head'><span class='card-title'>组合策略集成增益诊断</span>"
        f"<span class='muted'>配对检验 · 需 |z| ≥ {SIGNIFICANCE_Z_THRESHOLD:g}</span></div>"
        "<div class='muted'>逐期比较集成策略与成员专家均值的命中数；配对消除每期难度差异。"
        "成员高度相关会稀释多样性，当前采用等权重投票——去相关加权在样本外未见显著增益，故不落地。</div>"
        "<div class='table-wrap'><table><thead><tr>"
        "<th>组合策略</th><th>期数</th><th>相对成员均值</th><th>z 值</th><th>判定</th>"
        "</tr></thead><tbody>" + ens_rows + "</tbody></table></div></div>"
    )
    if meta_diag:
        v3s = meta_diag["v3_vs_v2"]
        ads = meta_diag["adaptive_vs_base"]
        meta_rows = (
            "<tr>"
            f"<td>v3 vs v2（第 6 专家增益）</td><td>{int(v3s['n'])}</td>"
            f"<td>{float(v3s['gain']):+.4f}</td><td>{float(v3s['z']):+.2f}</td>"
            f"<td>{html.escape(str(meta_diag['v3_verdict']))}</td>"
            "</tr>"
            "<tr>"
            f"<td>自适应专家 vs 基础 4 专家均值</td><td>{int(ads['n'])}</td>"
            f"<td>{float(ads['gain']):+.4f}</td><td>{float(ads['z']):+.2f}</td>"
            f"<td>{html.escape(str(meta_diag['adaptive_verdict']))}</td>"
            "</tr>"
        )
    else:
        meta_rows = "<tr><td colspan='5'>暂无元集成复盘数据</td></tr>"
    meta_card = (
        "<div class='card'><div class='card-head'><span class='card-title'>自适应元集成诊断</span>"
        f"<span class='muted'>配对检验 · 需 |z| ≥ {SIGNIFICANCE_Z_THRESHOLD:g}</span></div>"
        "<div class='muted'>ensemble_v3 在 5 专家集成之上加入 coherence_adaptive_v3 作为第 6 个投票者。"
        "逐期配对比较 v3 与 v2 的命中数，并检验自适应专家相对其 4 个基础专家均值的增益。"
        "完整 TRAIN/OOS 检验见 analyze_meta.py：第 6 专家增益 z=+0.15（OOS），未见显著增益，故维持当前结构。</div>"
        "<div class='table-wrap'><table><thead><tr>"
        "<th>比较</th><th>期数</th><th>增益</th><th>z 值</th><th>判定</th>"
        "</tr></thead><tbody>" + meta_rows + "</tbody></table></div></div>"
    )
    if coh_diag:
        coh_weights = coh_diag["weights"]
        coh_rows = "".join(
            "<tr>"
            f"<td>{html.escape(STRATEGY_LABELS.get(s, s))}</td>"
            f"<td>{float(coh_weights[s]) * 100:.1f}%</td>"
            "</tr>"
            for s in (
                "balanced_v1", "hot_v1", "momentum_v1", "cold_rebound_v1"
            )
            if s in coh_weights
        )
        coh_detail = (
            f"<div class='muted'>当期 {coh_diag['issues']} 期 · 方向 {html.escape(str(coh_diag['direction']))}（奖励从众专家）。"
            f"结构检验（analyze_coherence.py）：{html.escape(str(coh_diag['verdict']))}</div>"
        )
    else:
        coh_rows = "<tr><td colspan='2'>暂无一致性自适应复盘数据</td></tr>"
        coh_detail = ""
    coh_card = (
        "<div class='card'><div class='card-head'><span class='card-title'>一致性自适应结构诊断</span>"
        "<span class='muted'>当期 picks 重建 · 无前视</span></div>"
        "<div class='muted'>展示当前从众 coherence 规则实际奖励哪些专家；权重方向与融合系数的样本外检验见 analyze_coherence.py，均未见显著增益，故维持当前结构。</div>"
        + coh_detail
        + "<div class='table-wrap'><table><thead><tr>"
        "<th>专家</th><th>平均 coherence 权重</th>"
        "</tr></thead><tbody>" + coh_rows + "</tbody></table></div></div>"
    )
    if cold_diag:
        cold_detail = (
            f"<div class='muted'>统计 {cold_diag['issues']} 期 · 中奖号平均遗漏排名 "
            f"<b>{float(cold_diag['mean_rank']):.2f}</b>（随机期望 {cold_diag['null_rank']:.1f}）· "
            f"z={float(cold_diag['z']):+.2f} · <b>{html.escape(str(cold_diag['verdict']))}</b></div>"
        )
    else:
        cold_detail = "<div class='muted'>暂无足够开奖数据</div>"
    cold_card = (
        "<div class='card'><div class='card-head'><span class='card-title'>冷号回补假设诊断</span>"
        "<span class='muted'>中奖号遗漏排名 · 无前视</span></div>"
        "<div class='muted'>若「遗漏越久越易开出」成立，中奖号应显著偏冷（排名低于随机期望 24）。"
        "完整配置网格样本外检验见 analyze_cold.py，未见回补信号，故维持当前算法。</div>"
        + cold_detail
        + "</div>"
    )
    if mom_diag:
        mom_detail = (
            f"<div class='muted'>统计 {mom_diag['issues']} 期 · 中奖号平均动量排名 "
            f"<b>{float(mom_diag['mean_rank']):.2f}</b>（随机期望 {mom_diag['null_rank']:.1f}）· "
            f"z={float(mom_diag['z']):+.2f} · <b>{html.escape(str(mom_diag['verdict']))}</b></div>"
        )
    else:
        mom_detail = "<div class='muted'>暂无足够开奖数据</div>"
    mom_card = (
        "<div class='card'><div class='card-head'><span class='card-title'>近期动量假设诊断</span>"
        "<span class='muted'>中奖号动量排名 · 无前视</span></div>"
        "<div class='muted'>若「近期开出的号码更可能再开出」成立，中奖号应显著偏热（排名低于随机期望 24，0=最热）。"
        "完整配置网格样本外检验见 analyze_momentum.py；核心假设与所有候选配置均未见显著动量信号，故维持当前算法。</div>"
        + mom_detail
        + "</div>"
    )
    if hot_diag:
        hot_detail = (
            f"<div class='muted'>统计 {hot_diag['issues']} 期 · 中奖号平均频率排名 "
            f"<b>{float(hot_diag['mean_rank']):.2f}</b>（随机期望 {hot_diag['null_rank']:.1f}）· "
            f"z={float(hot_diag['z']):+.2f} · <b>{html.escape(str(hot_diag['verdict']))}</b></div>"
        )
    else:
        hot_detail = "<div class='muted'>暂无足够开奖数据</div>"
    hot_card = (
        "<div class='card'><div class='card-head'><span class='card-title'>热号假设诊断</span>"
        "<span class='muted'>中奖号窗口频率排名 · 无前视</span></div>"
        "<div class='muted'>若「窗口内出现越频繁越易再开出」成立，中奖号应显著偏热（排名低于随机期望 24，0=最热）。"
        "与近期动量（时间衰减加权）不同，热号是窗口内等权计数。完整配置网格样本外检验见 analyze_hot.py；"
        "核心假设与所有候选配置均未见显著热号信号（当前配置已是最优），故维持当前算法。</div>"
        + hot_detail
        + "</div>"
    )
    if vote_diag:
        vote_rows = "".join(
            (
                "<tr>"
                f"<td>{html.escape(str(d['label']))}</td>"
                f"<td>{int(d['n'])}</td>"
                f"<td>{float(d['gain']):+.4f}</td>"
                f"<td>{float(d['z']):+.2f}</td>"
                f"<td>{html.escape(str(d['verdict']))}</td>"
                "</tr>"
            )
            for d in vote_diag
        )
    else:
        vote_rows = "<tr><td colspan='5'>暂无足够开奖数据</td></tr>"
    vote_card = (
        "<div class='card'><div class='card-head'><span class='card-title'>集成投票聚合诊断</span>"
        f"<span class='muted'>配对检验 · 需 |z| ≥ {SIGNIFICANCE_Z_THRESHOLD:g}</span></div>"
        "<div class='muted'>当前采用 Borda 全排名（49-rank，含尾部陪跑票）等权重投票。"
        "逐期配对比较 Top-K 截断、排名倒数、分数均值等聚合规则；成员去相关加权已由 analyze_ensemble.py 验证无增益。"
        "完整 TRAIN/OOS 检验见 analyze_vote.py，TRAIN 选出的替代规则在 OOS 反转，故维持当前 Borda 全排名。</div>"
        "<div class='table-wrap'><table><thead><tr>"
        "<th>聚合规则</th><th>期数</th><th>相对当前</th><th>z 值</th><th>判定</th>"
        "</tr></thead><tbody>" + vote_rows + "</tbody></table></div></div>"
    )
    body = (
        review_kpi
        + picker_html
        + "<div class='card'><div class='card-title'>策略总览</div><div class='table-wrap'><table><thead><tr>"
        "<th>策略</th><th>次数</th><th>平均命中</th><th>主号命中率6</th><th>主号命中率10</th><th>主号命中率14</th><th>主号命中率20</th><th>特别号</th><th>≥1命中</th><th>≥2命中</th>"
        "</tr></thead><tbody>"
        + stat_rows
        + "</tbody></table></div></div>"
        + "<div class='card'><div class='card-head'><span class='card-title'>随机基准与显著性检验</span>"
        f"<span class='muted'>6 号池理论命中率 {RANDOM_MAIN_RATE * 100:.2f}%｜特别号 {RANDOM_SPECIAL_RATE * 100:.2f}%｜N 号池 = N/49</span></div>"
        f"<div class='muted'>精确基线：平均命中 {RANDOM_MAIN_HITS:.4f}（方差 {NULL_HIT_VARIANCE:.4f}）｜"
        f"池 10/14/20 = {POOL_BASELINE_HITS[10]:.3f}/{POOL_BASELINE_HITS[14]:.3f}/{POOL_BASELINE_HITS[20]:.3f}｜"
        f"P(X≥3) = {PRIZE3_BASELINE * 100:.3f}%｜特别号 {RANDOM_SPECIAL_RATE:.4f}｜"
        f"Bonferroni（{len(STRATEGY_IDS)} 策略）门槛 |z| ≥ {SIGNIFICANCE_Z_THRESHOLD:g}。</div>"
        f"<div class='muted'>{html.escape(SPECIAL_REFERENCE_NOTE)}。</div>"
        "<div class='table-wrap'><table><thead><tr>"
        "<th>策略</th><th>期数</th><th>平均命中（95% CI）</th><th>超额</th><th>z 值</th><th>校正后判定</th>"
        "<th>2020-22 z</th><th>2023-24 z</th><th>2025-26 z</th>"
        "</tr></thead><tbody>"
        + sig_rows
        + "</tbody></table></div></div>"
        + mc_bayes_cards
        + diag_card
        + ens_card
        + meta_card
        + coh_card
        + cold_card
        + mom_card
        + hot_card
        + vote_card
        + "<div class='card'><div class='card-title'>最近复盘</div><div class='table-wrap'><table><thead><tr>"
        "<th>期号</th><th>策略</th><th>命中数</th><th>命中率</th><th>特别号</th>"
        "</tr></thead><tbody>"
        + recent_rows
        + "</tbody></table></div></div>"
    )
    return _layout("复盘看板", body)


def render_issue_review(
    db_path: str,
    issue_no: str,
    *,
    _conn: DuckDBDatabase | None = None,
) -> str:
    with _open_db(db_path, _conn) as conn:

        issues = get_draw_issues_desc(conn, limit=ISSUE_PICKER_LIMIT)
        selected_issue = issue_no if issue_no in issues else (issues[0] if issues else "")
        reviewed_runs = get_reviewed_runs_for_issue(conn, selected_issue) if selected_issue else []
        draw = None
        if selected_issue:
            draw = conn.execute(
                "SELECT issue_no, draw_date, numbers_json, special_number FROM draws WHERE issue_no = ?",
                (selected_issue,),
            ).fetchone()

        form_html = _issue_picker(
            issues,
            selected_issue,
            target="review",
        )

        draw_html = "<div class='card'>暂无该期开奖数据</div>"
        if draw:
            nums = [int(n) for n in json.loads(draw["numbers_json"])]
            draw_html = (
                f"<div class='card'><div class='card-head'><span class='card-title'>开奖期号 · "
                f"{html.escape(display_issue(draw['issue_no']))}</span><span class='muted'>{html.escape(draw['draw_date'])}</span></div>"
                + _ball_row(nums, int(draw["special_number"]))
                + "</div>"
            )

        mining_diag = mining_diagnostics(conn)
        adaptive_status = adaptive_cold_start_report(conn)
        issue_picks = get_picks_for_runs(conn, [int(run["id"]) for run in reviewed_runs])
        cards: list[str] = []
        for run in reviewed_runs:
            mains, special = issue_picks.get(int(run["id"]), ([], None))
            strategy_name = strategy_display_label(str(run["strategy"]), mining_diag, adaptive_status)
            hit_rate = float(run["hit_rate"] or 0)
            special_hit = int(run["special_hit"] or 0) == 1
            cards.append(
                "<div class='card'>"
                f"<div class='card-head'><span class='card-title'>{html.escape(strategy_name)}</span>"
                f"<span class='badge badge-teal'>命中 {int(run['hit_count'] or 0)}/6</span></div>"
                + _ball_row([int(n) for n in mains], special)
                + f"<div class='muted' style='margin-top:10px'>主号命中率 {hit_rate * 100:.2f}% ｜ "
                f"特别号 {'命中' if special_hit else '未中'}</div>"
                + _rate_bar(hit_rate)
                + "</div>"
            )

        if not cards:
            cards.append("<div class='card'>该期暂无回测结果，请先执行同步或 backtest。</div>")

    body = (
        form_html
        + draw_html
        + _section("按期复盘", f"共 {len(reviewed_runs)} 个策略")
        + "<div class='grid'>" + "".join(cards) + "</div>"
    )
    return _layout("按期复盘", body)


class Handler(BaseHTTPRequestHandler):
    db_path = DB_PATH_DEFAULT
    auto_sync_enabled = True
    sync_cooldown = DEFAULT_SYNC_COOLDOWN
    freshness_monitor: FreshnessMonitor | None = None
    app_state: AppState | None = None

    def _maybe_auto_sync(self) -> None:
        if not self.auto_sync_enabled or not database_exists(self.db_path):
            return
        state = getattr(self, "app_state", None)
        if state is not None and state.config.background_sync:
            # Non-blocking: the page renders the current snapshot and the
            # worker refreshes in the background.
            state.sync_worker.trigger()
            return
        AUTO_SYNC.maybe_sync(self.db_path, build_sync_args(self.db_path), self.sync_cooldown)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path == "/":
            self._maybe_auto_sync()
            # Always show the newest draw. Any stale ?issue= parameter is
            # ignored so the dashboard never gets pinned to an old issue.
            self._send_html(render_home(self.db_path))
            return
        if parsed.path == "/issue":
            self._maybe_auto_sync()
            issue = (query.get("issue") or [""])[0]
            self._send_html(render_home(self.db_path, issue_no=issue))
            return
        if parsed.path == "/review":
            self._maybe_auto_sync()
            issue = (query.get("issue") or [""])[0]
            if issue:
                self._send_html(render_issue_review(self.db_path, issue))
            else:
                self._send_html(render_review(self.db_path))
            return
        if parsed.path == "/history":
            self._maybe_auto_sync()
            try:
                page = int((query.get("page") or ["1"])[0])
            except ValueError:
                page = 1
            raw_sort = (query.get("sort") or ["rate"])[0]
            sort_mode = "number" if raw_sort == "number" else "rate"
            self._send_html(render_history(self.db_path, page=page, sort_mode=sort_mode))
            return
        if parsed.path == "/assessment":
            self._send_html(render_assessment())
            return
        if parsed.path == "/api/freshness":
            if not database_exists(self.db_path):
                self._send_json(503, {"status": "error"})
                return
            try:
                with closing(connect_db(self.db_path)) as conn:
                    payload = assess_freshness(conn)
            except Exception:
                LOGGER.warning("freshness check failed for %s", self.db_path, exc_info=True)
                self._send_json(503, {"status": "error"})
                return
            monitor = self.freshness_monitor
            if monitor is not None:
                payload["monitor"] = monitor.snapshot()
            state = getattr(self, "app_state", None)
            if state is not None:
                payload["sync_worker"] = state.sync_worker.snapshot()
            self._send_json(200, payload)
            return
        if parsed.path == "/healthz":
            if not database_exists(self.db_path):
                self._send_json(503, {"status": "error"})
                return
            try:
                with closing(connect_db(self.db_path)) as conn:
                    conn.execute("SELECT 1").fetchone()
            except Exception:
                LOGGER.warning("health check failed for %s", self.db_path, exc_info=True)
                self._send_json(503, {"status": "error"})
            else:
                self._send_json(200, {"status": "ok"})
            return
        self.send_response(404)
        self.end_headers()

    def _send_html(self, content: str) -> None:
        encoded = content.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _send_json(self, status: int, payload: dict) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def main() -> None:
    parser = argparse.ArgumentParser(description="Local Mark Six dashboard web server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host")
    parser.add_argument("--port", type=int, default=8081, help="Bind port")
    parser.add_argument("--db", default=DB_PATH_DEFAULT, help="Parquet data directory")
    parser.add_argument(
        "--no-auto-sync",
        action="store_true",
        help="Do not sync latest data when a page is visited",
    )
    parser.add_argument(
        "--sync-cooldown",
        type=float,
        default=DEFAULT_SYNC_COOLDOWN,
        help=f"Minimum seconds between visit-triggered syncs (default: {DEFAULT_SYNC_COOLDOWN:g})",
    )
    parser.add_argument(
        "--freshness-interval",
        type=float,
        default=DEFAULT_FRESHNESS_INTERVAL,
        help=f"Seconds between background freshness checks (default: {DEFAULT_FRESHNESS_INTERVAL:g})",
    )
    parser.add_argument(
        "--no-freshness-monitor",
        action="store_true",
        help="Disable background freshness detection (page status badge still works)",
    )
    parser.add_argument(
        "--sync-inline",
        action="store_true",
        help="Run visit-triggered sync inside the request thread (legacy behaviour)",
    )
    args = parser.parse_args()

    config = AppConfig(
        db_path=args.db,
        host=args.host,
        port=args.port,
        auto_sync_enabled=not args.no_auto_sync,
        sync_cooldown=max(0.0, args.sync_cooldown),
        freshness_monitor_enabled=not args.no_freshness_monitor,
        freshness_interval=args.freshness_interval,
        background_sync=not args.sync_inline,
    )
    server, state = create_app(config)
    state.start()
    sync_note = "off" if not config.auto_sync_enabled else (
        "background" if config.background_sync else "inline"
    )
    freshness_note = "off" if not config.freshness_monitor_enabled else f"{state.monitor.interval:g}s"
    print(
        f"Web running: http://{config.host}:{config.port} "
        f"(auto-sync: {sync_note}, freshness: {freshness_note})"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        state.stop()
        server.server_close()


if __name__ == "__main__":
    main()
