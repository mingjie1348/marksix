#!/usr/bin/env python3
"""Walk-forward evaluation of the adaptive-ensemble hyperparameters.

Protocol (strictly out-of-sample):
  * Weights for issue t use only REVIEWED results from issues strictly before t.
  * Expert score maps for issue t are recomputed from draws strictly before t
    and converted to the same full 49-number percentile rank maps used by
    generate_adaptive_strategy (not a sparse 6-pick approximation).
  * --warmup is raised to at least MIN_HISTORY (80, the expert window) and
    --train is the exclusive TRAIN end index: TRAIN=[warmup, train),
    OOS=[train, n). Both segments must contain at least 2 issues.
  * The fused scores use the same adaptive_fusion_scores helper as the live
    algorithm (mean - 0.15*variance + 0.05*consensus) and _pick_top_six.
  * Hyperparameters are chosen on a TRAIN segment by paired gain against the
    current parameters and reported unchanged on a disjoint OOS segment; a
    candidate must beat the current parameters with Bonferroni-corrected paired
    z on BOTH segments. Both segments deliberately use the conservative
    TRAIN-family gate (72 combinations -> z >= 3.39), so the OOS confirmation
    is stricter than a single-test 2.73 gate; no candidate is selected on OOS.
    Calibration against stored coherence_adaptive_v3 hits
    uses Student-t paired TOST equivalence (min 30 paired issues, ±0.02 hits
    per issue tolerance, Bonferroni-adjusted 97.5% CI per segment). Experts
    must have >= 30 REVIEWED issues before performance weights are enabled,
    matching the live algorithm's cold-start gate. If either condition fails,
    the grid and ADOPT/KEEP verdict are skipped as unidentifiable.
  * When --train is omitted, TRAIN ends at warmup + 0.6*(n - warmup); explicit
    values keep the historical behaviour.
"""
from __future__ import annotations

import argparse
import itertools
import json
from marksix_db import connect_db
from typing import Dict, List, Optional, Sequence, Tuple

import analyze_common as ac
import marksix.analysis as ma
from marksix import constants as _mc
from marksix import diagnostics as _diagnostics
from marksix import domain as _domain
from marksix import strategies as _strategies

EXPERTS = list(_mc.ADAPTIVE_EXPERT_IDS)
BASELINE = _diagnostics.RANDOM_MAIN_RATE
EXPECTED_HITS = _diagnostics.RANDOM_MAIN_HITS
MIN_HISTORY = 80
# C3: paired calibration requires a meaningful sample and a pre-declared
# equivalence margin (hits per issue); each segment gets a Bonferroni-adjusted
# 97.5% CI so the two segments jointly cover at least 95%.
CALIBRATION_MIN_N = 30
CALIBRATION_TOLERANCE = 0.02
CALIBRATION_CONFIDENCE = 1.0 - ac.ALPHA / 2.0
GRID = {
    "window": (60, 120, 240, 480),
    "decay": (0.95, 0.98, 0.995),
    "prior": (50.0, 200.0, 800.0),
    "beta": (0.0, 0.25),
}


def load(db_path: str):
    """Load draws and REVIEWED hits/rates in the production composite order.

    C6: ``order`` is sorted by ``(draw_date, issue_sort_key, issue_no)`` so it
    matches ``_adaptive_performance_history``'s deterministic order; ``real_rates``
    carries the stored ``hit_rate`` (rounded to 4 decimals in backtest) used by
    production performance weights, while ``real_hits`` keeps integer hit counts
    for calibration and significance reporting.
    """
    conn = connect_db(db_path)
    draws = conn.execute(
        "SELECT issue_no, draw_date, numbers_json FROM draws"
    ).fetchall()
    draw_rows = sorted(
        draws,
        key=lambda d: (
            str(d["draw_date"]),
            _domain.issue_sort_key(str(d["issue_no"])) or -1,
            str(d["issue_no"]),
        ),
    )
    order = [str(d["issue_no"]) for d in draw_rows]
    main = [json.loads(d["numbers_json"]) for d in draw_rows]
    winning = {issue: set(nums) for issue, nums in zip(order, main)}

    real_hits: Dict[str, Dict[str, int]] = {}
    real_rates: Dict[str, Dict[str, float]] = {}
    rows = conn.execute(
        "SELECT issue_no, strategy, hit_count, hit_rate FROM prediction_runs WHERE status='REVIEWED'"
    ).fetchall()
    for row in rows:
        issue = str(row["issue_no"])
        strategy = str(row["strategy"])
        if row["hit_count"] is not None:
            real_hits.setdefault(issue, {})[strategy] = int(row["hit_count"])
        rate = row["hit_rate"]
        if rate is None and row["hit_count"] is not None:
            rate = int(row["hit_count"]) / 6.0
        if rate is not None:
            real_rates.setdefault(issue, {})[strategy] = float(rate)
    conn.close()
    return order, main, winning, real_hits, real_rates


def build_issue_rank_maps(
    order: Sequence[str],
    main: List[List[int]],
) -> Tuple[List[Dict[str, Dict[int, float]]], List[Dict[str, float]]]:
    """Recompute full 49-number expert rank maps and coherence for each issue.

    Uses only draws strictly before the issue (no look-ahead), newest-first.
    """
    position = {issue: idx for idx, issue in enumerate(order)}
    max_history = max(
        20,
        max(
            int((_strategies.get_strategy_spec(strategy).config or {}).get("window", 80))
            for strategy in EXPERTS
        ),
    )
    rank_maps_by_issue: List[Dict[str, Dict[int, float]]] = []
    coherence_by_issue: List[Dict[str, float]] = []
    for issue in order:
        idx = position[issue]
        history_desc = [main[j] for j in range(idx - 1, max(-1, idx - 1 - max_history), -1)]
        feature_cache: Dict[int, Dict[str, Dict[int, float]]] = {}
        rank_maps = {
            strategy: ma.percentile_rank_map(
                _strategies.generate_strategy(history_desc, strategy, feature_cache=feature_cache)[3]
            )
            for strategy in EXPERTS
        }
        rank_maps_by_issue.append(rank_maps)
        coherence_by_issue.append(ma.coherence_weights(rank_maps))
    return rank_maps_by_issue, coherence_by_issue


def performance_weights_from_prior_hits(
    base_hits: Sequence[Dict[str, float]],
    t: int,
    *,
    window: int,
    decay: float,
    prior: float,
) -> Dict[str, float]:
    """Reproduce online performance weights from reviewed ``hit_rate`` strictly before t.

    C6: consumes the same ``hit_rate`` values (0..1) as production
    ``_adaptive_performance_history`` instead of recomputing ``hit_count / 6``.
    """
    logits: Dict[str, float] = {}
    for strategy in EXPERTS:
        values: List[float] = []
        for idx in range(t - 1, -1, -1):
            if strategy not in base_hits[idx]:
                continue
            values.append(float(base_hits[idx][strategy]))
            if len(values) >= window:
                break
        logits[strategy] = ma.performance_logit(
            values, BASELINE, decay=decay, prior=prior
        )
    return ma.softmax_weights(logits)


def performance_status(base_hits: Sequence[Dict[str, float]], t: int) -> Dict[str, object]:
    """C2: cold-start status of performance weights at issue index t.

    Mirrors ``_strategies.adaptive_performance_status``: counts distinct REVIEWED issues
    per expert strictly before t (production SQL filters by composite
    ``(draw_date, issue_no)``, which is exactly ``idx < t`` here because
    ``order`` is sorted by ``(draw_date ASC, issue_no ASC)``).
    """
    counts = {strategy: 0 for strategy in EXPERTS}
    for idx in range(max(0, int(t))):
        for strategy in base_hits[idx]:
            if strategy in counts:
                counts[strategy] += 1
    history = {
        "main": {
            strategy: [1.0] * min(count, int(_mc.ADAPTIVE_PERFORMANCE_WINDOW))
            for strategy, count in counts.items()
        },
        "special": {strategy: [] for strategy in EXPERTS},
    }
    return _strategies.adaptive_performance_status(history)


def performance_enabled_by_issue(base_hits: Sequence[Dict[str, float]]) -> List[bool]:
    """C2: O(n) equivalent of ``performance_status(base_hits, t)['enabled']``."""
    counts = {strategy: 0 for strategy in EXPERTS}
    enabled: List[bool] = []
    for hits in base_hits:
        history = {
            "main": {
                strategy: [1.0] * min(count, int(_mc.ADAPTIVE_PERFORMANCE_WINDOW))
                for strategy, count in counts.items()
            },
            "special": {strategy: [] for strategy in EXPERTS},
        }
        enabled.append(bool(_strategies.adaptive_performance_status(history)["enabled"]))
        for strategy in hits:
            if strategy in counts:
                counts[strategy] += 1
    return enabled


def evaluate(
    params,
    order: Sequence[str],
    winning: Dict[str, set],
    rank_maps_by_issue: Sequence[Dict[str, Dict[int, float]]],
    coherence_by_issue: Sequence[Dict[str, float]],
    base_hits: Sequence[Dict[str, float]],
    warmup: int,
    perf_cache: Optional[Dict[Tuple[int, float, float, int], Dict[str, float]]] = None,
) -> List[int]:
    window, decay, prior, beta = params
    hits: List[int] = []
    uniform = {strategy: 1.0 / len(EXPERTS) for strategy in EXPERTS}
    enabled_by_t = performance_enabled_by_issue(base_hits)
    for t in range(warmup, len(order)):
        # C2: production sets beta=1.0 (coherence only) while REVIEWED < 30.
        if not enabled_by_t[t]:
            weights = ma.combine_adaptive_weights(uniform, coherence_by_issue[t], 1.0)
        else:
            perf_key = (int(window), float(decay), float(prior), t)
            perf = perf_cache.get(perf_key) if perf_cache is not None else None
            if perf is None:
                perf = performance_weights_from_prior_hits(
                    base_hits, t, window=int(window), decay=float(decay), prior=float(prior)
                )
                if perf_cache is not None:
                    perf_cache[perf_key] = perf
            weights = ma.combine_adaptive_weights(perf, coherence_by_issue[t], float(beta))
        scores = _strategies.adaptive_fusion_scores(rank_maps_by_issue[t], weights)
        picked = ma.pick_top_six(scores, "verify")
        top6 = {number for number, _, _, _ in picked}
        hits.append(len(top6 & winning[order[t]]))
    return hits


def stats(values: Sequence[int]) -> Tuple[float, float]:
    info = ac.summarize(values, EXPECTED_HITS, ac.NULL_HIT_VARIANCE)
    return float(info["mean"]), float(info["z"])


def paired(a: Sequence[int], b: Sequence[int]) -> Tuple[float, float]:
    info = ac.paired_stats(a, b)
    return float(info["mean_diff"]), float(info["z"])


def calibration_report(
    real: Sequence[Optional[int]],
    evaluated: Sequence[int],
    *,
    issues: Optional[Sequence[str]] = None,
    min_n: int = CALIBRATION_MIN_N,
    tolerance: float = CALIBRATION_TOLERANCE,
    confidence: float = CALIBRATION_CONFIDENCE,
) -> Dict[str, object]:
    """C3: paired calibration report with Student-t CI and TOST equivalence.

    ``diffs = evaluated - real`` over paired (REVIEWED) issues only. The reported
    95%-joint CI uses a Bonferroni-adjusted ``confidence`` per segment (97.5%
    by default); equivalence requires the 90% TOST interval to lie entirely
    inside ``[-tolerance, +tolerance]`` hits per issue with at least ``min_n``
    paired issues.
    """
    if len(real) != len(evaluated):
        raise ValueError(
            "calibration_report requires equal-length real/evaluated sequences, "
            f"got {len(real)} and {len(evaluated)}"
        )
    if issues is not None and len(issues) != len(real):
        raise ValueError(
            "calibration_report requires issues to match real/evaluated length, "
            f"got {len(issues)}, {len(real)}"
        )
    paired_indices = [i for i, value in enumerate(real) if value is not None]
    diffs = [float(evaluated[i]) - float(real[i]) for i in paired_indices]
    n = len(diffs)
    aligned = [str(issues[i]) for i in paired_indices] if issues is not None else []
    base = {
        "n": n,
        "n_paired": n,
        "n_segment": len(real),
        "aligned_issues": aligned,
        "tolerance": float(tolerance),
        "calibrated": False,
    }
    if n < int(min_n):
        base.update({
            "mean_diff": 0.0,
            "se": 0.0,
            "ci_low": 0.0,
            "ci_high": 0.0,
            "tost_low": 0.0,
            "tost_high": 0.0,
            "status": "insufficient",
        })
        return base
    mean = sum(diffs) / n
    var = sum((d - mean) ** 2 for d in diffs) / (n - 1)
    se = (var / n) ** 0.5
    df = n - 1
    t_ci = ac.student_t_critical(float(confidence), df)
    t_tost = ac.student_t_critical(0.90, df)
    tost_low = mean - t_tost * se
    tost_high = mean + t_tost * se
    equivalent = tost_low >= -float(tolerance) and tost_high <= float(tolerance)
    base.update({
        "mean_diff": mean,
        "se": se,
        "ci_low": mean - t_ci * se,
        "ci_high": mean + t_ci * se,
        "ci_level": float(confidence),
        "tost_low": tost_low,
        "tost_high": tost_high,
        "status": "ok",
        "equivalent": equivalent,
        "calibrated": equivalent,
    })
    return base


def calibration_ok(cal_train: Dict[str, object], cal_oos: Dict[str, object]) -> bool:
    """C3/C2: both segments must pass paired TOST equivalence."""
    return bool(cal_train.get("calibrated") and cal_oos.get("calibrated"))


def sort_results(
    results: List[Dict[str, object]],
    keys: Sequence[str],
) -> List[Dict[str, object]]:
    """C8: deterministic TRAIN-gain ordering with parameter tuple tie-break."""
    return sorted(
        results,
        key=lambda r: (
            -float(r["train_gain"]),
            tuple(r["params"][k] for k in keys),
        ),
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=_mc.DB_PATH_DEFAULT)
    ap.add_argument("--train", type=int, default=None,
                    help="TRAIN end index: TRAIN = [warmup, train); default 60%% of usable issues")
    ap.add_argument("--warmup", type=int, default=200, help="initial issues skipped (min 80)")
    ap.add_argument("--json", default="", help="optional path to write JSON results")
    args = ap.parse_args()

    order, main, winning, real_hits, real_rates = load(args.db)
    n = len(order)
    warmup = max(args.warmup, MIN_HISTORY)
    train_arg = ac.default_train_end(n, warmup) if args.train is None else args.train
    warmup, train_end, sufficient = ac.resolve_split(n, warmup, train_arg)
    oos_start = train_end
    print(f"issues={n} warmup={warmup} train=[{warmup},{train_end}) oos=[{oos_start},{n})")
    print(f"random baseline: avg_hit={EXPECTED_HITS:.4f} rate6={BASELINE:.4f}")
    if not sufficient:
        verdict = ac.split_problem(n, warmup, train_end)
        print(f"\nVERDICT: {verdict}")
        if args.json:
            with open(args.json, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "status": "insufficient",
                        "issues": n,
                        "warmup": warmup,
                        "train_end": train_end,
                        "verdict": verdict,
                    },
                    f,
                    indent=2,
                    ensure_ascii=False,
                )
                print(f"  written: {args.json}")
        return

    rank_maps_by_issue, coherence_by_issue = build_issue_rank_maps(order, main)
    # C6: production performance weights read stored hit_rate (4 decimals),
    # not hit_count / 6.0 recomputed by the evaluator.
    base_hits = [
        {strategy: float(value) for strategy in EXPERTS
         for value in (real_rates.get(issue, {}).get(strategy),)
         if value is not None}
        for issue in order
    ]

    real = [
        real_hits.get(issue, {}).get(_mc.ADAPTIVE_STRATEGY_ID)
        for issue in order
    ]
    train_len = max(0, train_end - warmup)
    real_train_vals = [int(v) for v in real[warmup:train_end] if v is not None]
    real_oos_vals = [int(v) for v in real[oos_start:] if v is not None]
    real_train_info = ac.summarize(real_train_vals, EXPECTED_HITS, ac.NULL_HIT_VARIANCE)
    real_oos_info = ac.summarize(real_oos_vals, EXPECTED_HITS, ac.NULL_HIT_VARIANCE)

    def _segment_line(label: str, values: List[int], info: Dict[str, object]) -> str:
        if not values:
            return f"{label}=n/a (no REVIEWED history)"
        return (
            f"{label}={float(info['mean']):.4f} z={float(info['z']):+.2f} n={len(values)}"
        )

    print("\nCALIBRATION (real coherence_adaptive_v3):")
    if real_train_vals or real_oos_vals:
        print(
            f"  {_segment_line('train', real_train_vals, real_train_info)} | "
            f"{_segment_line('oos', real_oos_vals, real_oos_info)}"
        )
    else:
        print("  no REVIEWED coherence_adaptive_v3 history in this database "
              "(calibration unavailable)")

    current = (
        _mc.ADAPTIVE_PERFORMANCE_WINDOW,
        _mc.ADAPTIVE_PERFORMANCE_DECAY,
        _mc.ADAPTIVE_PRIOR_STRENGTH,
        _mc.ADAPTIVE_COHERENCE_BETA,
    )
    perf_cache: Dict[Tuple[int, float, float, int], Dict[str, float]] = {}
    cur = evaluate(
        current, order, winning, rank_maps_by_issue, coherence_by_issue, base_hits, warmup,
        perf_cache=perf_cache,
    )
    cur_train_info = ac.summarize(cur[:train_len], EXPECTED_HITS, ac.NULL_HIT_VARIANCE)
    cur_oos_info = ac.summarize(cur[train_len:], EXPECTED_HITS, ac.NULL_HIT_VARIANCE)
    cal_train = calibration_report(
        real[warmup:train_end], cur[:train_len], issues=order[warmup:train_end]
    )
    cal_oos = calibration_report(
        real[oos_start:], cur[train_len:], issues=order[oos_start:]
    )
    print(f"  evaluator(current params) train={float(cur_train_info['mean']):.4f} "
          f"z={float(cur_train_info['z']):+.2f} | oos={float(cur_oos_info['mean']):.4f} "
          f"z={float(cur_oos_info['z']):+.2f}")
    # C3: compare like-for-like on the paired subset, never full evaluator mean
    # against REVIEWED-only real mean.
    paired_train_real = [
        float(value)
        for value in real[warmup:train_end]
        if value is not None
    ]
    if paired_train_real:
        paired_train_eval = [
            float(evaluated)
            for observed, evaluated in zip(real[warmup:train_end], cur[:train_len])
            if observed is not None
        ]
        paired_gap = sum(paired_train_eval) / len(paired_train_eval) - sum(paired_train_real) / len(paired_train_real)
        print(f"  train gap vs real (paired n={len(paired_train_real)})={paired_gap:+.4f}")
    print(f"  paired evaluator-real: train diff={float(cal_train['mean_diff']):+.4f} "
          f"97.5%CI=[{float(cal_train['ci_low']):+.4f},{float(cal_train['ci_high']):+.4f}] "
          f"TOST90=[{float(cal_train['tost_low']):+.4f},{float(cal_train['tost_high']):+.4f}] "
          f"tol=±{CALIBRATION_TOLERANCE:.3f} status={cal_train['status']} "
          f"| oos diff={float(cal_oos['mean_diff']):+.4f} "
          f"97.5%CI=[{float(cal_oos['ci_low']):+.4f},{float(cal_oos['ci_high']):+.4f}] "
          f"TOST90=[{float(cal_oos['tost_low']):+.4f},{float(cal_oos['tost_high']):+.4f}] "
          f"tol=±{CALIBRATION_TOLERANCE:.3f} status={cal_oos['status']}")
    calibrated = calibration_ok(cal_train, cal_oos)
    print(f"  calibration_ok={calibrated}")

    cold_status = performance_status(base_hits, warmup)
    if not bool(cold_status["enabled"]) or not calibrated:
        reasons = []
        if not bool(cold_status["enabled"]):
            reasons.append(
                f"cold start: reviewed={cold_status['reviewed_issues']} < "
                f"{cold_status['min_required']} per expert"
            )
        if not calibrated:
            reasons.append(
                "paired TOST calibration failed or paired sample < "
                f"{CALIBRATION_MIN_N} per segment"
            )
        print("\ncalibration unavailable / grid not identifiable: " + "; ".join(reasons))
        print("VERDICT: SKIPPED (no parameter selection or ADOPT/KEEP conclusion)")
        if args.json:
            with open(args.json, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "status": "unavailable",
                        "issues": n,
                        "warmup": warmup,
                        "train_end": train_end,
                        "cold_start": cold_status,
                        "calibration": {
                            "calibrated": calibrated,
                            "paired_train": cal_train,
                            "paired_oos": cal_oos,
                        },
                        "reason": "; ".join(reasons),
                        "verdict": "SKIPPED",
                    },
                    f,
                    indent=2,
                    ensure_ascii=False,
                )
                print(f"  written: {args.json}")
        return

    keys = list(GRID)
    combos = list(itertools.product(*(GRID[k] for k in keys)))
    gate = max(_diagnostics.SIGNIFICANCE_Z_THRESHOLD, ac.family_z(len(combos)))
    results = []
    cur_train_slice = cur[:train_len]
    cur_oos_slice = cur[train_len:]
    for params in combos:
        hits = evaluate(
            params, order, winning, rank_maps_by_issue, coherence_by_issue, base_hits, warmup,
            perf_cache=perf_cache,
        )
        train_slice = hits[:train_len]
        oos_slice = hits[train_len:]
        train_info = ac.summarize(train_slice, EXPECTED_HITS, ac.NULL_HIT_VARIANCE)
        oos_info = ac.summarize(oos_slice, EXPECTED_HITS, ac.NULL_HIT_VARIANCE)
        train_pair = ac.paired_stats(cur_train_slice, train_slice)
        oos_pair = ac.paired_stats(cur_oos_slice, oos_slice)
        results.append(
            {
                "params": dict(zip(keys, params)),
                "train": float(train_info["mean"]),
                "train_z": float(train_info["z"]),
                "oos": float(oos_info["mean"]),
                "oos_z": float(oos_info["z"]),
                "train_gain": float(train_pair["mean_diff"]) / 6.0,
                "train_paired_z": float(train_pair["z"]),
                "oos_gain": float(oos_pair["mean_diff"]) / 6.0,
                "oos_paired_z": float(oos_pair["z"]),
                "train_n": int(train_pair["n"]),
                "oos_n": int(oos_pair["n"]),
                "train_exact": bool(train_pair["exact"]),
                "oos_exact": bool(oos_pair["exact"]),
            }
        )
    results = sort_results(results, keys)
    print(f"\nGRID: {len(combos)} combinations (family gate z >= {gate:.2f} on both TRAIN and OOS)")
    print("Top 10 by TRAIN paired gain vs current (OOS untouched for selection):")
    print("window decay prior beta | train  z     | oos    z     | paired train/oos z")
    for r in results[:10]:
        p = r["params"]
        print(f"{p['window']:>6} {p['decay']:>5.3f} {p['prior']:>5.0f} {p['beta']:>4.2f} | "
              f"{r['train']:.4f} {r['train_z']:+.2f} | {r['oos']:.4f} {r['oos_z']:+.2f} | "
              f"{r['train_paired_z']:+.2f}/{r['oos_paired_z']:+.2f}")

    best = results[0]
    print("\nSELECTED on TRAIN, evaluated on OOS:")
    print(f"  params={best['params']}")
    print(f"  train={best['train']:.4f} (z={best['train_z']:+.2f}) | oos={best['oos']:.4f} (z={best['oos_z']:+.2f})")
    print(f"  paired vs current: train gain={best['train_gain']:+.4f} z={best['train_paired_z']:+.2f} "
          f"| oos gain={best['oos_gain']:+.4f} z={best['oos_paired_z']:+.2f}")
    if real_oos_vals:
        print(f"  real adaptive on oos={float(real_oos_info['mean']):.4f} "
              f"(z={float(real_oos_info['z']):+.2f}, n={len(real_oos_vals)})")
    else:
        print("  real adaptive on oos: n/a (no REVIEWED history)")
    passed = (
        calibrated
        and best["train_n"] >= 2
        and best["oos_n"] >= 2
        and best["train_gain"] > 0
        and best["train_paired_z"] >= gate
        and best["oos_gain"] > 0
        and best["oos_paired_z"] >= gate
        # C8: EXACT_Z=1e9 on a constant OOS difference is a sentinel, not
        # finite-variance evidence; never ADOPT solely on that basis.
        and not bool(best["oos_exact"])
    )
    print(f"  decision threshold: calibrated AND paired train/oos z >= {gate:.2f} "
          f"AND gain > 0 AND OOS not exact sentinel")
    print(f"  VERDICT: {'ADOPT' if passed else 'KEEP CURRENT ALGORITHM (no OOS evidence of improvement)'}")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "status": "ok",
                    "gate": gate,
                    "cold_start": cold_status,
                    "calibration": {
                        "real_train": float(real_train_info["mean"]) if real_train_vals else None,
                        "real_oos": float(real_oos_info["mean"]) if real_oos_vals else None,
                        "real_train_n": len(real_train_vals),
                        "real_oos_n": len(real_oos_vals),
                        "evaluator_train": float(cur_train_info["mean"]),
                        "evaluator_oos": float(cur_oos_info["mean"]),
                        "paired_train": cal_train,
                        "paired_oos": cal_oos,
                        "calibrated": calibrated,
                    },
                    "selected": best,
                    "verdict": "ADOPT" if passed else "KEEP",
                    "results": results,
                },
                f,
                indent=2,
                ensure_ascii=False,
            )
        print(f"  written: {args.json}")


if __name__ == "__main__":
    main()
