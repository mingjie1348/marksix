"""marksix.constants — generated from the former marksix_local.py monolith."""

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
import sys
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


GITHUB_DATASET_API_DEFAULT = (
    "https://api.github.com/repos/marksixdata/marksix-draws-dataset/contents/data/hkjc.csv"
)


YEAR_END_ROLLOVER_DAY = 27


THIRD_PARTY_MAX_PAGES_DEFAULT = 60


BACKTEST_COMMIT_EVERY = 25


THIRD_PARTY_URLS_DEFAULT: List[str] = [
    "https://lottolyzer.com/history/hong-kong/mark-six/page/1/per-page/50/summary-view",
]


MINED_CONFIG_KEY = "mined_strategy_config_v3"


MINED_CONFIG_REBUILD_INTERVAL = 50


MINED_CANDIDATE_VERSION = 3


LOGGER = logging.getLogger(__name__)


RANK_VAR = 200.0


AVG_PICK_RANK_VAR = RANK_VAR * (49.0 - 6.0) / ((49.0 - 1.0) * 6.0)


PAIRED_EXACT_Z = 1e9


MINED_FOLDS = 3


MINED_SELECTION_Z = 2.73  # same Bonferroni-aligned gate as strategy significance


MINED_MAX_OOS_GAIN_STD = 0.01


PICK_TOP_N_CANDIDATES = 20


ADAPTIVE_PERFORMANCE_MIN_REVIEWED = 30


SPECIAL_REFERENCE_NOTE = (
    "特别号无可用预测信号，理论命中 1/49≈2.04%，所列号码仅为按主号评分顺位的参考号"
)


SPECIAL_PICK_REASON = "特别号参考号（无预测信号，理论命中1/49≈2.04%）"


REFRESH_REQUIRED_KEY = "refresh_required_v1"


SCHEMA_VERSION = 2


FRESHNESS_MAX_DRAW_AGE_DAYS = 4.0


FRESHNESS_MAX_CHECK_AGE_SECONDS = 24 * 3600.0


FRESHNESS_STATE_KEYS = (
    "freshness_status",
    "freshness_checked_at",
    "freshness_reason",
    "freshness_latest_issue",
)


FRESHNESS_MODAL_NEXT_GAP_DAYS = {0: 3, 1: 2, 2: 3, 4: 4, 3: 2, 5: 3, 6: 2}


FRESHNESS_CALENDAR_GRACE_DAYS = 2.0


FRESHNESS_YEAR_END_START = (12, 27)


FRESHNESS_NEW_SEASON_DUE_MONTH = 1


FRESHNESS_NEW_SEASON_DUE_DAY = 2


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
