#!/usr/bin/env python3
"""Walk-forward validation of the adaptive meta-ensemble (ensemble_v3).

ensemble_v2 = Borda vote over 5 base experts (hot/cold/mom/bal/mined).
ensemble_v3 = the same vote PLUS coherence_adaptive_v3 as a 6th expert.
The meta-ensemble's core hypothesis: adding the adaptive expert as an extra
voter improves the ensemble's hit rate over the 5-expert base ensemble.

This script uses REAL reviewed history (issues where both strategies were
scored at generation time, hence no look-ahead) and runs two paired tests:

  1. ensemble_v3 vs ensemble_v2  — does the 6th (adaptive) expert add value?
  2. coherence_adaptive_v3 vs mean of the 4 adaptive base experts — does the
     adaptive fusion itself beat a plain average of its inputs?

Both tests are evaluated per issue with paired statistics; the family-wise gate
is Bonferroni-corrected for the two tests. TRAIN [warmup, train_end) is inspected;
OOS [train_end, n) is reported unchanged. Read-only: no database writes.

Usage:
  python3 analyze_meta.py
  python3 analyze_meta.py --json /tmp/meta.json
  python3 analyze_meta.py --train 1600 --warmup 0
"""
from __future__ import annotations

import argparse
import json
from marksix_db import connect_db
from typing import Dict, List, Optional, Sequence, Tuple

import analyze_common as ac
from marksix import constants as _mc
from marksix import diagnostics as _diagnostics

EXPECTED = _diagnostics.RANDOM_MAIN_HITS
GATE = _diagnostics.SIGNIFICANCE_Z_THRESHOLD
V2 = "ensemble_v2"
V3 = _mc.ADAPTIVE_ENSEMBLE_STRATEGY_ID
ADAPTIVE = _mc.ADAPTIVE_STRATEGY_ID
BASE_EXPERTS = _mc.ADAPTIVE_EXPERT_IDS  # balanced/hot/cold/momentum


def load(db_path: str) -> List[Tuple[str, Dict[str, float]]]:
    """Chronological list of (issue_no, {strategy: hit_count}) for relevant runs."""
    conn = connect_db(db_path)
    ids = (V2, V3, ADAPTIVE) + tuple(BASE_EXPERTS)
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT issue_no, strategy, hit_count
        FROM prediction_runs
        WHERE status='REVIEWED' AND hit_count IS NOT NULL AND strategy IN ({placeholders})
        ORDER BY id ASC
        """,
        list(ids),
    ).fetchall()
    conn.close()
    by_issue: Dict[str, Dict[str, float]] = {}
    for r in rows:
        by_issue.setdefault(str(r["issue_no"]), {})[str(r["strategy"])] = float(r["hit_count"])

    def key(issue: str) -> Tuple[int, int]:
        try:
            y, seq = issue.split("/")
            return int(y), int(seq)
        except (ValueError, TypeError):
            return (9999, 9999)

    return [(issue, by_issue[issue]) for issue in sorted(by_issue, key=key)]


def paired(a: Sequence[float], b: Sequence[float]) -> Tuple[float, float, int]:
    """mean(b-a), paired z and n; tiny/constant samples handled by shared helper."""
    info = ac.paired_stats(a, b)
    return float(info["mean_diff"]), float(info["z"]), int(info["n"])


def stats(values: Sequence[float]) -> Tuple[float, float]:
    info = ac.summarize(values, EXPECTED, ac.NULL_HIT_VARIANCE)
    return float(info["mean"]), float(info["z"])


def _slice(values: Sequence[float], start: int, end: Optional[int] = None) -> List[float]:
    return list(values[start:end])


def main() -> None:
    ap = argparse.ArgumentParser(description="Walk-forward validation of the adaptive meta-ensemble")
    ap.add_argument("--db", default=_mc.DB_PATH_DEFAULT)
    ap.add_argument("--train", type=int, default=None,
                    help="TRAIN end index: TRAIN = [warmup, train); default 60%% of usable issues")
    ap.add_argument("--warmup", type=int, default=0, help="initial issues skipped")
    ap.add_argument("--json", default="", help="optional path to write JSON results")
    args = ap.parse_args()

    data = load(args.db)
    # keep only issues that have both v2 and v3
    data = [(issue, s) for issue, s in data if V2 in s and V3 in s]
    n = len(data)
    train_arg = ac.default_train_end(n, args.warmup) if args.train is None else args.train
    warmup, train_end, sufficient = ac.resolve_split(n, args.warmup, train_arg)
    gate = max(GATE, ac.family_z(2))
    print(f"paired issues={n} warmup={warmup} train=[{warmup},{train_end}) oos=[{train_end},{n})")
    print(f"random baseline avg_hit={EXPECTED:.4f} gate z>={gate:.2f} (2 tests, Bonferroni)")
    print("gain = (variant - reference)/6\n")
    if not sufficient:
        verdict = ac.split_problem(n, warmup, train_end)
        print(f"VERDICT: {verdict}")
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

    v2_all = [s[V2] for _, s in data]
    v3_all = [s[V3] for _, s in data]

    # Test 1: v3 vs v2 (the meta-ensemble's whole point)
    tr_gain, tr_z, tr_n = paired(
        _slice(v2_all, warmup, train_end), _slice(v3_all, warmup, train_end)
    )
    oo_gain, oo_z, oo_n = paired(_slice(v2_all, train_end), _slice(v3_all, train_end))
    v2_mean, v2_z = stats(_slice(v2_all, train_end))
    v3_mean, v3_z = stats(_slice(v3_all, train_end))
    print("=" * 74)
    print("TEST 1: ensemble_v3 (6 experts) vs ensemble_v2 (5 experts)")
    print("=" * 74)
    print(f"  TRAIN gain={tr_gain/6:+.4f} paired z={tr_z:+.2f} n={tr_n}")
    print(f"  OOS   gain={oo_gain/6:+.4f} paired z={oo_z:+.2f} n={oo_n}")
    print(f"  OOS absolute: v2={v2_mean:.4f} (z={v2_z:+.2f}) v3={v3_mean:.4f} (z={v3_z:+.2f})")

    # Test 2: adaptive expert vs mean of its 4 base experts, aligned by issue index
    # in the SAME chronological sequence as data so TRAIN/OOS splits line up.
    aligned: List[Tuple[int, float, float]] = []
    for idx, (_, s) in enumerate(data):
        if ADAPTIVE in s and all(e in s for e in BASE_EXPERTS):
            base_mean = sum(s[e] for e in BASE_EXPERTS) / len(BASE_EXPERTS)
            aligned.append((idx, float(s[ADAPTIVE]), base_mean))
    tr_aligned = [(a, b) for idx, a, b in aligned if warmup <= idx < train_end]
    oo_aligned = [(a, b) for idx, a, b in aligned if idx >= train_end]
    ad_gain, ad_z, ad_n = paired(
        [b for _, b in tr_aligned], [a for a, _ in tr_aligned]
    )
    ad_oo_gain, ad_oo_z, ad_oo_n = paired(
        [b for _, b in oo_aligned], [a for a, _ in oo_aligned]
    )
    print("\n" + "=" * 74)
    print("TEST 2: coherence_adaptive_v3 vs mean of its 4 base experts")
    print("=" * 74)
    if ad_n >= 2:
        print(f"  TRAIN gain={ad_gain/6:+.4f} paired z={ad_z:+.2f} n={ad_n}")
    else:
        print(f"  TRAIN n/a (insufficient paired sample: n={ad_n})")
    if ad_oo_n >= 2:
        print(f"  OOS   gain={ad_oo_gain/6:+.4f} paired z={ad_oo_z:+.2f} n={ad_oo_n}")
    else:
        print(f"  OOS   n/a (insufficient paired sample: n={ad_oo_n})")

    # Verdict: the 6th expert must add a significant gain on BOTH segments
    passed = (
        tr_n >= 2 and oo_n >= 2
        and tr_gain > 0 and tr_z >= gate
        and oo_gain > 0 and oo_z >= gate
    )
    print("\n" + "=" * 74)
    print(f"判定 (TRAIN 与 OOS v3-v2 配对 z >= {gate:.2f} 且 gain > 0):")
    print("=" * 74)
    verdict = "ADOPT" if passed else "KEEP CURRENT STRUCTURE (no OOS evidence that the 6th expert helps)"
    print(f"  VERDICT: {verdict}")

    if args.json:
        payload = {
            "status": "ok",
            "issues": n,
            "gate": gate,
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
