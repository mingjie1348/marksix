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

All rules come from marksix_local._vote_score_by_rule (single implementation
shared with the live ensemble). Member configs are derived from
marksix_local.STRATEGY_SPECS; the mined member uses the cached winning config.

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
import marksix_local as m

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
    return m._vote_score_by_rule([score_maps[name] for name in names], rule)


def hits_of(voted: Dict[int, float], target: set) -> int:
    picked = m._pick_top_six(voted, "verify")
    return len({n for n, _, _, _ in picked} & target)


def evaluate(
    main: List[List[int]],
    seg: Tuple[int, int],
    members: Optional[Dict[str, Dict[str, float]]] = None,
) -> Dict[str, List[Tuple[int, int]]]:
    """Return per-rule list of (current_hit, alt_hit) pairs for each issue."""
    active = ae.MEMBERS if members is None else members
    names = list(active)
    pairs: Dict[str, List[Tuple[int, int]]] = {r: [] for r in RULES}
    for i in range(*seg):
        score_maps = ae.member_score_maps(main, i, active)
        if score_maps is None:
            continue
        target = set(main[i])
        voted = {r: aggregate(score_maps, r, names) for r in RULES}
        cur_hit = hits_of(voted[CURRENT], target)
        for r in RULES:
            alt_hit = cur_hit if r == CURRENT else hits_of(voted[r], target)
            pairs[r].append((cur_hit, alt_hit))
    return pairs


def paired_stats(pairs: List[Tuple[int, int]]) -> Dict[str, object]:
    cur = [a for a, _ in pairs]
    alt = [b for _, b in pairs]
    info = ac.paired_stats(cur, alt)
    n = len(pairs)
    if n == 0:
        return {"n": 0, "current": 0.0, "alt": 0.0, "gain": 0.0, "z": 0.0,
                "exact": False, "status": "insufficient"}
    return {
        "n": n,
        "current": sum(cur) / n / 6.0,
        "alt": sum(alt) / n / 6.0,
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


def main() -> None:
    ap = argparse.ArgumentParser(description="Walk-forward evaluation of ensemble vote aggregation rules")
    ap.add_argument("--db", default=m.DB_PATH_DEFAULT, help="Path to the Parquet data directory")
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
    gate = max(m.SIGNIFICANCE_Z_THRESHOLD, ac.family_z(len(ALTERNATIVES)))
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
