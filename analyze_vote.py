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

All rules come from marksix.analysis.vote_score_by_rule (single implementation
shared with the live ensemble). Member configs are derived from
marksix.strategies.STRATEGY_SPECS; the mined member uses the cached winning config.

Protocol (strictly out-of-sample, no look-ahead):
  * For issue i, every member score map uses only draws strictly before i.
  * TRAIN selects the best alternative rule by paired gain; OOS is untouched.
  * The selected rule must beat the current rule with a paired z clearing the
    Bonferroni gate on BOTH TRAIN and OOS to adopt.

Read-only: this script never writes to the database or changes the algorithm.

Usage:
  python3 analyze_vote.py
  python3 analyze_vote.py --train 1300:1800 --oos 1800:2500 --json /tmp/vote.json
"""
from __future__ import annotations

import argparse
import json
from typing import Dict, List, Optional, Tuple

import analyze_common as ac
import analyze_ensemble as ae
import marksix.analysis as ma
from marksix import constants as _mc
from marksix import diagnostics as _diagnostics

CURRENT = "borda_full"
ALTERNATIVES = ("top10", "top15", "top20", "reciprocal", "mean_score")
RULES = (CURRENT,) + ALTERNATIVES


def aggregate(
    score_maps: Dict[str, Dict[int, float]],
    rule: str,
    members: Optional[List[str]] = None,
) -> Dict[int, float]:
    """Turn each member's score map into votes and sum with equal weight."""
    names = list(score_maps) if members is None else list(members)
    if not names:
        raise ValueError("aggregate requires at least one ensemble member")
    missing = [name for name in names if name not in score_maps]
    if missing:
        raise ValueError(f"Unknown ensemble member(s): {', '.join(missing)}")
    return ma.vote_score_by_rule([score_maps[name] for name in names], rule)


def evaluate(
    main: List[List[int]],
    seg: Tuple[int, int],
    members: Optional[Dict[str, Dict[str, float]]] = None,
) -> Dict[str, List[Tuple[int, int]]]:
    """Return per-rule list of (current_hit, alt_hit) pairs for each issue."""
    active = ae.MEMBERS if members is None else members
    names = list(active)

    def issue_hits(i: int):
        score_maps = ae.member_score_maps(main, i, active)
        if score_maps is None:
            return None
        target = set(main[i])
        return {rule: ac.hits_of(aggregate(score_maps, rule, names), target) for rule in RULES}

    return ac.collect_variant_pairs(main, seg, issue_hits, RULES, CURRENT)


def paired_stats(pairs: List[Tuple[int, int]]) -> Dict[str, object]:
    return ac.paired_pick_stats(pairs, baseline_key="current")


parse_span = ac.parse_span
clamp_span = ac.clamp_span


def main() -> None:
    ap = argparse.ArgumentParser(description="Walk-forward evaluation of ensemble vote aggregation rules")
    ap.add_argument("--db", default=_mc.DB_PATH_DEFAULT, help="Path to the Parquet data directory")
    ap.add_argument("--train", default=None, help="TRAIN span start:end (default auto 60%%)")
    ap.add_argument("--oos", default=None, help="OOS span start:end (default auto 40%%)")
    ap.add_argument("--json", help="Optional path to write full results as JSON")
    args = ap.parse_args()

    main_draws, members = ae.load_context(args.db)
    n = len(main_draws)
    try:
        train_raw = parse_span(args.train) if args.train is not None else None
        oos_raw = parse_span(args.oos) if args.oos is not None else None
    except ValueError as exc:
        ap.error(str(exc))
    # C4: auto split when omitted; explicit spans keep historical behaviour.
    warmup = 20
    if train_raw is None and oos_raw is None:
        cut = ac.default_train_end(n, warmup)
        train_raw, oos_raw = (warmup, cut), (cut, n)
    elif train_raw is None:
        train_raw = (warmup, max(warmup, min(oos_raw[0], n)))
    elif oos_raw is None:
        oos_raw = (max(warmup, min(train_raw[1], n)), n)
    train = clamp_span(train_raw, n)
    oos = clamp_span(oos_raw, n)
    if oos[0] < train[1]:
        ap.error(
            f"OOS span {list(oos)} overlaps TRAIN span {list(train)}; "
            "OOS must start at or after TRAIN end"
        )
    gate = max(_diagnostics.SIGNIFICANCE_Z_THRESHOLD, ac.family_z(len(ALTERNATIVES)))
    print(f"draws={n} TRAIN={train} OOS={oos} gate z>={gate:.2f}")
    print(f"current rule = {CURRENT} (49-rank); gain = (alt-current)/6\n")

    train_n = train[1] - train[0]
    oos_n = oos[1] - oos[0]
    if train_n < 30 or oos_n < 30:
        verdict = "INSUFFICIENT SAMPLE (segment < 30 issues); no conclusion"
        print(f"TRAIN n={train_n}, OOS n={oos_n}")
        print(f"VERDICT: {verdict}")
        if args.json:
            payload = {
                "status": "insufficient",
                "issues": n,
                "train_span": list(train),
                "oos_span": list(oos),
                "train_n": train_n,
                "oos_n": oos_n,
                "verdict": verdict,
            }
            with open(args.json, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
                print(f"  written: {args.json}")
        return

    train_pairs = evaluate(main_draws, train, members)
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
    print(f"\n  TRAIN 最佳替代: {best} (gain={train_res[best]['gain']:+.4f}, "
          f"z={train_res[best]['z']:+.2f})")

    oos_pairs = evaluate(main_draws, oos, members)
    oos_res = {r: paired_stats(oos_pairs[r]) for r in RULES}
    print("\n" + "=" * 74)
    print("OOS: selected rule's out-of-sample performance vs current")
    print("=" * 74)
    for r in RULES:
        s = oos_res[r]
        mark = "  <== SELECTED" if r == best else ""
        print(f"  {r:<12} current={s['current']:.4f} alt={s['alt']:.4f} "
              f"gain={s['gain']:+.4f} z={s['z']:+.2f}{mark}")

    train_sel = train_res[best]
    sel = oos_res[best]
    passed = (
        int(train_sel["n"]) >= 2 and int(sel["n"]) >= 2
        and train_sel["status"] != "insufficient"
        and sel["status"] != "insufficient"
        and train_sel["gain"] > 0 and train_sel["z"] >= gate
        and sel["gain"] > 0 and sel["z"] >= gate
    )
    print("\n" + "=" * 74)
    print(f"判定 (TRAIN 与 OOS 选定规则配对 z >= {gate:.2f} 且 gain > 0):")
    print("=" * 74)
    print(f"  TRAIN {best}: gain={train_sel['gain']:+.4f} z={train_sel['z']:+.2f} n={train_sel['n']}")
    print(f"  OOS   {best}: gain={sel['gain']:+.4f} z={sel['z']:+.2f} n={sel['n']}")
    verdict = "ADOPT" if passed else "KEEP CURRENT Borda FULL-RANK (no OOS evidence)"
    print(f"  VERDICT: {verdict}")

    if args.json:
        payload = {
            "status": "ok",
            "issues": n,
            "gate": gate,
            "train_span": list(train),
            "oos_span": list(oos),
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
