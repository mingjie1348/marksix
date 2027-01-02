#!/usr/bin/env python3
"""Walk-forward validation of coherence_adaptive_v3's FUSION STRUCTURE.

The adaptive ensemble fuses 4 experts with weights = performance + coherence:
    score(n) = mean - VARIANCE_COEF * variance + CONSENSUS_COEF * consensus

Two structural hypotheses were never validated:
  1) Coherence direction: current code rewards "conformist" experts (those highly
     correlated with peers) via softmax(4*(coh-0.5)). An alternative rewards
     "diverse" experts (low correlation). This script tests both, plus uniform.
  2) Fusion coefficients: variance penalty and consensus bonus terms.

Protocol (strictly out-of-sample, no look-ahead):
  * Weights for issue t use only REVIEWED results from issues strictly before t.
  * Expert score maps for issue t are recomputed from draws strictly before t
    and converted to the same full 49-number percentile rank maps used by
    generate_adaptive_strategy (no sparse 6-pick approximation).
  * --warmup is raised to at least MIN_HISTORY (80, the expert window) and
    --train is the exclusive TRAIN end index: TRAIN=[warmup, train),
    OOS=[train, n). Both segments must contain at least 2 issues.
  * The fused scores use the same adaptive_fusion_scores / _pick_top_six helpers
    as the live algorithm (mean - 0.15*variance + 0.05*consensus).
  * Coefficients/directions are reported on TRAIN and OOS separately. A variant
    is only adopted when it beats the current structure with a paired per-issue
    test clearing the Bonferroni-corrected gate on BOTH TRAIN and OOS.
  * Calibration against stored coherence_adaptive_v3 hits uses Student-t paired
    TOST equivalence (>= 30 paired issues, ±0.02 hits/issue, Bonferroni-adjusted
    97.5% CI per segment) and the live 30-issue cold-start gate. When either
    fails, structural search is blocked as unidentifiable.
  * When --train is omitted, TRAIN ends at warmup + 0.6*(n - warmup); explicit
    values keep the historical behaviour.

Usage:
  python3 analyze_coherence.py
  python3 analyze_coherence.py --json /tmp/coherence.json
  python3 analyze_coherence.py --train 1800 --warmup 200
"""
from __future__ import annotations

import argparse
import json
from typing import Dict, List, Optional, Sequence, Tuple

import analyze_adaptive as aa
import analyze_common as ac
import marksix.analysis as ma
from marksix import constants as _mc
from marksix import diagnostics as _diagnostics
from marksix import strategies as _strategies

EXPERTS = list(_mc.ADAPTIVE_EXPERT_IDS)
EXPECTED_HITS = _diagnostics.RANDOM_MAIN_HITS
MIN_HISTORY = 80

_CURRENT_VC = float(_strategies.ADAPTIVE_VARIANCE_COEF)
_CURRENT_CC = float(_strategies.ADAPTIVE_CONSENSUS_COEF)


def _fusion_label(prefix: str, var_coef: float, cons_coef: float) -> str:
    return f"{prefix}({var_coef:+.2f}v,{cons_coef:+.2f}c)"


# fusion formula variants: (variance_coef, consensus_coef); values derive from
# the live constants so a code change cannot leave the validation stale.
FUSION_SCHEMES: Dict[str, Tuple[float, float]] = {
    _fusion_label("current", _CURRENT_VC, _CURRENT_CC): (_CURRENT_VC, _CURRENT_CC),
    _fusion_label("mean_only", 0.0, 0.0): (0.0, 0.0),
    _fusion_label("var_only", _CURRENT_VC, 0.0): (_CURRENT_VC, 0.0),
    _fusion_label("cons_only", 0.0, _CURRENT_CC): (0.0, _CURRENT_CC),
    _fusion_label("reversed", -_CURRENT_VC, -_CURRENT_CC): (-_CURRENT_VC, -_CURRENT_CC),
    _fusion_label("strong_cons", _CURRENT_VC, 3.0 * _CURRENT_CC): (_CURRENT_VC, 3.0 * _CURRENT_CC),
    _fusion_label("strong_var", _CURRENT_VC - 0.20, _CURRENT_CC): (_CURRENT_VC - 0.20, _CURRENT_CC),
}

# coherence weight directions
COHERENCE_DIRECTIONS = ("conformist", "diverse", "uniform")
CURRENT_FUSION = _fusion_label("current", _CURRENT_VC, _CURRENT_CC)


def load(db_path: str):
    return aa.load(db_path)


def _conformist_coherence_weights(rank_maps: Dict[str, Dict[int, float]]) -> Dict[str, float]:
    """Delegate to the live rule so validation can never drift from production."""
    return ma.coherence_weights(rank_maps)


def build_coherence(
    rank_maps_by_issue: Sequence[Dict[str, Dict[int, float]]],
    direction: str,
) -> List[Dict[str, float]]:
    """Per-issue coherence weights from full 49-number expert rank maps.

    Current-issue rank maps contain no draw info, so there is no look-ahead.
    """
    if direction not in COHERENCE_DIRECTIONS:
        raise ValueError(
            f"Unknown coherence direction: {direction!r}; expected one of {COHERENCE_DIRECTIONS}"
        )
    result: List[Dict[str, float]] = []
    for rank_maps in rank_maps_by_issue:
        if direction == "uniform":
            result.append({s: 1.0 / len(EXPERTS) for s in EXPERTS})
            continue
        if direction == "conformist":
            result.append(_conformist_coherence_weights(rank_maps))
            continue
        # diverse: reward negative peer correlation (mirror the conformist logit)
        coherence: Dict[str, float] = {}
        for s in EXPERTS:
            corrs = [ma.rank_correlation(rank_maps[s], rank_maps[o]) for o in EXPERTS if o != s]
            coherence[s] = (sum(corrs) / len(corrs) + 1.0) / 2.0
        result.append(ma.softmax_weights({k: 4.0 * (0.5 - v) for k, v in coherence.items()}))
    return result


def evaluate(
    var_coef: float,
    cons_coef: float,
    coherence_by_issue: Sequence[Dict[str, float]],
    order: Sequence[str],
    winning: Dict[str, set],
    rank_maps_by_issue: Sequence[Dict[str, Dict[int, float]]],
    base_hits: Sequence[Dict[str, float]],
    warmup: int,
    perf_cache: Optional[Dict[Tuple[int, float, float, int], Dict[str, float]]] = None,
) -> List[int]:
    """Returns hits for issues in [warmup, len(order)).

    ``perf_cache`` shares performance weights across direction/fusion variants
    with ``analyze_adaptive``'s ``(window, decay, prior, t)`` key (C9).
    """
    window, decay, prior, beta = (
        _mc.ADAPTIVE_PERFORMANCE_WINDOW,
        _mc.ADAPTIVE_PERFORMANCE_DECAY,
        _mc.ADAPTIVE_PRIOR_STRENGTH,
        _mc.ADAPTIVE_COHERENCE_BETA,
    )
    hits: List[int] = []
    uniform = {strategy: 1.0 / len(EXPERTS) for strategy in EXPERTS}
    enabled_by_t = aa.performance_enabled_by_issue(base_hits)
    for t in range(warmup, len(order)):
        # C2: production uses beta=1.0 (coherence only) before 30 REVIEWED issues.
        if not enabled_by_t[t]:
            weights = ma.combine_adaptive_weights(uniform, coherence_by_issue[t], 1.0)
        else:
            perf_key = (int(window), float(decay), float(prior), t)
            perf = perf_cache.get(perf_key) if perf_cache is not None else None
            if perf is None:
                perf = aa.performance_weights_from_prior_hits(
                    base_hits, t, window=int(window), decay=float(decay), prior=float(prior)
                )
                if perf_cache is not None:
                    perf_cache[perf_key] = perf
            weights = ma.combine_adaptive_weights(perf, coherence_by_issue[t], float(beta))
        scores = _strategies.adaptive_fusion_scores(
            rank_maps_by_issue[t], weights, var_coef=var_coef, cons_coef=cons_coef
        )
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


def _slice_pair(a: Sequence[int], b: Sequence[int], train_end: int, warmup: int) -> Dict[str, object]:
    cut = max(0, train_end - warmup)
    train_pair = ac.paired_stats(a[:cut], b[:cut])
    oos_pair = ac.paired_stats(a[cut:], b[cut:])
    return {
        "train_gain": float(train_pair["mean_diff"]),
        "train_paired_z": float(train_pair["z"]),
        "train_n": int(train_pair["n"]),
        "train_exact": bool(train_pair["exact"]),
        "oos_gain": float(oos_pair["mean_diff"]),
        "oos_paired_z": float(oos_pair["z"]),
        "oos_n": int(oos_pair["n"]),
        "oos_exact": bool(oos_pair["exact"]),
    }


def _passes(pair: Dict[str, object], gate: float) -> bool:
    # C8: a zero-variance OOS difference sets EXACT_Z = 1e9, which is a
    # deterministic sentinel rather than finite-variance statistical evidence;
    # never adopt a variant on that sentinel alone.
    return (
        int(pair["train_n"]) >= 2
        and int(pair["oos_n"]) >= 2
        and float(pair["train_gain"]) > 0.0
        and float(pair["train_paired_z"]) >= gate
        and float(pair["oos_gain"]) > 0.0
        and float(pair["oos_paired_z"]) >= gate
        and not bool(pair["oos_exact"])
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=_mc.DB_PATH_DEFAULT)
    ap.add_argument("--train", type=int, default=None,
                    help="TRAIN end index: TRAIN = [warmup, train); default 60%% of usable issues")
    ap.add_argument("--warmup", type=int, default=200, help="initial issues skipped (min 80)")
    ap.add_argument("--json", default="", help="optional path to write JSON results")
    args = ap.parse_args()

    order, main_nums, winning, real_hits, real_rates = load(args.db)
    n = len(order)
    warmup = max(args.warmup, MIN_HISTORY)
    train_arg = ac.default_train_end(n, warmup) if args.train is None else args.train
    warmup, train_end, sufficient = ac.resolve_split(n, warmup, train_arg)
    print(f"issues={n} warmup={warmup} train=[{warmup},{train_end}) oos=[{train_end},{n})")
    print(f"random baseline: avg_hit={EXPECTED_HITS:.4f} (z=0), gate z>={_diagnostics.SIGNIFICANCE_Z_THRESHOLD}")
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

    rank_maps_by_issue, live_coherence = aa.build_issue_rank_maps(order, main_nums)
    # C6: performance weights consume the production hit_rate field, not
    # hit_count / 6 computed independently in the evaluator.
    base_hits = [
        {
            strategy: float(value)
            for strategy in EXPERTS
            for value in (real_rates.get(issue, {}).get(strategy),)
            if value is not None
        }
        for issue in order
    ]

    gate_dir = max(_diagnostics.SIGNIFICANCE_Z_THRESHOLD, ac.family_z(len(COHERENCE_DIRECTIONS) - 1))
    gate_fus = max(_diagnostics.SIGNIFICANCE_Z_THRESHOLD, ac.family_z(len(FUSION_SCHEMES) - 1))
    train_len = max(0, train_end - warmup)

    # calibration against the real strategy
    real = [real_hits.get(issue, {}).get(_mc.ADAPTIVE_STRATEGY_ID) for issue in order]
    real_train_values = [int(v) for v in real[warmup:train_end] if v is not None]
    real_oos_values = [int(v) for v in real[train_end:] if v is not None]
    real_train, real_train_z = stats(real_train_values)
    real_oos, real_oos_z = stats(real_oos_values)
    real_train_n = len(real_train_values)
    real_oos_n = len(real_oos_values)

    def _real_segment(name: str, mean: float, z: float, count: int) -> str:
        if not count:
            return f"{name}=n/a"
        return f"{name}={mean:.4f} z={z:+.2f} n={count}"

    # The live build already returned the conformist weights (identical to
    # ma.coherence_weights); compute only the remaining directions.
    coh_by_direction: Dict[str, List[Dict[str, float]]] = {"conformist": live_coherence}
    for direction in COHERENCE_DIRECTIONS:
        if direction not in coh_by_direction:
            coh_by_direction[direction] = build_coherence(rank_maps_by_issue, direction)
    cur_vc, cur_cc = FUSION_SCHEMES[CURRENT_FUSION]
    perf_cache: Dict[Tuple[int, float, float, int], Dict[str, float]] = {}
    cur_hits = evaluate(
        cur_vc, cur_cc, coh_by_direction["conformist"], order, winning,
        rank_maps_by_issue, base_hits, warmup, perf_cache=perf_cache,
    )
    cur_train, cur_train_z = stats(cur_hits[:train_len])
    cur_oos, cur_oos_z = stats(cur_hits[train_len:])
    print("\nCALIBRATION:")
    if real_train_n or real_oos_n:
        print(
            "  real coherence_adaptive_v3   "
            + _real_segment("train", real_train, real_train_z, real_train_n)
            + " | "
            + _real_segment("oos", real_oos, real_oos_z, real_oos_n)
        )
    else:
        print("  real coherence_adaptive_v3   no REVIEWED history in this database")
    print(f"  evaluator(current config)    train={cur_train:.4f} z={cur_train_z:+.2f} | "
          f"oos={cur_oos:.4f} z={cur_oos_z:+.2f}")
    cal_train = aa.calibration_report(
        real[warmup:train_end], cur_hits[:train_len], issues=order[warmup:train_end]
    )
    cal_oos = aa.calibration_report(
        real[train_end:], cur_hits[train_len:], issues=order[train_end:]
    )
    calibrated = aa.calibration_ok(cal_train, cal_oos)
    print(f"  paired evaluator-real (TOST ±{aa.CALIBRATION_TOLERANCE:.3f}, min n={aa.CALIBRATION_MIN_N}): "
          f"train diff={float(cal_train['mean_diff']):+.4f} "
          f"97.5%CI=[{float(cal_train['ci_low']):+.4f},{float(cal_train['ci_high']):+.4f}] "
          f"status={cal_train['status']} | oos diff={float(cal_oos['mean_diff']):+.4f} "
          f"97.5%CI=[{float(cal_oos['ci_low']):+.4f},{float(cal_oos['ci_high']):+.4f}] "
          f"status={cal_oos['status']} | calibration_ok={calibrated}")

    cold_status = aa.performance_status(base_hits, warmup)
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
                f"{aa.CALIBRATION_MIN_N} per segment"
            )
        msg = "calibration unavailable / grid not identifiable: " + "; ".join(reasons)
        print(f"\n{msg}")
        print("VERDICT: SKIPPED (no structural verdict)")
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
                            "calibrated": False,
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

    # 1) coherence direction
    print(f"\n=== 1) coherence direction (fixed current fusion formula, gate z>={gate_dir:.2f}) ===")
    dir_hits: Dict[str, List[int]] = {}
    dir_stats: Dict[str, Dict[str, object]] = {}
    for direction in COHERENCE_DIRECTIONS:
        hits = evaluate(
            cur_vc, cur_cc, coh_by_direction[direction], order, winning,
            rank_maps_by_issue, base_hits, warmup, perf_cache=perf_cache,
        )
        tr, tr_z = stats(hits[:train_len])
        oo, oo_z = stats(hits[train_len:])
        dir_hits[direction] = hits
        dir_stats[direction] = {"train": tr, "train_z": tr_z, "oos": oo, "oos_z": oo_z}
        print(f"  {direction:<12} train={tr:.4f} z={tr_z:+.2f} | oos={oo:.4f} z={oo_z:+.2f}")
    print("  paired vs conformist (gain = alt - conformist):")
    direction_passing: List[str] = []
    for direction in COHERENCE_DIRECTIONS:
        if direction == "conformist":
            continue
        pair = _slice_pair(dir_hits["conformist"], dir_hits[direction], train_end, warmup)
        dir_stats[direction].update(pair)
        passed = _passes(pair, gate_dir)
        dir_stats[direction]["passes"] = passed
        if passed:
            direction_passing.append(direction)
        print(f"    {direction:<12} train gain={pair['train_gain']:+.4f} z={pair['train_paired_z']:+.2f} | "
              f"oos gain={pair['oos_gain']:+.4f} z={pair['oos_paired_z']:+.2f} "
              f"{'PASS' if passed else 'fail'}")

    # 2) fusion coefficients (fixed current direction)
    print(f"\n=== 2) fusion coefficients (fixed conformist coherence, gate z>={gate_fus:.2f}) ===")
    fus_hits: Dict[str, List[int]] = {}
    fus_stats: Dict[str, Dict[str, object]] = {}
    for name, (vc, cc) in FUSION_SCHEMES.items():
        hits = evaluate(
            vc, cc, coh_by_direction["conformist"], order, winning,
            rank_maps_by_issue, base_hits, warmup, perf_cache=perf_cache,
        )
        tr, tr_z = stats(hits[:train_len])
        oo, oo_z = stats(hits[train_len:])
        fus_hits[name] = hits
        fus_stats[name] = {"train": tr, "train_z": tr_z, "oos": oo, "oos_z": oo_z}
        print(f"  {name:<28} train={tr:.4f} z={tr_z:+.2f} | oos={oo:.4f} z={oo_z:+.2f}")
    print("  paired vs current (gain = alt - current):")
    fusion_passing: List[str] = []
    for name in FUSION_SCHEMES:
        if name == CURRENT_FUSION:
            continue
        pair = _slice_pair(fus_hits[CURRENT_FUSION], fus_hits[name], train_end, warmup)
        fus_stats[name].update(pair)
        passed = _passes(pair, gate_fus)
        fus_stats[name]["passes"] = passed
        if passed:
            fusion_passing.append(name)
        print(f"    {name:<28} train gain={pair['train_gain']:+.4f} z={pair['train_paired_z']:+.2f} | "
              f"oos gain={pair['oos_gain']:+.4f} z={pair['oos_paired_z']:+.2f} "
              f"{'PASS' if passed else 'fail'}")

    # verdict: needs paired significance on BOTH segments after Bonferroni correction
    passing = [("direction", name) for name in direction_passing] + [
        ("fusion", name) for name in fusion_passing
    ]
    best_name, best_oos, best_kind = "current", cur_oos, "current"
    for kind, stats_map in (("direction", dir_stats), ("fusion", fus_stats)):
        for name, st in stats_map.items():
            if name in ("conformist", CURRENT_FUSION):
                continue
            if st["oos"] > best_oos:
                best_name, best_oos, best_kind = name, st["oos"], kind
    if passing:
        verdict = "ADOPT"
    else:
        verdict = "KEEP CURRENT STRUCTURE (no OOS evidence of improvement)"
    print(f"\nVERDICT: {verdict}")
    print(f"  best OOS variant on paper: {best_kind}:{best_name} ({best_oos:.4f}) vs current {cur_oos:.4f}")
    print(f"  decision threshold: paired gain > 0 AND paired z >= gate on TRAIN and OOS "
          f"(direction gate={gate_dir:.2f}, fusion gate={gate_fus:.2f})")

    if args.json:
        payload = {
            "status": "ok",
            "issues": n,
            "warmup": warmup,
            "train_end": train_end,
            "direction_gate": gate_dir,
            "fusion_gate": gate_fus,
            "cold_start": cold_status,
            "calibration": {
                "real_train": real_train if real_train_n else None,
                "real_oos": real_oos if real_oos_n else None,
                "real_train_n": real_train_n, "real_oos_n": real_oos_n,
                "evaluator_train": cur_train, "evaluator_oos": cur_oos,
                "paired_train": cal_train,
                "paired_oos": cal_oos,
                "calibrated": calibrated,
            },
            "direction": dir_stats,
            "fusion": fus_stats,
            "passing": [{"kind": kind, "name": name} for kind, name in passing],
            "verdict": verdict,
        }
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        print(f"  written: {args.json}")


if __name__ == "__main__":
    main()
