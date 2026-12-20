#!/usr/bin/env python3
"""Walk-forward validation of the adaptive meta-ensemble (ensemble_v3).

ensemble_v2 = Borda vote over 5 base experts (hot/cold/mom/bal/mined).
ensemble_v3 = the same vote PLUS coherence_adaptive_v3 as a 6th expert.
The meta-ensemble's core hypothesis: adding the adaptive expert as an extra
voter improves the ensemble's hit rate over the 5-expert base ensemble.

This script uses REAL reviewed history (2611 issues where both strategies were
scored at generation time, hence no look-ahead) and runs two paired tests:

  1. ensemble_v3 vs ensemble_v2  — does the 6th (adaptive) expert add value?
  2. coherence_adaptive_v3 vs mean of the 4 adaptive base experts — does the
     adaptive fusion itself beat a plain average of its inputs?

TRAIN [warmup, train_end) is inspected; OOS [train_end, n) is reported but never
used to pick anything. Read-only: no database writes, no algorithm changes.

Usage:
  python3 analyze_meta.py
  python3 analyze_meta.py --json /tmp/meta.json
  python3 analyze_meta.py --train 1600 --warmup 0
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
from typing import Dict, List, Sequence, Tuple

import marksix_local as m

BASELINE = m.RANDOM_MAIN_RATE
EXPECTED = m.RANDOM_MAIN_HITS
VAR_HITS = 6.0 * BASELINE * (1.0 - BASELINE)
GATE = m.SIGNIFICANCE_Z_THRESHOLD
V2 = "ensemble_v2"
V3 = m.ADAPTIVE_ENSEMBLE_STRATEGY_ID
ADAPTIVE = m.ADAPTIVE_STRATEGY_ID
BASE_EXPERTS = m.ADAPTIVE_EXPERT_IDS  # balanced/hot/cold/momentum


def load(db_path: str) -> List[Tuple[str, Dict[str, float]]]:
    """Chronological list of (issue_no, {strategy: hit_count}) for relevant runs."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    ids = (V2, V3, ADAPTIVE) + tuple(BASE_EXPERTS)
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT issue_no, strategy, hit_count
        FROM prediction_runs
        WHERE status='REVIEWED' AND strategy IN ({placeholders})
        ORDER BY id ASC
        """,
        list(ids),
    ).fetchall()
    conn.close()
    by_issue: Dict[str, Dict[str, float]] = {}
    for r in rows:
        by_issue.setdefault(str(r["issue_no"]), {})[str(r["strategy"])] = float(r["hit_count"])
    # deterministic chronological order by issue_no (YY/NNN) as fallback
    def key(issue: str) -> Tuple[int, int]:
        try:
            y, seq = issue.split("/")
            return int(y), int(seq)
        except (ValueError, TypeError):
            return (9999, 9999)
    return [(issue, by_issue[issue]) for issue in sorted(by_issue, key=key)]


def paired(a: Sequence[float], b: Sequence[float]) -> Tuple[float, float, int]:
    """mean(b-a) and paired z; returns gain, z, n."""
    diffs = [y - x for x, y in zip(a, b)]
    n = len(diffs)
    mean = sum(diffs) / n
    var = sum((d - mean) ** 2 for d in diffs) / (n - 1) if n > 1 else 0.0
    se = math.sqrt(var / n)
    return mean, (mean / se if se else 0.0), n


def stats(values: Sequence[float]) -> Tuple[float, float]:
    if not values:
        return 0.0, 0.0
    mean = sum(values) / len(values)
    z = (mean - EXPECTED) / math.sqrt(VAR_HITS / len(values))
    return mean, z


def main() -> None:
    ap = argparse.ArgumentParser(description="Walk-forward validation of the adaptive meta-ensemble")
    ap.add_argument("--db", default=m.DB_PATH_DEFAULT)
    ap.add_argument("--train", type=int, default=1600, help="issues in TRAIN segment")
    ap.add_argument("--warmup", type=int, default=0)
    ap.add_argument("--json", default="", help="optional path to write JSON results")
    args = ap.parse_args()

    data = load(args.db)
    # keep only issues that have both v2 and v3
    data = [(issue, s) for issue, s in data if V2 in s and V3 in s]
    n = len(data)
    train_end = min(args.train, n)
    print(f"paired issues={n} warmup={args.warmup} train=[{args.warmup},{train_end}) oos=[{train_end},{n})")
    print(f"random baseline avg_hit={EXPECTED:.4f} gate z>={GATE}")
    print(f"gain = (variant - reference)/6\n")

    v2_all = [s[V2] for _, s in data]
    v3_all = [s[V3] for _, s in data]
    ad_all = [s[ADAPTIVE] for _, s in data if ADAPTIVE in s]
    base_mean_all = [
        sum(s[e] for e in BASE_EXPERTS if e in s) / sum(1 for e in BASE_EXPERTS if e in s)
        for _, s in data if all(e in s for e in BASE_EXPERTS)
    ]

    # Test 1: v3 vs v2 (the meta-ensemble's whole point)
    tr_gain, tr_z, tr_n = paired(v2_all[args.warmup:train_end], v3_all[args.warmup:train_end])
    oo_gain, oo_z, oo_n = paired(v2_all[train_end:], v3_all[train_end:])
    v2_mean, v2_z = stats(v2_all[train_end:])
    v3_mean, v3_z = stats(v3_all[train_end:])
    print("=" * 74)
    print("TEST 1: ensemble_v3 (6 experts) vs ensemble_v2 (5 experts)")
    print("=" * 74)
    print(f"  TRAIN gain={tr_gain/6:+.4f} paired z={tr_z:+.2f} n={tr_n}")
    print(f"  OOS   gain={oo_gain/6:+.4f} paired z={oo_z:+.2f} n={oo_n}")
    print(f"  OOS absolute: v2={v2_mean:.4f} (z={v2_z:+.2f}) v3={v3_mean:.4f} (z={v3_z:+.2f})")

    # Test 2: adaptive expert vs mean of its 4 base experts
    # align by issue order (only issues with all base experts + adaptive)
    ad_pairs = [
        (s[ADAPTIVE], sum(s[e] for e in BASE_EXPERTS) / len(BASE_EXPERTS))
        for _, s in data if ADAPTIVE in s and all(e in s for e in BASE_EXPERTS)
    ]
    ad_gain, ad_z, ad_n = paired(
        [b for _, b in ad_pairs[args.warmup:train_end]],
        [a for a, _ in ad_pairs[args.warmup:train_end]],
    )
    ad_oo_gain, ad_oo_z, ad_oo_n = paired(
        [b for _, b in ad_pairs[train_end:]],
        [a for a, _ in ad_pairs[train_end:]],
    )
    print("\n" + "=" * 74)
    print("TEST 2: coherence_adaptive_v3 vs mean of its 4 base experts")
    print("=" * 74)
    print(f"  TRAIN gain={ad_gain/6:+.4f} paired z={ad_z:+.2f} n={ad_n}")
    print(f"  OOS   gain={ad_oo_gain/6:+.4f} paired z={ad_oo_z:+.2f} n={ad_oo_n}")

    # Verdict: the 6th expert must add a significant OOS gain AND be positive
    passed = oo_gain > 0 and oo_z >= GATE
    print("\n" + "=" * 74)
    print(f"判定 (OOS v3-v2 配对 z >= {GATE} 且 gain > 0):")
    print("=" * 74)
    verdict = "ADOPT" if passed else "KEEP CURRENT STRUCTURE (no OOS evidence that the 6th expert helps)"
    print(f"  VERDICT: {verdict}")

    if args.json:
        payload = {
            "issues": n,
            "test1_v3_vs_v2": {
                "train": {"gain": tr_gain / 6, "z": tr_z, "n": tr_n},
                "oos": {"gain": oo_gain / 6, "z": oo_z, "n": oo_n,
                        "v2_mean": v2_mean, "v3_mean": v3_mean,
                        "v2_z": v2_z, "v3_z": v3_z},
            },
            "test2_adaptive_vs_base_mean": {
                "train": {"gain": ad_gain / 6, "z": ad_z, "n": ad_n},
                "oos": {"gain": ad_oo_gain / 6, "z": ad_oo_z, "n": ad_oo_n},
            },
            "verdict": verdict,
        }
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        print(f"  written: {args.json}")


if __name__ == "__main__":
    main()
