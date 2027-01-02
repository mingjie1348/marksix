#!/usr/bin/env python3
"""Shared statistical helpers for the read-only validation scripts.

This module centralises the validation conventions that the audit found were
duplicated or inconsistent across analyze_*.py:

* one rank-variance constant for 0..48 ranks (49^2 - 1) / 12 = 200;
* one paired-test convention (constant nonzero difference -> exact gain marker);
* one family-wise Bonferroni z threshold;
* safe handling of empty / tiny samples (return ``insufficient`` instead of
  dividing by zero);
* a dependency-free chi-square survival function so the validation scripts do
  not require scipy.
"""
from __future__ import annotations

import math
from statistics import NormalDist
from typing import Dict, List, Optional, Sequence, Tuple

from marksix import analysis as ma

ALPHA = 0.05
RANK_VAR = 200.0
POOL_SIZE = 49
DEFAULT_PICK_SIZE = 6
EXACT_Z = 1e9
# C1: exact variance of Hypergeometric(49, 6, 6) hits per issue, identical to
# analysis/strategies.NULL_HIT_VARIANCE (finite-population correction 43/48).
# The legacy Bernoulli approximation 6*p*(1-p) overstated variance by 11.63%
# and systematically deflated z by 5.65% across validation scripts.
NULL_HIT_VARIANCE = (
    (DEFAULT_PICK_SIZE * DEFAULT_PICK_SIZE / POOL_SIZE)
    * (1.0 - DEFAULT_PICK_SIZE / POOL_SIZE)
    * ((POOL_SIZE - DEFAULT_PICK_SIZE) / (POOL_SIZE - 1))
)
DEFAULT_TRAIN_FRACTION = 0.6


def _finite_values(values: Sequence[object], label: str) -> List[float]:
    out: List[float] = []
    for value in values:
        try:
            number = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label}: non-numeric value {value!r}") from exc
        if not math.isfinite(number):
            raise ValueError(f"{label}: non-finite value {value!r}")
        out.append(number)
    return out


def normal_one_sided_p(z: float) -> float:
    return 0.5 * math.erfc(z / math.sqrt(2.0))


def normal_two_sided_p(z: float) -> float:
    return math.erfc(abs(z) / math.sqrt(2.0))


def family_z(k: int, alpha: float = ALPHA) -> float:
    """Two-sided Bonferroni z threshold for a family of k tests."""
    if k <= 0:
        return 0.0
    return NormalDist().inv_cdf(1.0 - alpha / (2.0 * k))


def holm_adjust(pvalues: Sequence[float]) -> List[float]:
    """Holm-Bonferroni step-down adjusted p-values (same order as input)."""
    n = len(pvalues)
    order = sorted(range(n), key=lambda i: pvalues[i])
    adjusted = [0.0] * n
    running = 0.0
    for rank, idx in enumerate(order):
        running = max(running, min(1.0, (n - rank) * float(pvalues[idx])))
        adjusted[idx] = running
    return adjusted


def resolve_split(
    n: int,
    warmup: int,
    train: int,
    min_issues: int = 30,
    min_segment: int = 2,
) -> Tuple[int, int, bool]:
    """Clamp warmup/train_end to the available sample and validate both segments.

    ``train`` is the exclusive TRAIN end index: TRAIN = [warmup, train) and
    OOS = [train, n). A run is sufficient only when the usable sample is at
    least ``min_issues`` AND both segments contain at least ``min_segment``
    issues, because paired tests are undefined on empty/scalar segments.
    """
    n = max(0, int(n))
    warmup = min(max(0, int(warmup)), n)
    train_end = min(max(int(train), warmup), n)
    sufficient = (
        (n - warmup) >= min_issues
        and (train_end - warmup) >= min_segment
        and (n - train_end) >= min_segment
    )
    return warmup, train_end, sufficient


def split_problem(
    n: int,
    warmup: int,
    train_end: int,
    min_issues: int = 30,
    min_segment: int = 2,
) -> str:
    """Human-readable reason why ``resolve_split`` flagged the sample."""
    reasons: List[str] = []
    usable = n - warmup
    if usable < min_issues:
        reasons.append(f"n - warmup = {usable} < {min_issues}")
    train_size = train_end - warmup
    if train_size < min_segment:
        reasons.append(f"TRAIN size = {train_size} < {min_segment}")
    oos_size = n - train_end
    if oos_size < min_segment:
        hint = f"; suggest --train <= {n - min_segment}" if n > min_segment else ""
        reasons.append(f"OOS size = {oos_size} < {min_segment}{hint}")
    if not reasons:
        return "SUFFICIENT SAMPLE"
    return "INSUFFICIENT SAMPLE (" + "; ".join(reasons) + "); no conclusion"


def default_train_end(
    n: int,
    warmup: int,
    fraction: float = DEFAULT_TRAIN_FRACTION,
) -> int:
    """C4: automatic TRAIN end index when ``--train`` is omitted."""
    n = max(0, int(n))
    warmup = min(max(0, int(warmup)), n)
    return warmup + int(float(fraction) * (n - warmup))


def summarize(values: Sequence[float], expected: float, variance: float) -> Dict[str, object]:
    """Mean and z of per-issue values against a known null mean/variance."""
    try:
        variance_value = float(variance)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"summarize: variance must be numeric, got {variance!r}") from exc
    if variance_value < 0 or not math.isfinite(variance_value):
        raise ValueError(f"summarize: variance must be finite and non-negative, got {variance!r}")
    vals = _finite_values(values, "summarize")
    n = len(vals)
    if n == 0:
        return {"mean": 0.0, "z": 0.0, "issues": 0, "status": "insufficient"}
    mean = sum(vals) / n
    se = math.sqrt(variance_value / n)
    z = (mean - expected) / se if se > 0 else 0.0
    return {"mean": mean, "z": z, "issues": n, "status": "ok"}


def sampled_rank_variance(
    pick_size: int = DEFAULT_PICK_SIZE, pool_size: int = POOL_SIZE
) -> float:
    """Variance of the mean rank of ``pick_size`` distinct winners (0..pool-1).

    Winners form a uniformly random subset without replacement; the mean of k
    draws without replacement from a population with variance
    ``(pool^2 - 1) / 12`` has variance ``sigma^2 * (N - k) / (N - 1) / k``.
    For k=6, N=49 this is 29.8611, not the single-rank variance 200.
    """
    k = int(pick_size)
    pool = int(pool_size)
    if pool < 2 or k < 1 or k > pool:
        raise ValueError(f"sampled_rank_variance: need 1 <= pick_size <= pool_size, got {pick_size}, {pool_size}")
    sigma2 = (pool * pool - 1) / 12.0
    return sigma2 * (pool - k) / (pool - 1) / k


def rank_summary(
    ranks: Sequence[float],
    null_rank: float = 24.0,
    pick_size: int = DEFAULT_PICK_SIZE,
) -> Dict[str, object]:
    """Mean rank and z under the uniform without-replacement rank null."""
    variance = sampled_rank_variance(pick_size)
    info = summarize(ranks, null_rank, variance)
    return {
        "mean_rank": float(info["mean"]),
        "z": float(info["z"]),
        "issues": int(info["issues"]),
        "status": info["status"],
    }


def paired_stats(a: Sequence[float], b: Sequence[float]) -> Dict[str, object]:
    """Paired difference statistics for b - a.

    * unequal lengths -> ValueError (never silently truncate);
    * non-finite values -> ValueError;
    * n < 2 -> status ``insufficient``, z = 0;
    * zero variance with zero mean -> z = 0 (no evidence);
    * zero variance with nonzero mean -> ``exact`` marker and a shared sentinel
      z, never a mix of inf / 0 / 1e9 across scripts.
    """
    if len(a) != len(b):
        raise ValueError(
            f"paired_stats requires equal-length sequences, got {len(a)} and {len(b)}"
        )
    left = _finite_values(a, "paired_stats")
    right = _finite_values(b, "paired_stats")
    diffs = [y - x for x, y in zip(left, right)]
    n = len(diffs)
    if n < 2:
        mean = (sum(diffs) / n) if n == 1 else 0.0
        return {
            "n": n,
            "mean_diff": mean,
            "z": 0.0,
            "exact": False,
            "status": "insufficient",
        }
    mean = sum(diffs) / n
    var = sum((d - mean) ** 2 for d in diffs) / (n - 1)
    se = math.sqrt(var / n)
    if se > 0:
        return {
            "n": n,
            "mean_diff": mean,
            "z": mean / se,
            "exact": False,
            "status": "ok",
        }
    if mean == 0.0:
        return {"n": n, "mean_diff": 0.0, "z": 0.0, "exact": False, "status": "ok"}
    return {
        "n": n,
        "mean_diff": mean,
        "z": math.copysign(EXACT_Z, mean),
        "exact": True,
        "status": "exact",
    }


def _gammaincc(a: float, x: float) -> float:
    """Regularised upper incomplete gamma Q(a, x) via series/continued fraction."""
    if x <= 0.0:
        return 1.0
    if x < a + 1.0:
        # Series representation for P(a, x), then Q = 1 - P.
        ap = a
        term = 1.0 / a
        total = term
        for _ in range(1000):
            ap += 1.0
            term *= x / ap
            total += term
            if abs(term) < abs(total) * 1e-15:
                break
        p = total * math.exp(-x + a * math.log(x) - math.lgamma(a))
        return max(0.0, min(1.0, 1.0 - p))
    # Lentz continued fraction for Q(a, x).
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if b != 0 else 1.0 / tiny
    h = d
    for i in range(1, 1000):
        an = -float(i) * (float(i) - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    q = math.exp(-x + a * math.log(x) - math.lgamma(a)) * h
    return max(0.0, min(1.0, q))


def chi2_sf(x: float, df: int) -> float:
    """Chi-square survival function without scipy."""
    if df <= 0:
        return 1.0
    if x <= 0.0:
        return 1.0
    return _gammaincc(df / 2.0, x / 2.0)


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the incomplete beta function (Lentz method)."""
    tiny = 1e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < tiny:
        d = tiny
    d = 1.0 / d
    h = d
    for m in range(1, 1000):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    return h


def regularized_beta(a: float, b: float, x: float) -> float:
    """Regularised incomplete beta I_x(a, b), dependency-free."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
        + a * math.log(x) + b * math.log1p(-x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return max(0.0, min(1.0, front * _betacf(a, b, x) / a))
    return max(0.0, min(1.0, 1.0 - front * _betacf(b, a, 1.0 - x) / b))


def student_t_cdf(t: float, df: int) -> float:
    """CDF of Student's t distribution without scipy."""
    if df <= 0:
        raise ValueError(f"student_t_cdf requires df >= 1, got {df}")
    if t == 0.0:
        return 0.5
    tail = 0.5 * regularized_beta(df / 2.0, 0.5, df / (df + t * t))
    return 1.0 - tail if t > 0 else tail


def student_t_ppf(p: float, df: int) -> float:
    """Quantile of Student's t distribution via monotone bisection."""
    if not (0.0 < p < 1.0):
        raise ValueError(f"student_t_ppf requires 0 < p < 1, got {p}")
    if df <= 0:
        raise ValueError(f"student_t_ppf requires df >= 1, got {df}")
    if p == 0.5:
        return 0.0
    if p < 0.5:
        return -student_t_ppf(1.0 - p, df)
    high = 10.0
    while student_t_cdf(high, df) < p:
        high *= 2.0
    low = 0.0
    for _ in range(100):
        mid = 0.5 * (low + high)
        if student_t_cdf(mid, df) < p:
            low = mid
        else:
            high = mid
    return 0.5 * (low + high)


def student_t_critical(confidence: float, df: int) -> float:
    """Two-sided critical value for a ``confidence`` central interval."""
    return student_t_ppf(0.5 + confidence / 2.0, df)


def chi2_uniform(counts: Sequence[float]) -> Tuple[float, float, int]:
    vals = _finite_values(counts, "chi2_uniform")
    if any(value < 0 for value in vals):
        raise ValueError("chi2_uniform requires non-negative counts")
    total = sum(vals)
    if not vals or total <= 0:
        return 0.0, 1.0, max(0, len(vals) - 1)
    expected = total / len(vals)
    chi2 = sum((c - expected) ** 2 / expected for c in vals)
    df = len(vals) - 1
    return chi2, chi2_sf(chi2, df), df


def chi2_contingency(
    matrix: Sequence[Sequence[float]],
) -> Tuple[float, float, int, str]:
    """Chi-square test of independence on a contingency table, safe on zeros.

    Rows or columns whose total is zero are dropped. Tables with fewer than two
    remaining rows or columns return ``(0.0, 1.0, 0, "insufficient")``.
    Negative values, ragged rows or non-finite entries raise ValueError.
    """
    raw_rows = [list(row) for row in matrix]
    widths = {len(row) for row in raw_rows}
    if len(widths) > 1:
        raise ValueError("chi2_contingency requires rows of equal length")
    rows: List[List[float]] = []
    for raw in raw_rows:
        vals = _finite_values(raw, "chi2_contingency")
        if any(value < 0 for value in vals):
            raise ValueError("chi2_contingency requires non-negative counts")
        if sum(vals) > 0:
            rows.append(vals)
    if not rows or not rows[0]:
        return 0.0, 1.0, 0, "insufficient"
    keep_cols = [
        j for j in range(len(rows[0])) if sum(row[j] for row in rows) > 0
    ]
    rows = [[row[j] for j in keep_cols] for row in rows]
    if len(rows) < 2 or len(keep_cols) < 2:
        return 0.0, 1.0, 0, "insufficient"
    row_sums = [sum(row) for row in rows]
    col_sums = [sum(row[j] for row in rows) for j in range(len(keep_cols))]
    total = sum(row_sums)
    chi2 = 0.0
    for i, row in enumerate(rows):
        for j, observed in enumerate(row):
            expected = row_sums[i] * col_sums[j] / total
            chi2 += (observed - expected) ** 2 / expected
    df = (len(rows) - 1) * (len(keep_cols) - 1)
    return chi2, chi2_sf(chi2, df), df, "ok"


def hits_of(voted: Dict[int, float], target: set) -> int:
    """Hits of the constrained top-6 picked from a score map."""

    picked = ma.pick_top_six(voted, "verify")
    return len({n for n, _, _, _ in picked} & target)


def collect_variant_pairs(
    main: Sequence[Sequence[int]],
    seg: Tuple[int, int],
    issue_hits,
    keys: Sequence[object],
    baseline: object,
) -> Dict[object, List[Tuple[int, int]]]:
    """Evaluate per-issue variants over ``range(*seg)`` into paired hits.

    ``issue_hits(i)`` returns a ``{key: hits}`` mapping or ``None`` to skip the
    issue. Every variant is paired against ``baseline`` on the same issue; the
    baseline's own pairs are ``(baseline_hit, baseline_hit)``.
    """
    pairs: Dict[object, List[Tuple[int, int]]] = {key: [] for key in keys}
    for i in range(*seg):
        hits = issue_hits(i)
        if hits is None:
            continue
        base = int(hits[baseline])
        for key in keys:
            hit = base if key == baseline else int(hits[key])
            pairs[key].append((base, hit))
    return pairs


def paired_pick_stats(pairs: Sequence[Tuple[int, int]], *, baseline_key: str = "baseline") -> Dict[str, object]:
    """Paired statistics for per-issue hit counts (baseline vs alternative)."""
    base_values = [int(base) for base, _ in pairs]
    alt_values = [int(alt) for _, alt in pairs]
    info = paired_stats(base_values, alt_values)
    n = len(pairs)
    if n == 0:
        return {
            "n": 0,
            baseline_key: 0.0,
            "alt": 0.0,
            "gain": 0.0,
            "z": 0.0,
            "exact": False,
            "status": "insufficient",
        }
    return {
        "n": n,
        baseline_key: sum(base_values) / n / 6.0,
        "alt": sum(alt_values) / n / 6.0,
        "gain": float(info["mean_diff"]) / 6.0,
        "z": float(info["z"]),
        "exact": bool(info["exact"]),
        "status": info["status"],
    }


def parse_span(text: str) -> Tuple[int, int]:
    parts = str(text).split(":")
    if len(parts) != 2:
        raise ValueError(f"invalid span {text!r}; expected 'start:end'")
    try:
        start, end = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise ValueError(f"invalid span {text!r}; start and end must be integers") from exc
    if start < 0 or end < 0:
        raise ValueError(f"invalid span {text!r}; indices must be non-negative")
    if end <= start:
        raise ValueError(f"invalid span {text!r}; end must be greater than start")
    return start, end


def clamp_span(span: Tuple[int, int], n: int, min_start: int = 20) -> Tuple[int, int]:
    """Clamp a span into [min_start, n], never returning out-of-range indices."""
    n = max(0, int(n))
    start = min(max(min_start, int(span[0])), n) if n >= min_start else n
    end = min(max(start, int(span[1])), n)
    return start, end


def evaluate_weight_grid(
    entries: Sequence[Tuple[str, Dict[str, float], str]],
    main: Sequence[Sequence[int]],
    warmup: int,
) -> Dict[str, List[int]]:
    """Evaluate weight configs over ``main[warmup:]`` sharing per-issue maps.

    Every config in ``entries`` is ``(key, config, reason)``. For one target
    issue all configs share the same newest-first history, so feature maps are
    computed once per window size instead of once per config (the original
    per-config loop recomputed them 10x for the hot/cold/momentum grids).
    """
    keys = [key for key, _, _ in entries]
    hits: Dict[str, List[int]] = {key: [] for key in keys}
    if not entries:
        return hits
    windows = [max(20, int(cfg.get("window", 80))) for _, cfg, _ in entries]
    max_window = max(windows)
    for t in range(int(warmup), len(main)):
        history = [main[j] for j in range(t - 1, max(-1, t - 1 - max_window), -1)]
        cache: Dict[int, Dict[str, Dict[int, float]]] = {}
        target = set(main[t])
        for key, config, reason in entries:
            picked, _, _, _ = ma.apply_weight_config(
                history, config, reason, feature_cache=cache
            )
            hits[key].append(len({item[0] for item in picked} & target))
    return hits
