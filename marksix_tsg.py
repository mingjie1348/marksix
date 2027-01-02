#!/usr/bin/env python3
"""TSG (Trend-Shrinkage Gate) - production implementation for Mark Six trend diagnostics.

Implements the algorithm specified in `marksix-analysis-and-trend-algorithm.md`
without changing its parameters, no-lookahead requirement, exact hypergeometric
null, Bonferroni / Max-T gate, or ABSTAIN-by-default constraint.

Guarantee: this is a statistical descriptive / fairness-audit framework. It cannot
and does not predict lottery numbers or increase winning probability.

Usage (WSL project env; deps: numpy, scipy, duckdb, pandas):
    python3 marksix_tsg.py --db /home/mingjie/marksix/marksix/parquet_data
    python3 marksix_tsg.py --duckdb /home/mingjie/marksix/marksix_full.duckdb --json /tmp/tsg_full.json
    python3 marksix_tsg.py --db parquet_data --permutation label --json /tmp/tsg_label.json
    python3 marksix_tsg.py --self-test
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
from scipy import stats

ALGORITHM = "TSG (Trend-Shrinkage Gate) v2"
BALLS = 49
MAIN_COUNT = 6
P0 = MAIN_COUNT / BALLS                     # 6/49 = 0.122449
NULL_MEAN = MAIN_COUNT * P0                 # 36/49 = 0.734694
NULL_VAR = MAIN_COUNT * P0 * (1 - P0) * (BALLS - MAIN_COUNT) / (BALLS - 1)  # 0.577551
MEAN_GAP = BALLS / MAIN_COUNT - 1.0         # 7.166667
STRATEGIES = ("short_freq", "mid_freq", "omission", "momentum", "blended", "uniform")
FEATURE_STRATEGIES = ("short_freq", "mid_freq", "omission", "momentum", "blended")
DEFAULT_49_BALL_DATE = "2002-07-04"         # HKJC expanded the draw to 49 balls
DISCLAIMER = (
    "六合彩为独立随机抽样，任何算法都不能保证中奖或确定性预测号码；"
    "本输出仅作统计趋势描述与公平性审计，不构成投注建议。"
)

# Exact 4th-7th fixed dividends (HKD) and illustrative jackpot, matching the project's diagnostics.py.
STAKE_HKD = 10.0
DEFAULT_JACKPOT_HKD = 8_000_000.0
PRIZE_DIVIDENDS_HKD = {
    (5, 1): 100_000.0, (5, 0): 20_000.0,
    (4, 1): 9_600.0,   (4, 0): 640.0,
    (3, 1): 320.0,     (3, 0): 40.0,
}


# --------------------------------------------------------------------------- #
# Exceptions
# --------------------------------------------------------------------------- #
class TSGError(Exception):
    """Base class for all TSG errors."""


class TSGConfigError(TSGError):
    """Invalid algorithm configuration."""


class TSGInputError(TSGError):
    """Unreadable or malformed input source."""


class TSGDataError(TSGError):
    """Invalid draw records or insufficient history."""


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Config:
    w_short: int = 20
    w_mid: int = 80
    prior_kappa: float = 50.0
    decay: float = 0.98
    weights: Tuple[float, float, float, float] = (0.45, 0.20, 0.15, 0.20)
    tilt_beta: float = 0.25
    tilt_clip: float = 0.8
    min_history: int = 100
    n_folds: int = 3
    n_permutations: int = 400
    permutation: str = "draw_order"  # "draw_order" (specified scheme) or "label" (per-draw label shuffle)
    alpha: float = 0.05
    seed: int = 42
    pool_sizes: Tuple[int, int, int] = (10, 14, 20)
    jackpot_hkd: float = DEFAULT_JACKPOT_HKD
    stake_hkd: float = STAKE_HKD
    require_continuity: bool = False

    def validate(self) -> None:
        errors: List[str] = []
        if not (isinstance(self.w_short, int) and self.w_short > 0):
            errors.append("w_short must be a positive integer")
        if not (isinstance(self.w_mid, int) and self.w_mid >= self.w_short):
            errors.append("w_mid must be an integer >= w_short")
        if not (math.isfinite(self.prior_kappa) and self.prior_kappa > 0):
            errors.append("prior_kappa must be finite and > 0")
        if not (math.isfinite(self.decay) and 0 < self.decay <= 1):
            errors.append("decay must be in (0, 1]")
        if len(self.weights) != 4 or any((not math.isfinite(w)) or w < 0 for w in self.weights):
            errors.append("weights must be 4 finite non-negative numbers")
        elif sum(self.weights) <= 0:
            errors.append("sum(weights) must be > 0")
        if not (math.isfinite(self.tilt_beta) and self.tilt_beta >= 0):
            errors.append("tilt_beta must be finite and >= 0")
        if not (math.isfinite(self.tilt_clip) and self.tilt_clip > 0):
            errors.append("tilt_clip must be finite and > 0")
        if not (isinstance(self.min_history, int) and self.min_history > 0):
            errors.append("min_history must be a positive integer")
        if not (isinstance(self.n_folds, int) and self.n_folds >= 2):
            errors.append("n_folds must be an integer >= 2")
        if not (isinstance(self.n_permutations, int) and self.n_permutations >= 1):
            errors.append("n_permutations must be an integer >= 1")
        if self.permutation not in ("draw_order", "label"):
            errors.append("permutation must be 'draw_order' or 'label'")
        if not (math.isfinite(self.alpha) and 0 < self.alpha < 1):
            errors.append("alpha must be in (0, 1)")
        if not isinstance(self.seed, int):
            errors.append("seed must be an integer")
        if len(self.pool_sizes) != 3 or any(not (isinstance(k, int) and MAIN_COUNT < k <= BALLS) for k in self.pool_sizes):
            errors.append("pool_sizes must be 3 integers in (6, 49]")
        if not (math.isfinite(self.jackpot_hkd) and self.jackpot_hkd >= 0):
            errors.append("jackpot_hkd must be finite and >= 0")
        if not (math.isfinite(self.stake_hkd) and self.stake_hkd > 0):
            errors.append("stake_hkd must be finite and > 0")
        if errors:
            raise TSGConfigError("invalid config: " + "; ".join(errors))

    def to_jsonable(self) -> dict:
        d = asdict(self)
        d["weights"] = list(self.weights)
        d["pool_sizes"] = list(self.pool_sizes)
        return d


# --------------------------------------------------------------------------- #
# Input handling & validation
# --------------------------------------------------------------------------- #
def _parse_main_numbers(obj) -> List[int]:
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except json.JSONDecodeError as exc:
            raise TSGDataError(f"malformed numbers_json: {exc}") from exc
    if isinstance(obj, dict):
        obj = obj.get("main") or obj.get("numbers")
    if not isinstance(obj, (list, tuple, np.ndarray)):
        raise TSGDataError("main numbers must be a list of 6 integers")
    try:
        return [int(x) for x in obj]
    except (TypeError, ValueError) as exc:
        raise TSGDataError(f"non-integer main numbers: {exc}") from exc


def validate_records(records: Sequence[Tuple[str, object, List[int], int]]) -> Tuple[List[Tuple[str, str, List[int], int]], dict]:
    """Validate raw (issue_no, draw_date, main_numbers, special_number) tuples."""
    if not records:
        raise TSGDataError("no draw records loaded")
    seen_issues: set = set()
    seen_dates: Dict[str, str] = {}
    clean: List[Tuple[str, str, List[int], int]] = []
    invalid: List[str] = []
    for idx, rec in enumerate(records):
        if len(rec) != 4:
            raise TSGDataError(f"record #{idx} must have 4 fields")
        issue, draw_date, main_obj, special_obj = rec
        try:
            main = sorted(_parse_main_numbers(main_obj))
            special = int(special_obj)
        except (TSGDataError, TypeError, ValueError) as exc:
            invalid.append(f"row {idx} ({issue}): {exc}")
            continue
        date_str = str(draw_date)[:10]
        ok = (
            len(main) == MAIN_COUNT
            and len(set(main)) == MAIN_COUNT
            and all(1 <= x <= BALLS for x in main)
            and 1 <= special <= BALLS
            and special not in main
            and bool(issue)
        )
        if not ok:
            invalid.append(f"row {idx} ({issue}): illegal numbers {main}+{special}")
            continue
        key = str(issue)
        if key in seen_issues:
            invalid.append(f"row {idx}: duplicate issue_no {key}")
            continue
        seen_issues.add(key)
        # Duplicate draw dates are a known source-data artifact (e.g. 21/050 & 21/051),
        # reported as a quality warning instead of aborting the analysis.
        seen_dates.setdefault(date_str, []).append(key)
        clean.append((key, date_str, main, special))
    if invalid:
        raise TSGDataError("invalid draw data:\n  " + "\n  ".join(invalid[:20]))
    clean.sort(key=lambda r: (r[1], r[0]))
    try:
        dates = [datetime.strptime(r[1], "%Y-%m-%d").date() for r in clean]
    except ValueError as exc:
        raise TSGDataError(f"invalid draw_date format: {exc}") from exc
    gaps = [(dates[i] - dates[i - 1]).days for i in range(1, len(dates))]
    min_gap = min(gaps) if gaps else None
    max_gap = max(gaps) if gaps else None
    dup_dates = {d: issues for d, issues in sorted(seen_dates.items()) if len(issues) > 1}
    warnings: List[str] = []
    if dup_dates:
        warnings.append(f"duplicate draw_date groups: {dup_dates}")
    long_gaps = [g for g in gaps if g > 14]
    if long_gaps:
        warnings.append(f"{len(long_gaps)} draw-date gaps > 14 days (max {max_gap} days)")
    return clean, {
        "draws": len(clean),
        "first_issue": clean[0][0], "last_issue": clean[-1][0],
        "first_date": clean[0][1], "last_date": clean[-1][1],
        "duplicate_issue_no": 0,
        "duplicate_draw_dates": sum(len(v) - 1 for v in dup_dates.values()),
        "duplicate_draw_date_detail": dup_dates,
        "min_gap_days": min_gap, "max_gap_days": max_gap,
        "gaps_gt_14_days": len(long_gaps),
        "warnings": warnings,
    }


def load_draws(
    *,
    db_dir: Optional[str] = None,
    duckdb_path: Optional[str] = None,
    min_date: Optional[str] = None,
) -> Tuple[List[Tuple[str, str, List[int], int]], dict]:
    """Load draws from Parquet directory or full-history DuckDB file."""
    import duckdb

    if bool(db_dir) == bool(duckdb_path):
        raise TSGInputError("specify exactly one of --db or --duckdb")
    src: str
    try:
        if db_dir:
            path = Path(db_dir) / "draws.parquet"
            if not path.is_file():
                raise TSGInputError(f"Parquet file not found: {path}")
            src = str(path).replace("'", "''")
            sql = f"SELECT issue_no, draw_date, numbers_json, special_number FROM read_parquet('{src}')"
            source_type = "parquet_dir"
        else:
            path = Path(duckdb_path)
            if not path.is_file():
                raise TSGInputError(f"DuckDB file not found: {path}")
            src = str(path).replace("'", "''")
            sql = "SELECT issue_no, draw_date, main_numbers, special_number FROM src_draws.draws"
            source_type = "duckdb_file"
        con = duckdb.connect()
        try:
            if duckdb_path:
                con.execute(f"ATTACH '{src}' AS src_draws (READ_ONLY)")
            df = con.execute(sql).fetchdf()
        finally:
            con.close()
    except TSGInputError:
        raise
    except Exception as exc:
        raise TSGInputError(f"failed to read data source: {exc}") from exc

    filter_note = "none"
    if min_date:
        try:
            datetime.strptime(min_date, "%Y-%m-%d")
        except ValueError as exc:
            raise TSGConfigError(f"invalid --min-date {min_date!r}, expected YYYY-MM-DD") from exc
        df = df[df["draw_date"].astype(str).str[:10] >= min_date]
        filter_note = f"draw_date >= {min_date} (49-ball era alignment)"

    records = [
        (r.issue_no, r.draw_date, _parse_main_numbers(r.numbers_json if db_dir else r.main_numbers), r.special_number)
        for r in df.itertuples(index=False)
    ]
    clean, quality = validate_records(records)
    quality.update({"source_type": source_type, "source_path": str(path), "date_filter": filter_note})
    return clean, quality


def encode(records: Sequence[Tuple[str, str, List[int], int]]) -> Tuple[np.ndarray, np.ndarray]:
    n = len(records)
    A = np.zeros((n, BALLS), dtype=np.float64)
    S = np.zeros((n, BALLS), dtype=np.float64)
    for t, (_, _, main, special) in enumerate(records):
        A[t, np.asarray(main) - 1] = 1.0
        S[t, special - 1] = 1.0
    return A, S


# --------------------------------------------------------------------------- #
# Core computation (strictly no lookahead: features at t use only rows [0, t))
# --------------------------------------------------------------------------- #
def zscore_rows(X: np.ndarray) -> np.ndarray:
    """Cross-sectional z-score per row; degenerate constant rows map to zero."""
    mu = X.mean(axis=1, keepdims=True)
    sd = X.std(axis=1, keepdims=True)
    return (X - mu) / np.where(sd > 1e-12, sd, 1.0)


@dataclass
class FeatureMatrices:
    scores: Dict[str, np.ndarray]      # shape (T+1, 49): t-th row is valid for target t
    posterior_q: np.ndarray            # shape (T+1, 49), each row sums to 6
    posterior_sd: np.ndarray           # shape (T+1, 49)


def precompute_features(A: np.ndarray, cfg: Config) -> FeatureMatrices:
    """Vectorized equivalent of the prototype's per-target feature_scores().

    Prefix sums and recurrence give O(T*49) total time while remaining numerically
    identical to summing the trailing w_short / w_mid windows explicitly.
    """
    T = A.shape[0]
    w1, w2, kappa = cfg.w_short, cfg.w_mid, cfg.prior_kappa
    prefix = np.vstack([np.zeros((1, BALLS)), np.cumsum(A, axis=0)])  # (T+1, 49)

    t_arr = np.arange(T + 1)[:, None]
    w1_eff = np.minimum(t_arr, w1).astype(np.float64)
    w2_eff = np.minimum(t_arr, w2).astype(np.float64)
    lag1 = np.maximum(0, np.arange(T + 1) - w1)
    lag2 = np.maximum(0, np.arange(T + 1) - w2)
    c1 = prefix - prefix[lag1]
    c2 = prefix - prefix[lag2]
    p_short = (c1 + kappa * P0) / (w1_eff + kappa)
    p_mid = (c2 + kappa * P0) / (w2_eff + kappa)

    # Last appearance before t, computed incrementally (no dependence on row t).
    last = np.full((T + 1, BALLS), -1, dtype=np.int64)
    cur = np.full(BALLS, -1, dtype=np.int64)
    for t in range(T):
        cur = np.where(A[t] > 0, t, cur)
        last[t + 1] = cur
    omission = (np.arange(T + 1)[:, None] - 1 - last) / MEAN_GAP

    # Exponentially decayed momentum, exactly as specified in the v1 prototype:
    #   decay_w = decay**(k-1) for k=1..w1;  mom = (decay_w @ A[t-w1:t]) / sum(decay_w)
    decay_w_full = cfg.decay ** np.arange(w1, dtype=np.float64)
    mom = np.zeros((T + 1, BALLS), dtype=np.float64)
    for t in range(1, T + 1):
        w = min(t, w1)
        dw = decay_w_full[:w]
        mom[t] = (dw @ A[t - w:t]) / dw.sum()
    p_mom = (mom * w1_eff + kappa * P0) / (w1_eff + kappa)

    z_short, z_mid, z_om, z_mom = (zscore_rows(x) for x in (p_short, p_mid, omission, p_mom))
    w = cfg.weights
    blended = zscore_rows(w[0] * z_short + w[1] * z_mid + w[2] * z_om + w[3] * z_mom)

    tilt = np.clip(cfg.tilt_beta * blended, -cfg.tilt_clip, cfg.tilt_clip)
    q = P0 * np.exp(tilt)
    q *= (BALLS * P0) / np.maximum(q.sum(axis=1, keepdims=True), 1e-12)
    posterior_sd = np.sqrt(np.clip(p_short * (1 - p_short), 0.0, None) / (w1_eff + kappa))

    return FeatureMatrices(
        scores={"short_freq": z_short, "mid_freq": z_mid, "omission": z_om,
                "momentum": z_mom, "blended": blended},
        posterior_q=q, posterior_sd=posterior_sd,
    )


def select_topk(score_row: np.ndarray, k: int) -> np.ndarray:
    """Strategy selection operator matching the v1 prototype (np.argpartition), 1-based labels.

    Using the identical operator is required for exact parity: posterior shrinkage creates
    tied scores, and argpartition vs stable argsort can pick different tied numbers.
    """
    return (np.argpartition(-score_row, k - 1)[:k] + 1).astype(int)


def rank_topk(score_row: np.ndarray, k: int) -> np.ndarray:
    """Deterministic display ranking via stable sort; returns 1-based labels."""
    return (np.argsort(-score_row, kind="stable")[:k] + 1).astype(int)


def exact_z(x: np.ndarray) -> float:
    if len(x) == 0:
        raise TSGDataError("cannot compute z on empty evaluation window")
    return float((x.mean() - NULL_MEAN) / math.sqrt(NULL_VAR / len(x)))


def pool_null_moments(k: int) -> Tuple[float, float]:
    p = k / BALLS
    return MAIN_COUNT * p, MAIN_COUNT * p * (1 - p) * ((BALLS - MAIN_COUNT) / (BALLS - 1))


def evaluate_oos(A: np.ndarray, cfg: Config, fm: FeatureMatrices) -> dict:
    T = A.shape[0]
    t0 = max(cfg.min_history, cfg.w_mid)
    if T <= t0:
        raise TSGDataError(f"insufficient history: need > max(min_history, w_mid)={t0} draws, got {T}")
    idx = np.arange(t0, T)
    m = len(idx)

    hits = {s: np.zeros(m, dtype=np.float64) for s in STRATEGIES}
    pools = {k: np.zeros(m, dtype=np.float64) for k in cfg.pool_sizes}
    brier_model = 0.0
    brier_base = 0.0
    ll_model = 0.0
    ll_base = 0.0
    for j, t in enumerate(idx):
        for s in FEATURE_STRATEGIES:
            hits[s][j] = A[t, select_topk(fm.scores[s][t], MAIN_COUNT) - 1].sum()
        hits["uniform"][j] = A[t, select_topk(np.zeros(BALLS), MAIN_COUNT) - 1].sum()
        blended_order = select_topk(fm.scores["blended"][t], max(cfg.pool_sizes))
        for k in cfg.pool_sizes:
            pools[k][j] = A[t, blended_order[:k] - 1].sum()
        q = np.clip(fm.posterior_q[t], 1e-9, 1 - 1e-9)
        y = A[t]
        brier_model += float(np.sum((q - y) ** 2))
        brier_base += float(np.sum((P0 - y) ** 2))
        ll_model -= float(np.sum(y * np.log(q) + (1 - y) * np.log(1 - q)))
        ll_base -= float(np.sum(y * np.log(P0) + (1 - y) * np.log(1 - P0)))

    z_obs = {s: exact_z(hits[s]) for s in STRATEGIES}
    p_obs = {s: float(2 * stats.norm.sf(abs(z_obs[s]))) for s in STRATEGIES}
    holm = holm_adjust(p_obs)
    z_gate = float(stats.norm.isf(cfg.alpha / (2 * len(STRATEGIES))))

    rng = np.random.default_rng(cfg.seed)
    obs_max_t = max(abs(z) for z in z_obs.values())
    max_t_null = np.empty(cfg.n_permutations, dtype=np.float64)
    if cfg.permutation == "draw_order":
        # Specified scheme: shuffle the evaluation-order of hit vectors. Since exact_z
        # depends only on the sample mean, this null is degenerate (see methodology note).
        for b in range(cfg.n_permutations):
            perm = rng.permutation(m)
            max_t_null[b] = max(abs(exact_z(hits[s][perm])) for s in STRATEGIES)
    else:
        # Per-draw independent label permutation: for every draw t, apply an independent
        # random bijection pi_t to the 49 ball labels, then recompute the whole no-lookahead
        # feature/selection/evaluation pipeline. Per-draw marginals (6 distinct balls from 49)
        # are preserved while any persistent label identity or temporal trend is destroyed.
        # (A single global relabeling would leave our statistics invariant and useless.)
        for b in range(cfg.n_permutations):
            A_perm = np.empty_like(A)
            for t in range(T):
                A_perm[t] = A[t, rng.permutation(BALLS)]
            fm_perm = precompute_features(A_perm, cfg)
            hp = {s: np.zeros(m, dtype=np.float64) for s in STRATEGIES}
            for j, t in enumerate(idx):
                for s in FEATURE_STRATEGIES:
                    hp[s][j] = A_perm[t, select_topk(fm_perm.scores[s][t], MAIN_COUNT) - 1].sum()
                hp["uniform"][j] = A_perm[t, select_topk(np.zeros(BALLS), MAIN_COUNT) - 1].sum()
            max_t_null[b] = max(abs(exact_z(hp[s])) for s in STRATEGIES)
    p_fwer = float((max_t_null >= obs_max_t - 1e-12).mean())
    null_diagnostics = {
        "scheme": cfg.permutation,
        "observed_max_abs_z": round(obs_max_t, 6),
        "null_min": round(float(max_t_null.min()), 6),
        "null_median": round(float(np.median(max_t_null)), 6),
        "null_max": round(float(max_t_null.max()), 6),
        "null_std": round(float(max_t_null.std()), 6),
        "degenerate_null": bool(max_t_null.std() < 1e-9),
        "p_fwer_mc_plus_one": round((1 + int((max_t_null >= obs_max_t - 1e-12).sum())) / (cfg.n_permutations + 1), 6),
        "description": (
            "permutation of hit-vector order; exact_z is mean-only so the null is degenerate"
            if cfg.permutation == "draw_order" else
            "independent random relabeling of the 49 balls in each draw, with full pipeline recomputation"
        ),
    }

    folds = np.array_split(np.arange(m), cfg.n_folds)
    fold_z = {s: [round(exact_z(hits[s][f]), 3) for f in folds] for s in STRATEGIES}
    best = max(STRATEGIES, key=lambda s: z_obs[s])
    conditions = {
        "bonferroni_z": z_obs[best] >= z_gate,
        "max_t_fwer": p_fwer < cfg.alpha,
        "positive_mean": bool(hits[best].mean() > NULL_MEAN),
        "fold_stability": sum(1 for z in fold_z[best] if z > 0) >= 2,
    }
    decision = "ACTIVE" if all(conditions.values()) else "ABSTAIN"

    metrics = {
        s: {
            "mean_hits": round(float(hits[s].mean()), 4),
            "hit_rate_pct": round(float(hits[s].mean() / MAIN_COUNT * 100), 2),
            "z_exact_hypergeom": round(z_obs[s], 3),
            "p_two_sided": round(p_obs[s], 4),
            "p_holm_adjusted": round(holm[s], 4),
            "fold_z": fold_z[s],
        }
        for s in STRATEGIES
    }
    coverage = {}
    for k in cfg.pool_sizes:
        mu, var = pool_null_moments(k)
        cv = pools[k]
        z = float((cv.mean() - mu) / math.sqrt(var / m))
        coverage[f"top{k}"] = {
            "coverage_mean_hits": round(float(cv.mean()), 4),
            "baseline_hits": round(mu, 4),
            "coverage_rate_pct": round(float(cv.mean() / MAIN_COUNT * 100), 2),
            "baseline_rate_pct": round(float(mu / MAIN_COUNT * 100), 2),
            "z_exact_hypergeom": round(z, 3),
        }
    calibration = {
        "brier_model": round(brier_model / (m * BALLS), 6),
        "brier_uniform_baseline": round(brier_base / (m * BALLS), 6),
        "log_loss_model": round(ll_model / (m * BALLS), 6),
        "log_loss_uniform_baseline": round(ll_base / (m * BALLS), 6),
        "not_worse_than_uniform": (brier_model <= brier_base and ll_model <= ll_base),
    }
    return {
        "t0": t0, "oos_draws": m,
        "metrics": metrics, "pool_coverage": coverage, "calibration": calibration,
        "best_strategy": best, "bonferroni_z_threshold": round(z_gate, 3),
        "max_t_fwer_p": round(p_fwer, 4), "max_t_null_diagnostics": null_diagnostics,
        "gate_conditions": conditions, "decision": decision,
    }


def holm_adjust(pvals: Dict[str, float]) -> Dict[str, float]:
    items = sorted(pvals.items(), key=lambda kv: kv[1])
    k = len(items)
    running = 0.0
    out: Dict[str, float] = {}
    for i, (name, p) in enumerate(items):
        running = max(running, min(1.0, (k - i) * p))
        out[name] = running
    return out


def special_diagnostics(S: np.ndarray) -> dict:
    """Frequency-only baseline diagnostic; the special number is never modelled."""
    counts = np.bincount(S.argmax(axis=1), minlength=BALLS)
    n = S.shape[0]
    exp = n / BALLS
    chi2, p = stats.chisquare(counts)
    z = (counts - exp) / math.sqrt(exp * (1 - 1 / BALLS))
    return {
        "model": "uniform_baseline_only",
        "uniform_prob": round(1 / BALLS, 6),
        "expected_hit_rate_pct": round(100 / BALLS, 2),
        "frequency_chi2": round(float(chi2), 3),
        "frequency_df": BALLS - 1,
        "frequency_p": round(float(p), 4),
        "max_abs_z": round(float(np.abs(z).max()), 3),
        "min_count": int(counts.min()), "max_count": int(counts.max()),
    }


def exact_prize_moments(jackpot: float, stake: float) -> dict:
    """Exact EV/variance for one straight HK$10 ticket under the 6/49+1 null."""
    denom = math.comb(BALLS, MAIN_COUNT)
    mean = second = 0.0
    jackpot_prob = 1.0 / denom
    for main_hits in range(MAIN_COUNT + 1):
        for special_in_mains in (0, 1):
            rest = MAIN_COUNT - main_hits - special_in_mains
            if rest < 0 or rest > BALLS - MAIN_COUNT - 1:
                continue
            p_main = (math.comb(MAIN_COUNT, main_hits) * math.comb(1, special_in_mains)
                      * math.comb(BALLS - MAIN_COUNT - 1, rest) / denom)
            for special_hit in (0, 1):
                if special_in_mains:
                    p_special = 1.0 if special_hit == 0 else 0.0
                else:
                    p_special = 1.0 / (BALLS - MAIN_COUNT) if special_hit else (BALLS - MAIN_COUNT - 1) / (BALLS - MAIN_COUNT)
                p = p_main * p_special
                if p <= 0:
                    continue
                payout = jackpot if main_hits >= MAIN_COUNT else PRIZE_DIVIDENDS_HKD.get((main_hits, int(special_hit)), 0.0)
                mean += p * payout
                second += p * payout * payout
    var = max(0.0, second - mean * mean)
    reg_mean = mean - jackpot_prob * jackpot
    reg_second = second - jackpot_prob * jackpot * jackpot
    reg_var = max(0.0, reg_second - reg_mean * reg_mean)
    jackpot_var_share = max(0.0, var - reg_var) / var if var > 0 else 0.0
    breakeven_jackpot = (stake - reg_mean) / jackpot_prob
    return {
        "stake_hkd": stake,
        "illustrative_jackpot_hkd": jackpot,
        "expected_payout_hkd": round(mean, 4),
        "expected_net_hkd": round(mean - stake, 4),
        "payout_sd_hkd": round(math.sqrt(var), 2),
        "jackpot_variance_share_pct": round(jackpot_var_share * 100, 2),
        "risk_neutral_breakeven_jackpot_hkd": round(breakeven_jackpot, 0),
        "optimal_number_of_tickets_for_any_risk_aversion": 0,
    }


def sensitivity_analysis(A: np.ndarray, t0: int) -> dict:
    """Diagnostic only: does the blended signal survive window / prior changes?"""
    grid = [(10, 60, 50), (20, 80, 50), (30, 80, 50), (20, 120, 50), (20, 80, 30), (20, 80, 100)]
    rows = []
    for ws, wm, kappa in grid:
        c = Config(w_short=ws, w_mid=wm, prior_kappa=kappa)
        fm = precompute_features(A, c)
        hits = np.array([
            A[t, select_topk(fm.scores["blended"][t], MAIN_COUNT) - 1].sum()
            for t in range(t0, A.shape[0])
        ])
        z = exact_z(hits)
        rows.append({"w_short": ws, "w_mid": wm, "prior_kappa": kappa, "blended_z": round(z, 3)})
    zs = [r["blended_z"] for r in rows]
    span = max(zs) - min(zs)
    return {
        "grid": rows,
        "z_min": round(min(zs), 3), "z_max": round(max(zs), 3), "z_span": round(span, 3),
        "sign_flip": min(zs) < 0 < max(zs),
        "window_sensitive": span > 1.0 or (min(zs) < 0 < max(zs)),
    }


def build_result(records, quality: dict, cfg: Config) -> dict:
    started = time.perf_counter()
    cfg.validate()
    A, S = encode(records)
    fm = precompute_features(A, cfg)
    oos = evaluate_oos(A, cfg, fm)
    T = A.shape[0]

    # Next draw display: strictly uses rows [0, T); ABSTAIN forces uniform display distribution.
    q = fm.posterior_q[T]
    trend_order = rank_topk(q, 10)  # same ranking basis as the v1 prototype
    display_q = np.full(BALLS, P0) if oos["decision"] == "ABSTAIN" else q
    per_number = [
        {
            "number": i + 1,
            "display_prob": round(float(display_q[i]), 5),
            "trend_posterior_prob": round(float(q[i]), 5),
            "baseline_prob": round(P0, 5),
            "excess_pct": round(float((q[i] / P0 - 1) * 100), 2),
            "score_z": round(float(fm.scores["blended"][T, i]), 3),
            "posterior_sd": round(float(fm.posterior_sd[T, i]), 5),
        }
        for i in range(BALLS)
    ]
    result = {
        "algorithm": ALGORITHM,
        "schema_version": 2,
        "run_metadata": {
            "run_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "seed": cfg.seed,
            "deterministic": True,
        },
        "data": quality,
        "config": cfg.to_jsonable(),
        "null_baseline": {
            "mean_hits": round(NULL_MEAN, 6), "var_hits": round(NULL_VAR, 6),
            "sd_hits": round(math.sqrt(NULL_VAR), 4),
            "hit_rate_6_pct": round(P0 * 100, 2),
            "distribution": "Hypergeometric(N=49, K=6, n=6)",
        },
        "oos": oos,
        "gate": {
            "decision": oos["decision"],
            "best_strategy": oos["best_strategy"],
            "bonferroni_z_threshold": oos["bonferroni_z_threshold"],
            "max_t_fwer_p": oos["max_t_fwer_p"],
            "conditions": oos["gate_conditions"],
            "required": "all four conditions must hold; otherwise ABSTAIN",
        },
        "next_draw_display": {
            "status": (
                "趋势描述（未通过样本外闸门，显示分布为等概率，无证据优于随机；不得用于投注选号）"
                if oos["decision"] == "ABSTAIN"
                else "样本外通过（仅统计相关性，仍需独立时间外复核，不保证中奖）"
            ),
            "display_distribution": "uniform_6_of_49" if oos["decision"] == "ABSTAIN" else "trend_tilted",
            "display_prob_sum": round(float(display_q.sum()), 6),
            "top6_by_trend_description_only": trend_order[:MAIN_COUNT].tolist(),
            "top10_by_trend_description_only": trend_order.tolist(),
            "per_number": per_number,
        },
        "special_number_diagnostics": special_diagnostics(S),
        "decision_theory": exact_prize_moments(cfg.jackpot_hkd, cfg.stake_hkd),
        "sensitivity": sensitivity_analysis(A, oos["t0"]),
        "disclaimer": DISCLAIMER,
    }
    result["run_metadata"]["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return result


# --------------------------------------------------------------------------- #
# Self-test (boundary cases, determinism, parity with the v1 prototype)
# --------------------------------------------------------------------------- #
def self_test(db_dir: Optional[str]) -> dict:
    checks: List[dict] = []

    def check(name: str, fn):
        try:
            detail = fn()
            checks.append({"name": name, "status": "PASS", "detail": detail})
        except Exception as exc:
            checks.append({"name": name, "status": "FAIL", "detail": f"{type(exc).__name__}: {exc}"})

    def t_config():
        bad = [
            replace(Config(), w_short=0), replace(Config(), w_mid=10),
            replace(Config(), prior_kappa=-1), replace(Config(), decay=1.5),
            replace(Config(), weights=(0.1, -0.1, 0.1, 0.1)),
            replace(Config(), alpha=0), replace(Config(), n_permutations=0),
            replace(Config(), n_folds=1), replace(Config(), pool_sizes=(10, 14, 50)),
            replace(Config(), permutation="invalid"),
        ]
        for c in bad:
            try:
                c.validate()
            except TSGConfigError:
                continue
            raise AssertionError(f"invalid config accepted: {c}")
        Config().validate()
        return f"{len(bad)} invalid configs rejected, default config valid"

    def t_data():
        cases = [
            ("empty", []),
            ("bad_range", [("20/001", "2020-01-02", [1, 2, 3, 4, 5, 50], 7)]),
            ("dup_main", [("20/001", "2020-01-02", [1, 1, 3, 4, 5, 6], 7)]),
            ("special_collision", [("20/001", "2020-01-02", [1, 2, 3, 4, 5, 6], 6)]),
            ("dup_issue", [("20/001", "2020-01-02", [1, 2, 3, 4, 5, 6], 7)] * 2),
        ]
        for name, recs in cases:
            try:
                validate_records(recs)
            except TSGDataError:
                continue
            raise AssertionError(f"invalid data accepted: {name}")
        return f"{len(cases)} invalid datasets rejected"

    def t_synthetic():
        rng = np.random.default_rng(7)
        T = 130
        recs = []
        for t in range(T):
            nums = sorted(rng.choice(np.arange(1, BALLS + 1), size=MAIN_COUNT, replace=False).tolist())
            special = int(rng.choice([x for x in range(1, BALLS + 1) if x not in nums]))
            d = datetime(2020, 1, 1).toordinal() + t * 3
            recs.append((f"20/{t+1:03d}", datetime.fromordinal(d).strftime("%Y-%m-%d"), nums, special))
        clean, q = validate_records(recs)
        res = build_result(clean, q, Config(n_permutations=20, min_history=100, w_mid=80))
        assert res["gate"]["decision"] in ("ACTIVE", "ABSTAIN")
        assert abs(res["next_draw_display"]["display_prob_sum"] - 6.0) < 1e-4
        assert res["disclaimer"]
        return f"synthetic T={T}, oos={res['oos']['oos_draws']}, decision={res['gate']['decision']}"

    def t_determinism():
        if not db_dir:
            return "SKIP (no --db provided)"
        recs, q = load_draws(db_dir=db_dir)
        r1 = build_result(recs, q, Config(n_permutations=40))
        r2 = build_result(recs, q, Config(n_permutations=40))
        for r in (r1, r2):
            r.pop("run_metadata")
        assert r1 == r2, "non-deterministic output with same seed"
        return "two identical runs with seed=42 produce identical results"

    def t_parity():
        if not db_dir:
            return "SKIP (no --db provided)"
        recs, q = load_draws(db_dir=db_dir)
        cfg = Config()
        A, _ = encode(recs)
        fm = precompute_features(A, cfg)
        T = len(recs)
        # Compare v2 feature scores and top6 against v1 prototype's per-target computation.
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import marksix_trend_gate as v1
        for t in (T - 1, T - 2, 250):
            f1 = v1.feature_scores(A, t, cfg)
            for s in ("short_freq", "mid_freq", "omission", "momentum", "blended"):
                assert np.allclose(f1[s], fm.scores[s][t], atol=1e-9), f"score mismatch {s} at t={t}"
            assert np.allclose(f1["posterior_prob"], fm.posterior_q[t], atol=1e-9)
            assert np.array_equal(rank_topk(f1["posterior_prob"], 6), rank_topk(fm.posterior_q[t], 6))
            assert np.array_equal(select_topk(f1["blended"], 6), select_topk(fm.scores["blended"][t], 6))
        r1 = v1.run(db_dir, cfg)
        r2 = build_result(recs, q, cfg)
        for s in STRATEGIES:
            assert abs(r1["oos_metrics"][s]["z_exact_hypergeom"] - r2["oos"]["metrics"][s]["z_exact_hypergeom"]) < 0.002, s
            assert r1["oos_metrics"][s]["fold_z"] == r2["oos"]["metrics"][s]["fold_z"], s
        assert r1["gate"]["decision"] == r2["gate"]["decision"]
        return "feature matrices, 6-strategy z / fold_z and gate decision match v1 prototype"

    def t_label_permutation():
        rng = np.random.default_rng(11)
        T = 140
        recs = []
        for t in range(T):
            nums = sorted(rng.choice(np.arange(1, BALLS + 1), size=MAIN_COUNT, replace=False).tolist())
            special = int(rng.choice([x for x in range(1, BALLS + 1) if x not in nums]))
            d = datetime(2020, 1, 1).toordinal() + t * 3
            recs.append((f"20/{t+1:03d}", datetime.fromordinal(d).strftime("%Y-%m-%d"), nums, special))
        clean, q = validate_records(recs)
        r1 = build_result(clean, q, Config(n_permutations=30, permutation="label"))
        r2 = build_result(clean, q, Config(n_permutations=30, permutation="label"))
        assert r1["oos"]["max_t_null_diagnostics"]["null_std"] > 1e-4, "label null unexpectedly degenerate"
        assert r1["gate"]["decision"] == r2["gate"]["decision"]
        assert r1["oos"]["max_t_fwer_p"] == r2["oos"]["max_t_fwer_p"]
        assert r1 == r2 or all(
            r1[k] == r2[k] for k in r1 if k != "run_metadata"
        ), "label permutation is not deterministic"
        return (f"label null std={r1['oos']['max_t_null_diagnostics']['null_std']}, "
                f"p={r1['oos']['max_t_fwer_p']}, deterministic")

    check("config validation", t_config)
    check("data validation", t_data)
    check("synthetic end-to-end", t_synthetic)
    check("determinism", t_determinism)
    check("parity with v1 prototype", t_parity)
    check("label permutation null", t_label_permutation)
    passed = sum(1 for c in checks if c["status"] == "PASS")
    return {"self_test": {"passed": passed, "total": len(checks), "checks": checks}}


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="TSG: Mark Six trend-shrinkage gate (descriptive audit only)")
    ap.add_argument("--db", default=None, help="Parquet directory containing draws.parquet")
    ap.add_argument("--duckdb", default=None, help="Full-history DuckDB file containing a draws table")
    ap.add_argument("--min-date", default=None, help="Filter draw_date >= YYYY-MM-DD (auto 2002-07-04 for --duckdb)")
    ap.add_argument("--json", default=None, help="Write full JSON result to this path")
    ap.add_argument("--print-json", action="store_true", help="Print full JSON to stdout")
    ap.add_argument("--self-test", action="store_true", help="Run boundary / determinism / parity checks")
    ap.add_argument("--alpha", type=float, default=Config.alpha)
    ap.add_argument("--seed", type=int, default=Config.seed)
    ap.add_argument("--n-permutations", type=int, default=Config.n_permutations)
    ap.add_argument("--permutation", choices=("draw_order", "label"), default=Config.permutation,
                    help="Max-T null: 'draw_order' (specified scheme) or 'label' (per-draw label shuffle)")
    ap.add_argument("--jackpot", type=float, default=Config.jackpot_hkd)
    ap.add_argument("--require-continuity", action="store_true", help="Fail on any positive draw-date gap")
    return ap


def summarize(res: dict) -> str:
    d = res["data"]
    g = res["gate"]
    o = res["oos"]
    nd = o["max_t_null_diagnostics"]
    lines = [
        f"TSG {ALGORITHM} | decision = {g['decision']} | permutation = {nd['scheme']}",
        f"data: {d['draws']} draws {d['first_date']}({d['first_issue']}) -> {d['last_date']}({d['last_issue']}), "
        f"filter={d['date_filter']}",
        f"oos: {o['oos_draws']} draws from t0={o['t0']}; Bonferroni |z|>={g['bonferroni_z_threshold']}, "
        f"Max-T FWER p={g['max_t_fwer_p']}, null[max/med/std]="
        f"[{nd['null_max']}/{nd['null_median']}/{nd['null_std']}], best={g['best_strategy']}",
    ]
    for s, m in o["metrics"].items():
        lines.append(f"  {s:<12} mean={m['mean_hits']:.4f} z={m['z_exact_hypergeom']:+.3f} "
                     f"p={m['p_two_sided']:.4f} holm={m['p_holm_adjusted']:.4f} folds={m['fold_z']}")
    lines.append(f"display: {res['next_draw_display']['display_distribution']}; "
                 f"trend top6 (description only) = {res['next_draw_display']['top6_by_trend_description_only']}")
    lines.append(f"calibration: Brier {o['calibration']['brier_model']:.6f} vs baseline "
                 f"{o['calibration']['brier_uniform_baseline']:.6f}; "
                 f"log-loss {o['calibration']['log_loss_model']:.6f} vs "
                 f"{o['calibration']['log_loss_uniform_baseline']:.6f}")
    lines.append(f"sensitivity: blended z range [{res['sensitivity']['z_min']}, {res['sensitivity']['z_max']}] "
                 f"window_sensitive={res['sensitivity']['window_sensitive']}")
    lines.append(f"EV: HK${res['decision_theory']['expected_payout_hkd']:.4f} payout per HK$"
                 f"{res['decision_theory']['stake_hkd']:.0f} ticket; "
                 f"optimal tickets={res['decision_theory']['optimal_number_of_tickets_for_any_risk_aversion']}")
    lines.append("disclaimer: " + res["disclaimer"])
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        cfg = Config(
            alpha=args.alpha, seed=args.seed, n_permutations=args.n_permutations,
            permutation=args.permutation, jackpot_hkd=args.jackpot,
            require_continuity=args.require_continuity,
        )
        cfg.validate()
        if args.self_test:
            out = self_test(args.db)
            text = json.dumps(out, ensure_ascii=False, indent=2)
            print(text)
            return 0 if all(c["status"] != "FAIL" for c in out["self_test"]["checks"]) else 1

        min_date = args.min_date or (DEFAULT_49_BALL_DATE if args.duckdb else None)
        records, quality = load_draws(db_dir=args.db, duckdb_path=args.duckdb, min_date=min_date)
        if cfg.require_continuity and (quality["gaps_gt_14_days"] or 0) > 0:
            raise TSGDataError(f"continuity violation: {quality['gaps_gt_14_days']} gaps > 14 days")
        result = build_result(records, quality, cfg)
        text = json.dumps(result, ensure_ascii=False, indent=2)
        if args.json:
            Path(args.json).write_text(text, encoding="utf-8")
        print(text if args.print_json else summarize(result))
        return 0
    except TSGError as exc:
        print(json.dumps({"error_type": type(exc).__name__, "message": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2
    except Exception as exc:  # pragma: no cover
        print(json.dumps({"error_type": type(exc).__name__, "message": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
