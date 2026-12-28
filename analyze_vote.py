#!/usr/bin/env python3
"""Walk-forward validation of the ensemble's VOTE AGGREGATION RULE.

Ensemble members are already fixed (equal weight, verified in analyze_ensemble.py).
This script tests a different question: HOW each member's ranking is converted
into a vote and aggregated. The current rule is Borda full-rank: every number
gets (49 - rank) points, so even rank-48 "also-rans" cast a vote.

Candidate rules (all with equal member weight, no member reweighting):
  * borda_full : (49 - rank) for all 49 numbers            <- current
  * top10      : (10 - rank) for the top 10, else 0
  * top15      : (15 - rank) for the top 15, else 0
  * top20      : (20 - rank) for the top 20, else 0
  * reciprocal : 1/(1 + rank) for all numbers
  * mean_score : mean of each member's normalized score (no rank transform)

Protocol (strictly out-of-sample, no look-ahead):
  * For issue i, every member score map uses only draws strictly before i.
  * TRAIN selects the best alternative rule by paired gain; OOS is untouched.
  * The selected rule's OOS paired z vs the current rule must be >= 2.73 to adopt.

Read-only: this script never writes to the database or changes the algorithm.

Usage:
  python3 analyze_vote.py
  python3 analyze_vote.py --train 1300:1800 --oos 1800:2500 --json /tmp/vote.json
"""
from __future__ import annotations

import argparse
import json
import math
from typing import Dict, List, Tuple

import marksix_local as m
import analyze_ensemble as ae

CURRENT = "borda_full"
ALTERNATIVES = ("top10", "top15", "top20", "reciprocal", "mean_score")
RULES = (CURRENT,) + ALTERNATIVES
GATE = m.SIGNIFICANCE_Z_THRESHOLD


def aggregate(score_maps: Dict[str, Dict[int, float]], rule: str) -> Dict[int, float]:
    """Turn each member's score map into votes and sum with equal weight."""
    votes = {n: 0.0 for n in m.ALL_NUMBERS}
    for name in ae.NAMES:
        raw = score_maps[name]
        if rule == "mean_score":
            norm = m._normalize(raw)
            for n in m.ALL_NUMBERS:
                votes[n] += norm[n]
            continue
        ranked = sorted(raw.items(), key=lambda x: x[1], reverse=True)
        for rank, (n, _) in enumerate(ranked):
            if rule == CURRENT:
                votes[n] += float(49 - rank)
            elif rule.startswith("top"):
                k = int(rule[3:])
                if rank < k:
                    votes[n] += float(k - rank)
            elif rule == "reciprocal":
                votes[n] += 1.0 / (1.0 + rank)
    return m._normalize(votes)


def hits_of(voted: Dict[int, float], target: set) -> int:
    picked = m._pick_top_six(voted, "verify")
    return len({n for n, _, _, _ in picked} & target)


def evaluate(main: List[List[int]], seg: Tuple[int, int]) -> Dict[str, List[Tuple[int, int]]]:
    """Return per-rule list of (current_hit, alt_hit) pairs for each issue."""
    pairs: Dict[str, List[Tuple[int, int]]] = {r: [] for r in RULES}
    for i in range(*seg):
        f = ae.feats_for(main, i)
        if f is None:
            continue
        score_maps = {name: ae.score_map(cfg, f) for name, cfg in ae.MEMBERS.items()}
        cur_hit = hits_of(aggregate(score_maps, CURRENT), set(main[i]))
        for r in RULES:
            alt_hit = hits_of(aggregate(score_maps, r), set(main[i]))
            pairs[r].append((cur_hit, alt_hit))
    return pairs


def paired_stats(pairs: List[Tuple[int, int]]) -> Dict[str, float]:
    diffs = [alt - cur for cur, alt in pairs]  # alt - current
    n = len(diffs)
    mean = sum(diffs) / n
    var = sum((x - mean) ** 2 for x in diffs) / (n - 1) if n > 1 else 0.0
    se = math.sqrt(var / n)
    return {
        "n": n,
        "current": sum(a for a, _ in pairs) / n / 6.0,
        "alt": sum(b for _, b in pairs) / n / 6.0,
        "gain": mean / 6.0,
        "z": mean / se if se else 0.0,
    }


def parse_span(text: str) -> Tuple[int, int]:
    a, b = text.split(":")
    return int(a), int(b)


def main() -> None:
    ap = argparse.ArgumentParser(description="Walk-forward evaluation of ensemble vote aggregation rules")
    ap.add_argument("--db", default=m.DB_PATH_DEFAULT, help="Path to the Parquet data directory")
    ap.add_argument("--train", default="1300:1800", help="TRAIN span start:end")
    ap.add_argument("--oos", default="1800:2500", help="OOS span start:end")
    ap.add_argument("--json", help="Optional path to write full results as JSON")
    args = ap.parse_args()

    main_draws = ae.load(args.db)
    train, oos = parse_span(args.train), parse_span(args.oos)
    print(f"draws={len(main_draws)} TRAIN={train} OOS={oos} gate z>={GATE}")
    print(f"current rule = {CURRENT} (49-rank); gain = (alt-current)/6\n")

    train_pairs = evaluate(main_draws, train)
    train_res = {r: paired_stats(train_pairs[r]) for r in RULES}
    print("=" * 74)
    print("TRAIN: select the best alternative rule by paired gain")
    print("=" * 74)
    for r in RULES:
        s = train_res[r]
        print(f"  {r:<12} current={s['current']:.4f} alt={s['alt']:.4f} "
              f"gain={s['gain']:+.4f} z={s['z']:+.2f} n={s['n']}")
    # best alternative excludes the current rule (gain=0 by construction)
    best = max(ALTERNATIVES, key=lambda r: train_res[r]["gain"])
    print(f"\n  TRAIN 最佳替代: {best} (gain={train_res[best]['gain']:+.4f}, z={train_res[best]['z']:+.2f})")

    oos_pairs = evaluate(main_draws, oos)
    oos_res = {r: paired_stats(oos_pairs[r]) for r in RULES}
    print("\n" + "=" * 74)
    print("OOS: selected rule's out-of-sample performance vs current")
    print("=" * 74)
    for r in RULES:
        s = oos_res[r]
        mark = "  <== SELECTED" if r == best else ""
        print(f"  {r:<12} current={s['current']:.4f} alt={s['alt']:.4f} "
              f"gain={s['gain']:+.4f} z={s['z']:+.2f}{mark}")

    sel = oos_res[best]
    passed = sel["z"] >= GATE and sel["gain"] > 0
    print("\n" + "=" * 74)
    print(f"判定 (OOS 选定规则配对 z >= {GATE} 且 gain > 0):")
    print("=" * 74)
    print(f"  OOS {best}: gain={sel['gain']:+.4f} z={sel['z']:+.2f} n={sel['n']}")
    verdict = "ADOPT" if passed else "KEEP CURRENT Borda FULL-RANK (no OOS evidence)"
    print(f"  VERDICT: {verdict}")

    if args.json:
        payload = {
            "train": {r: train_res[r] for r in RULES},
            "oos": {r: oos_res[r] for r in RULES},
            "selected": best,
            "verdict": verdict,
        }
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        print(f"  written: {args.json}")


if __name__ == "__main__":
    main()
