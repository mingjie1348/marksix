#!/usr/bin/env python3
"""Walk-forward evaluation of ensemble diversity weighting.

Question: does de-correlating the ensemble members (weighting diverse experts
higher) beat the current equal-weight Borda vote out of sample?

Protocol (strictly out-of-sample):
  * Weights for issue t use only the five expert score maps generated from draws
    strictly before t. No current-draw information enters the weights.
  * A paired test compares, on the SAME issue, the equal-weight vote against the
    diversity-weighted vote; this removes per-issue difficulty and is far more
    sensitive than comparing raw hit rates.
  * Temperature T is selected on TRAIN and reported unchanged on a disjoint OOS
    segment; OOS is never used to pick T.

All five ensemble members use window=80, so feature maps are computed once per
issue and reused. Read-only: this script never writes to the database.

Usage:
  python3 analyze_ensemble.py [--db PATH] [--train 1300:1800] [--oos 1800:2300]
                              [--json OUTPUT]
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from typing import Dict, List, Optional, Tuple

import marksix_local as m

FLOOR = 0.05
MEMBERS = {
    "hot": {"window": 80.0, "w_freq": 0.8, "w_omit": 0.0, "w_mom": 0.2},
    "cold": {"window": 80.0, "w_freq": 0.0, "w_omit": 0.7, "w_mom": 0.3},
    "mom": {"window": 80.0, "w_freq": 0.1, "w_omit": 0.0, "w_mom": 0.9},
    "bal": {"window": 80.0, "w_freq": 0.4, "w_omit": 0.3, "w_mom": 0.2,
            "w_pair": 0.05, "w_zone": 0.05},
    "mined": m._default_mined_config(),
}
NAMES = list(MEMBERS)
K = len(NAMES)
SCHEMES: List[Tuple[str, Optional[float]]] = [("equal", None)]
SCHEMES += [("softmax", t) for t in (0.10, 0.15, 0.20, 0.30, 0.50)]
SCHEMES.append(("inv_linear", None))


def load(db_path: str) -> List[List[int]]:
    conn = m.connect_db(db_path)
    rows = m._draws_ordered_asc(conn)
    conn.close()
    return [json.loads(r["numbers_json"]) for r in rows]


def feats_for(main: List[List[int]], i: int) -> Optional[tuple]:
    hist = [main[j] for j in range(i - 1, max(-1, i - 81), -1)]
    if len(hist) < 20:
        return None
    return (
        m._normalize(m._freq_map(hist)),
        m._normalize(m._omission_map(hist)),
        m._normalize(m._momentum_map(hist)),
        m._normalize(m._pair_affinity_map(hist, window=min(200, len(hist)))),
        m._normalize(m._zone_heat_map(hist, window=min(80, len(hist)))),
    )


def score_map(cfg: Dict[str, float], f: tuple) -> Dict[int, float]:
    freq, omission, momentum, pair, zone = f
    return {
        n: freq[n] * cfg.get("w_freq", 0) + omission[n] * cfg.get("w_omit", 0)
           + momentum[n] * cfg.get("w_mom", 0) + pair[n] * cfg.get("w_pair", 0)
           + zone[n] * cfg.get("w_zone", 0)
        for n in m.ALL_NUMBERS
    }


def weights_for(rank_maps: Dict[str, Dict[int, float]], scheme: str,
                temp: Optional[float]) -> Dict[str, float]:
    if scheme == "equal":
        return {name: 1.0 / K for name in NAMES}
    avg_corr = {}
    for a in NAMES:
        cs = [m._rank_correlation(rank_maps[a], rank_maps[b]) for b in NAMES if b != a]
        avg_corr[a] = sum(cs) / len(cs)
    if scheme == "inv_linear":
        raw = {name: max(0.0, 1.0 - avg_corr[name]) for name in NAMES}
    else:
        peak = max(-avg_corr[n] for n in NAMES)
        exps = {n: math.exp((-avg_corr[n] - peak) / float(temp)) for n in NAMES}
        tot = sum(exps.values())
        raw = {n: exps[n] / tot for n in NAMES}
    raw_sum = sum(raw.values())
    return {n: FLOOR + (1.0 - K * FLOOR) * raw[n] / raw_sum for n in NAMES}


def weighted_vote(score_maps: Dict[str, Dict[int, float]],
                  weights: Dict[str, float]) -> Dict[int, float]:
    votes = {n: 0.0 for n in m.ALL_NUMBERS}
    for name in NAMES:
        ranked = sorted(score_maps[name].items(), key=lambda x: x[1], reverse=True)
        w = weights[name]
        for rank, (n, _) in enumerate(ranked):
            votes[n] += w * float(49 - rank)
    return m._normalize(votes)


def hits_of(voted: Dict[int, float], target: set) -> int:
    picked = m._pick_top_six(voted, "verify")
    return len({n for n, _, _, _ in picked} & target)


def evaluate(main: List[List[int]], seg: Tuple[int, int]) -> Dict[Tuple[str, Optional[float]], List[Tuple[int, int]]]:
    pairs = {s: [] for s in SCHEMES}
    for i in range(*seg):
        f = feats_for(main, i)
        if f is None:
            continue
        score_maps = {name: score_map(cfg, f) for name, cfg in MEMBERS.items()}
        rank_maps = {name: m._percentile_rank_map(score_maps[name]) for name in NAMES}
        eq_hit = hits_of(weighted_vote(score_maps, {n: 1.0 / K for n in NAMES}), set(main[i]))
        for s in SCHEMES:
            alt_hit = hits_of(weighted_vote(score_maps, weights_for(rank_maps, *s)), set(main[i]))
            pairs[s].append((eq_hit, alt_hit))
    return pairs


def paired_stats(pairs: List[Tuple[int, int]]) -> Dict[str, float]:
    diffs = [alt - eq for eq, alt in pairs]  # alt - eq
    n = len(diffs)
    mean = sum(diffs) / n
    var = sum((x - mean) ** 2 for x in diffs) / (n - 1)
    se = math.sqrt(var / n)
    return {
        "n": n,
        "eq": sum(a for a, _ in pairs) / n / 6.0,
        "alt": sum(b for _, b in pairs) / n / 6.0,
        "gain": mean / 6.0,
        "z": mean / se if se else 0.0,
    }


def parse_span(text: str) -> Tuple[int, int]:
    a, b = text.split(":")
    return int(a), int(b)


def main() -> None:
    ap = argparse.ArgumentParser(description="Walk-forward evaluation of ensemble diversity weighting")
    ap.add_argument("--db", default=m.DB_PATH_DEFAULT, help="Path to the Parquet data directory")
    ap.add_argument("--train", default="1300:1800", help="TRAIN span start:end")
    ap.add_argument("--oos", default="1800:2300", help="OOS span start:end")
    ap.add_argument("--json", help="Optional path to write full results as JSON")
    args = ap.parse_args()

    main_draws = load(args.db)
    train, oos = parse_span(args.train), parse_span(args.oos)
    cutoff = min(train[1], oos[0])

    print(f"draws={len(main_draws)} TRAIN={train} OOS={oos} floor={FLOOR}")
    print("gain = (diversity命中 - 等权重命中)/6; z = 配对检验\n")

    train_pairs = evaluate(main_draws, train)
    train_res = {s: paired_stats(v) for s, v in train_pairs.items()}
    print("=" * 72)
    print("TRAIN: 按配对增益选择权重方案")
    print("=" * 72)
    for s in SCHEMES:
        r = train_res[s]
        print(f"  {str(s):22s} eq={r['eq']:.4f} alt={r['alt']:.4f} "
              f"gain={r['gain']:+.4f} z={r['z']:+.2f}")
    best = max(SCHEMES, key=lambda s: train_res[s]["gain"])
    print(f"\n  TRAIN 最佳: {best} (gain={train_res[best]['gain']:+.4f})")

    oos_pairs = evaluate(main_draws, oos)
    oos_res = {s: paired_stats(v) for s, v in oos_pairs.items()}
    print("\n" + "=" * 72)
    print("OOS: TRAIN 选定方案的样本外表现")
    print("=" * 72)
    for s in SCHEMES:
        r = oos_res[s]
        mark = "  <== 选定" if s == best else ""
        print(f"  {str(s):22s} eq={r['eq']:.4f} alt={r['alt']:.4f} "
              f"gain={r['gain']:+.4f} z={r['z']:+.2f}{mark}")

    sel = oos_res[best]
    passed = sel["z"] >= m.SIGNIFICANCE_Z_THRESHOLD and sel["gain"] > 0
    print("\n" + "=" * 72)
    print(f"判定 (配对 z >= {m.SIGNIFICANCE_Z_THRESHOLD} 且 gain > 0):")
    print("=" * 72)
    print(f"  OOS {best}: gain={sel['gain']:+.4f} z={sel['z']:+.2f} n={sel['n']}")
    verdict = "ADOPT" if passed else "KEEP EQUAL WEIGHT (no OOS evidence)"
    print(f"  VERDICT: {verdict}")

    if args.json:
        payload = {
            "train": {str(s): train_res[s] for s in SCHEMES},
            "oos": {str(s): oos_res[s] for s in SCHEMES},
            "selected": str(best),
            "verdict": verdict,
        }
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        print(f"  written: {args.json}")


if __name__ == "__main__":
    main()
