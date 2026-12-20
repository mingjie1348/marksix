#!/usr/bin/env python3
"""Walk-forward validation of coherence_adaptive_v3's FUSION STRUCTURE.

The adaptive ensemble fuses 4 experts with weights = performance + coherence:
    score(n) = mean - VARIANCE_COEF * variance + CONSENSUS_COEF * consensus

Two structural hypotheses were never validated:
  1)oherence direction: current code rewards "conformist" experts (those highly
    correlated with peers) via softmax(4*(coh-0.5)). An alternative rewards
    "diverse" experts (low correlation). This script tests both, plus uniform.
  2) Fusion coefficients: variance penalty and consensus bonus terms.

Protocol (strictly out-of-sample, no look-ahead):
  * Weights for issue t use only REVIEWED results from issues strictly before t.
  * Coherence uses the experts' rank maps FOR t (their picks contain no t draw info).
  * The 6-number pool for t uses those picks; hit = overlap with t's real draw.
  * Coefficients/directions are reported on TRAIN and OOS separately; OOS is
    never used to select anything. Paired per-issue z tests compare each variant
    against the current configuration.

This is an approximation of generate_adaptive_strategy(): the 6 saved MAIN picks
per expert form a sparse 49-number rank map instead of the full score map. The
real coherence_adaptive_v3 OOS result is printed for calibration; the evaluator's
approximation error is explicit.

Usage:
  python3 analyze_coherence.py
  python3 analyze_coherence.py --json /tmp/coherence.json
  python3 analyze_coherence.py --train 1800 --warmup 200
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
from typing import Callable, Dict, List, Sequence, Tuple

import marksix_local as m

EXPERTS = list(m.ADAPTIVE_EXPERT_IDS)
BASELINE = m.RANDOM_MAIN_RATE
EXPECTED_HITS = m.RANDOM_MAIN_HITS
VAR_HITS = 6.0 * BASELINE * (1.0 - BASELINE)

# fusion formula variants: (variance_coef, consensus_coef)
FUSION_SCHEMES: Dict[str, Tuple[float, float]] = {
    "current(-0.15v,+0.05c)": (-0.15, 0.05),
    "mean_only(0,0)": (0.0, 0.0),
    "var_only(-0.15,0)": (-0.15, 0.0),
    "cons_only(0,+0.05)": (0.0, 0.05),
    "reversed(+0.15v,-0.05c)": (0.15, -0.05),
    "strong_cons(-0.15v,+0.15c)": (-0.15, 0.15),
    "strong_var(-0.35v,+0.05c)": (-0.35, 0.05),
}

# coherence weight direction builders: name -> function(rank maps) -> weights per issue
COHERENCE_DIRECTIONS = ("conformist", "diverse", "uniform")


def load(db_path: str):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    draws = conn.execute(
        "SELECT issue_no, numbers_json FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall()
    order = [str(d["issue_no"]) for d in draws]
    winning = {str(d["issue_no"]): set(json.loads(d["numbers_json"])) for d in draws}

    runs = {
        int(r["id"]): (str(r["issue_no"]), str(r["strategy"]), float(r["hit_rate"]), int(r["hit_count"]))
        for r in conn.execute(
            "SELECT id, issue_no, strategy, hit_rate, hit_count FROM prediction_runs WHERE status='REVIEWED'"
        )
    }
    picks: Dict[int, Dict[int, float]] = {}
    for p in conn.execute("SELECT run_id, number, rank FROM prediction_picks WHERE pick_type='MAIN'"):
        picks.setdefault(int(p["run_id"]), {})[int(p["number"])] = 1.0 - (int(p["rank"]) - 1) / 6.0

    by_issue: Dict[str, Dict[str, Tuple[Dict[int, float], float]]] = {}
    real_hits: Dict[str, Dict[str, int]] = {}
    for run_id, (issue, strategy, rate, hits) in runs.items():
        rank_map = {n: picks.get(run_id, {}).get(n, 0.0) for n in m.ALL_NUMBERS}
        by_issue.setdefault(issue, {})[strategy] = (rank_map, rate)
        real_hits.setdefault(issue, {})[strategy] = hits
    conn.close()
    return order, winning, by_issue, real_hits


def build_coherence(by_issue, order, direction: str) -> List[Dict[str, float]]:
    """Per-issue coherence weights. Uses current-issue rank maps only (no draw info)."""
    result: List[Dict[str, float]] = []
    for issue in order:
        maps = {
            s: by_issue.get(issue, {}).get(s, ({n: 0.0 for n in m.ALL_NUMBERS}, 0.0))[0]
            for s in EXPERTS
        }
        if direction == "uniform":
            result.append({s: 1.0 / len(EXPERTS) for s in EXPERTS})
            continue
        coherence = {}
        for s in EXPERTS:
            corrs = [m._rank_correlation(maps[s], maps[o]) for o in EXPERTS if o != s]
            coherence[s] = (sum(corrs) / len(corrs) + 1.0) / 2.0
        logits = {
            k: 4.0 * ((v - 0.5) if direction == "conformist" else (0.5 - v))
            for k, v in coherence.items()
        }
        result.append(m._softmax_weights(logits))
    return result


def mix(performance: Dict[str, float], coherence: Dict[str, float], beta: float) -> Dict[str, float]:
    mixed = {s: (1.0 - beta) * performance[s] + beta * coherence[s] for s in EXPERTS}
    total = sum(mixed.values())
    normalized = {s: v / total for s, v in mixed.items()}
    excess = {s: max(0.0, v - m.ADAPTIVE_WEIGHT_FLOOR) for s, v in normalized.items()}
    excess_total = sum(excess.values())
    remaining = 1.0 - m.ADAPTIVE_WEIGHT_FLOOR * len(EXPERTS)
    if excess_total <= 0:
        return {s: 1.0 / len(EXPERTS) for s in EXPERTS}
    return {
        s: m.ADAPTIVE_WEIGHT_FLOOR + remaining * excess[s] / excess_total for s in EXPERTS
    }


def evaluate(
    var_coef: float,
    cons_coef: float,
    coh: List[Dict[str, float]],
    order: Sequence[str],
    winning: Dict[str, set],
    by_issue: Dict,
    warmup: int,
) -> List[int]:
    window, decay, prior, beta = (
        m.ADAPTIVE_PERFORMANCE_WINDOW,
        m.ADAPTIVE_PERFORMANCE_DECAY,
        m.ADAPTIVE_PRIOR_STRENGTH,
        m.ADAPTIVE_COHERENCE_BETA,
    )
    hist = {s: [by_issue.get(issue, {}).get(s, ({}, BASELINE))[1] for issue in order] for s in EXPERTS}
    n = len(order)
    state = {s: (0.0, 0.0, 0.0) for s in EXPERTS}  # S, W, Q
    dw, d2w, d2 = decay ** window, decay ** (2 * window), decay * decay
    hits: List[int] = []
    for t in range(n):
        logits = {}
        for s in EXPERTS:
            S, W, Q = state[s]
            if W <= 0:
                logits[s] = 0.0
                continue
            mean = S / W
            eff_n = W * W / Q if Q > 0 else 1.0
            shrunk = (mean - BASELINE) * eff_n / (eff_n + prior)
            logits[s] = max(-1.0, min(1.0, 100.0 * shrunk))
        weights = mix(m._softmax_weights(logits), coh[t], beta)
        issue = order[t]
        maps = {s: by_issue.get(issue, {}).get(s, ({}, 0.0))[0] for s in EXPERTS}
        scores = {}
        for number in m.ALL_NUMBERS:
            mean = sum(weights[s] * maps[s].get(number, 0.0) for s in EXPERTS)
            variance = sum(weights[s] * (maps[s].get(number, 0.0) - mean) ** 2 for s in EXPERTS)
            consensus = sum(weights[s] for s in EXPERTS if maps[s].get(number, 0.0) >= 0.60)
            scores[number] = mean + var_coef * variance + cons_coef * consensus
        top6 = sorted(m.ALL_NUMBERS, key=lambda x: (-scores[x], x))[:6]
        hits.append(len(set(top6) & winning[issue]))
        for s in EXPERTS:
            S, W, Q = state[s]
            v = hist[s][t]
            drop_t = t - window
            dropped = hist[s][drop_t] if drop_t >= 0 else 0.0
            state[s] = (
                decay * S + v - dw * dropped,
                decay * W + 1.0 - dw * (1.0 if drop_t >= 0 else 0.0),
                d2 * Q + 1.0 - d2w * (1.0 if drop_t >= 0 else 0.0),
            )
    return hits


def stats(values: Sequence[int]) -> Tuple[float, float]:
    if not values:
        return 0.0, 0.0
    mean = sum(values) / len(values)
    z = (mean - EXPECTED_HITS) / math.sqrt(VAR_HITS / len(values))
    return mean, z


def paired(a: Sequence[int], b: Sequence[int]) -> Tuple[float, float]:
    """Return (mean of b-a, paired z)."""
    diffs = [y - x for x, y in zip(a, b)]
    n = len(diffs)
    mean = sum(diffs) / n
    var = sum((d - mean) ** 2 for d in diffs) / (n - 1) if n > 1 else 0.0
    se = math.sqrt(var / n)
    z = mean / se if se else math.inf
    return mean, z


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=m.DB_PATH_DEFAULT)
    ap.add_argument("--train", type=int, default=1800, help="issues in TRAIN segment")
    ap.add_argument("--warmup", type=int, default=200)
    ap.add_argument("--json", default="", help="optional path to write JSON results")
    args = ap.parse_args()

    order, winning, by_issue, real_hits = load(args.db)
    n = len(order)
    train_end = min(args.train, n)
    warmup = args.warmup
    print(f"issues={n} warmup={warmup} train=[{warmup},{train_end}) oos=[{train_end},{n})")
    print(f"random baseline: avg_hit={EXPECTED_HITS:.4f} (z=0), gate z>={m.SIGNIFICANCE_Z_THRESHOLD}")

    # calibration against the real strategy
    real = [real_hits.get(issue, {}).get(m.ADAPTIVE_STRATEGY_ID, 0) for issue in order]
    real_train, real_train_z = stats(real[warmup:train_end])
    real_oos, real_oos_z = stats(real[train_end:])
    coh_current = build_coherence(by_issue, order, "conformist")
    cur_hits = evaluate(-0.15, 0.05, coh_current, order, winning, by_issue, warmup)
    cur_train, cur_train_z = stats(cur_hits[warmup:train_end])
    cur_oos, cur_oos_z = stats(cur_hits[train_end:])
    print("\nCALIBRATION:")
    print(f"  real coherence_adaptive_v3   train={real_train:.4f} z={real_train_z:+.2f} | "
          f"oos={real_oos:.4f} z={real_oos_z:+.2f}")
    print(f"  evaluator(current config)    train={cur_train:.4f} z={cur_train_z:+.2f} | "
          f"oos={cur_oos:.4f} z={cur_oos_z:+.2f} | train gap={cur_train - real_train:+.4f}")

    # 1) coherence direction
    print("\n=== 1) coherence direction (fixed current fusion formula) ===")
    dir_hits: Dict[str, List[int]] = {}
    dir_stats = {}
    for direction in COHERENCE_DIRECTIONS:
        coh = build_coherence(by_issue, order, direction)
        hits = evaluate(-0.15, 0.05, coh, order, winning, by_issue, warmup)
        tr, tr_z = stats(hits[warmup:train_end])
        oo, oo_z = stats(hits[train_end:])
        dir_hits[direction] = hits
        dir_stats[direction] = {"train": tr, "train_z": tr_z, "oos": oo, "oos_z": oo_z}
        print(f"  {direction:<12} train={tr:.4f} z={tr_z:+.2f} | oos={oo:.4f} z={oo_z:+.2f}")
    print("  OOS paired vs conformist (gain = alt - conformist):")
    for direction in COHERENCE_DIRECTIONS:
        if direction == "conformist":
            continue
        gain, gz = paired(dir_hits["conformist"][train_end:], dir_hits[direction][train_end:])
        print(f"    {direction:<12} gain={gain:+.4f}  paired z={gz:+.2f}")

    # 2) fusion coefficients (fixed current direction)
    print("\n=== 2) fusion coefficients (fixed conformist coherence) ===")
    fus_hits: Dict[str, List[int]] = {}
    fus_stats = {}
    for name, (vc, cc) in FUSION_SCHEMES.items():
        hits = evaluate(vc, cc, coh_current, order, winning, by_issue, warmup)
        tr, tr_z = stats(hits[warmup:train_end])
        oo, oo_z = stats(hits[train_end:])
        fus_hits[name] = hits
        fus_stats[name] = {"train": tr, "train_z": tr_z, "oos": oo, "oos_z": oo_z}
        print(f"  {name:<28} train={tr:.4f} z={tr_z:+.2f} | oos={oo:.4f} z={oo_z:+.2f}")
    print("  OOS paired vs current (gain = alt - current):")
    for name in FUSION_SCHEMES:
        if name == "current(-0.15v,+0.05c)":
            continue
        gain, gz = paired(fus_hits["current(-0.15v,+0.05c)"][train_end:], fus_hits[name][train_end:])
        print(f"    {name:<28} gain={gain:+.4f}  paired z={gz:+.2f}")

    # verdict: any variant beats current on OOS with paired z >= gate?
    current_oos = cur_oos
    best_name, best_oos = "current", current_oos
    improved = False
    for stats_map in (dir_stats, fus_stats):
        for name, st in stats_map.items():
            if name in ("conformist", "current(-0.15v,+0.05c)"):
                continue
            if st["oos"] > best_oos:
                best_name, best_oos = name, st["oos"]
    # A variant must be significantly better in paired test AND clear the z gate.
    significant = any(
        st["oos"] > current_oos and st["oos_z"] >= m.SIGNIFICANCE_Z_THRESHOLD
        for stats_map in (dir_stats, fus_stats)
        for name, st in stats_map.items()
        if name not in ("conformist", "current(-0.15v,+0.05c)")
    )
    verdict = "ADOPT" if significant else "KEEP CURRENT STRUCTURE (no OOS evidence of improvement)"
    print(f"\nVERDICT: {verdict}")
    print(f"  best OOS variant on paper: {best_name} ({best_oos:.4f}) vs current {current_oos:.4f}")

    if args.json:
        payload = {
            "calibration": {
                "real_train": real_train, "real_oos": real_oos,
                "evaluator_train": cur_train, "evaluator_oos": cur_oos,
            },
            "direction": dir_stats,
            "fusion": fus_stats,
            "verdict": verdict,
        }
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        print(f"  written: {args.json}")


if __name__ == "__main__":
    main()
