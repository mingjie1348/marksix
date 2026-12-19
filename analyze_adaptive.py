#!/usr/bin/env python3
"""Walk-forward evaluation of the adaptive-ensemble hyperparameters.

Protocol (strictly out-of-sample):
  * Weights for issue t use only REVIEWED results from issues strictly before t.
  * The fused 6-number pool for t uses the expert MAIN picks generated for t
    (those picks contain no information about the t draw itself).
  * Hyperparameters are chosen on a TRAIN segment and reported unchanged on a
    disjoint OOS segment; no peeking at OOS when selecting parameters.

This is an approximation of generate_adaptive_strategy(): the 6 saved MAIN picks
per expert are used as a sparse 49-number rank map instead of the full score map.
Calibration against the real coherence_adaptive_v3 result is printed so the
approximation error is explicit.
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
import sqlite3
from typing import Dict, List, Sequence, Tuple

import marksix_local as m

EXPERTS = list(m.ADAPTIVE_EXPERT_IDS)
BASELINE = m.RANDOM_MAIN_RATE
EXPECTED_HITS = m.RANDOM_MAIN_HITS
VAR_HITS = 6.0 * BASELINE * (1.0 - BASELINE)
GRID = {
    "window": (60, 120, 240, 480),
    "decay": (0.95, 0.98, 0.995),
    "prior": (50.0, 200.0, 800.0),
    "beta": (0.0, 0.25),
}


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


def coherence_weights(by_issue, order) -> List[Dict[str, float]]:
    result = []
    for issue in order:
        maps = {s: by_issue.get(issue, {}).get(s, ({n: 0.0 for n in m.ALL_NUMBERS}, 0.0))[0] for s in EXPERTS}
        coherence = {}
        for s in EXPERTS:
            corrs = [m._rank_correlation(maps[s], maps[o]) for o in EXPERTS if o != s]
            coherence[s] = (sum(corrs) / len(corrs) + 1.0) / 2.0
        result.append(m._softmax_weights({k: 4.0 * (v - 0.5) for k, v in coherence.items()}))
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
    return {s: m.ADAPTIVE_WEIGHT_FLOOR + remaining * excess[s] / excess_total for s in EXPERTS}


def evaluate(params, order, winning, by_issue, coh, warmup: int) -> List[int]:
    window, decay, prior, beta = params
    hist = {s: [by_issue.get(issue, {}).get(s, ({}, BASELINE))[1] for issue in order] for s in EXPERTS}
    n = len(order)
    state = {s: (0.0, 0.0, 0.0) for s in EXPERTS}  # S, W, Q
    dw = decay ** window
    d2w = decay ** (2 * window)
    d2 = decay * decay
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
        scores = {
            number: sum(weights[s] * maps[s].get(number, 0.0) for s in EXPERTS)
            for number in m.ALL_NUMBERS
        }
        top6 = sorted(m.ALL_NUMBERS, key=lambda x: (-scores[x], x))[:6]
        hits.append(len(set(top6) & winning[issue]))

        # advance the decaying history with the actual t result (for t+1 only)
        for s in EXPERTS:
            S, W, Q = state[s]
            v = hist[s][t]
            drop_t = t - window
            dropped = hist[s][drop_t] if drop_t >= 0 else 0.0
            S = decay * S + v - dw * dropped
            W = decay * W + 1.0 - dw * (1.0 if drop_t >= 0 else 0.0)
            Q = d2 * Q + 1.0 - d2w * (1.0 if drop_t >= 0 else 0.0)
            state[s] = (S, W, Q)
    return hits


def stats(values: Sequence[int]) -> Tuple[float, float]:
    if not values:
        return 0.0, 0.0
    mean = sum(values) / len(values)
    z = (mean - EXPECTED_HITS) / math.sqrt(VAR_HITS / len(values))
    return mean, z


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=m.DB_PATH_DEFAULT)
    ap.add_argument("--train", type=int, default=1800, help="number of issues in TRAIN segment")
    ap.add_argument("--warmup", type=int, default=200)
    ap.add_argument("--json", default="", help="optional path to write JSON results")
    args = ap.parse_args()

    order, winning, by_issue, real_hits = load(args.db)
    coh = coherence_weights(by_issue, order)
    n = len(order)
    train_end = min(args.train, n)
    oos_start = train_end
    eval_start = args.warmup
    print(f"issues={n} warmup={eval_start} train=[{eval_start},{train_end}) oos=[{oos_start},{n})")
    print(f"random baseline: avg_hit={EXPECTED_HITS:.4f} rate6={BASELINE:.4f}")

    real = [real_hits.get(issue, {}).get(m.ADAPTIVE_STRATEGY_ID, 0) for issue in order]
    real_train, real_train_z = stats(real[eval_start:train_end])
    real_oos, real_oos_z = stats(real[oos_start:])
    print("\nCALIBRATION (real coherence_adaptive_v3):")
    print(f"  train avg_hit={real_train:.4f} z={real_train_z:+.2f} | oos avg_hit={real_oos:.4f} z={real_oos_z:+.2f}")

    current = (m.ADAPTIVE_PERFORMANCE_WINDOW, m.ADAPTIVE_PERFORMANCE_DECAY,
               m.ADAPTIVE_PRIOR_STRENGTH, m.ADAPTIVE_COHERENCE_BETA)
    cur = evaluate(current, order, winning, by_issue, coh, eval_start)
    cur_train, cur_train_z = stats(cur[eval_start:train_end])
    cur_oos, cur_oos_z = stats(cur[oos_start:])
    print(f"  evaluator(current params) train={cur_train:.4f} z={cur_train_z:+.2f} | "
          f"oos={cur_oos:.4f} z={cur_oos_z:+.2f} | train gap vs real={cur_train-real_train:+.4f}")

    keys = list(GRID)
    combos = list(itertools.product(*(GRID[k] for k in keys)))
    results = []
    for params in combos:
        hits = evaluate(params, order, winning, by_issue, coh, eval_start)
        tr, tr_z = stats(hits[eval_start:train_end])
        oo, oo_z = stats(hits[oos_start:])
        results.append({"params": dict(zip(keys, params)), "train": tr, "train_z": tr_z,
                        "oos": oo, "oos_z": oo_z})
    results.sort(key=lambda r: -r["train"])
    print(f"\nGRID: {len(combos)} combinations")
    print("Top 10 by TRAIN avg_hit (OOS is untouched):")
    print("window decay prior beta | train  z     | oos    z")
    for r in results[:10]:
        p = r["params"]
        print(f"{p['window']:>6} {p['decay']:>5.3f} {p['prior']:>5.0f} {p['beta']:>4.2f} | "
              f"{r['train']:.4f} {r['train_z']:+.2f} | {r['oos']:.4f} {r['oos_z']:+.2f}")

    best = results[0]
    print("\nSELECTED on TRAIN, evaluated on OOS:")
    print(f"  params={best['params']}")
    print(f"  train={best['train']:.4f} (z={best['train_z']:+.2f}) | oos={best['oos']:.4f} (z={best['oos_z']:+.2f})")
    print(f"  real adaptive on oos={real_oos:.4f} (z={real_oos_z:+.2f})")
    passed = best["oos_z"] >= m.SIGNIFICANCE_Z_THRESHOLD and best["oos"] > real_oos
    print(f"  decision threshold: oos z >= {m.SIGNIFICANCE_Z_THRESHOLD} AND oos > real adaptive")
    print(f"  VERDICT: {'ADOPT' if passed else 'KEEP CURRENT ALGORITHM (no OOS evidence of improvement)'}")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"calibration": {"real_train": real_train, "real_oos": real_oos,
                                       "evaluator_train": cur_train, "evaluator_oos": cur_oos},
                       "selected": best, "verdict": "ADOPT" if passed else "KEEP",
                       "results": results}, f, indent=2)
        print(f"  written: {args.json}")


if __name__ == "__main__":
    main()
