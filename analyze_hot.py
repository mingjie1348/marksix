#!/usr/bin/env python3
"""Walk-forward validation of hot_v1's core assumption and tuning space.

hot_v1 = _apply_weight_config(window=80, w_freq=0.8, w_omit=0, w_mom=0.2).
Its core hypothesis: numbers that appear OFTEN in the recent window are MORE
likely to be drawn again ("hot number"). If true, winning numbers should have
systematically HIGHER within-window frequency than the pool, i.e. a lower
frequency rank (0=hottest, 48=coldest).

Note this differs from analyze_momentum.py: momentum uses time-decayed weights
1/(1+i), while hot uses a flat count over the window. This script tests the
flat-frequency signal specifically, plus the window-length sensitivity.

Protocol (no look-ahead):
  * For target issue t, frequency is computed from draws strictly before t.
  * The 6-number pool uses only pre-t history.
  * TRAIN [warmup, train_end) reports; OOS [train_end, n) is never used to pick.
  * Per-issue paired z compares each variant against the current config.

Usage:
  python3 analyze_hot.py
  python3 analyze_hot.py --json /tmp/hot.json
  python3 analyze_hot.py --train 1800 --warmup 200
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

# (window, w_freq, w_mom) — current first. w_omit=0: hot strategy excludes
# omission entirely (that is cold_rebound's signal).
CONFIGS: Tuple[Tuple[int, float, float], ...] = (
    (80, 0.8, 0.2),   # current
    (80, 1.0, 0.0),   # pure frequency
    (80, 0.5, 0.5),
    (80, 0.2, 0.8),   # momentum-leaning
    (40, 0.8, 0.2),
    (120, 0.8, 0.2),
    (160, 0.8, 0.2),
    (200, 0.8, 0.2),
    (120, 1.0, 0.0),
    (160, 0.5, 0.5),
)


def load(db_path: str):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    draws = conn.execute(
        "SELECT issue_no, numbers_json FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall()
    order = [str(d["issue_no"]) for d in draws]
    main = [json.loads(d["numbers_json"]) for d in draws]
    conn.close()
    return order, main


def stats(values: Sequence[int]) -> Tuple[float, float]:
    if not values:
        return 0.0, 0.0
    mean = sum(values) / len(values)
    z = (mean - EXPECTED) / math.sqrt(VAR_HITS / len(values))
    return mean, z


def paired(a: Sequence[int], b: Sequence[int]) -> Tuple[float, float]:
    diffs = [y - x for x, y in zip(a, b)]
    n = len(diffs)
    mean = sum(diffs) / n
    var = sum((d - mean) ** 2 for d in diffs) / (n - 1) if n > 1 else 0.0
    se = math.sqrt(var / n)
    return mean, (mean / se if se else math.inf)


def frequency_hypothesis(main: List[List[int]], warmup: int, train_end: int) -> Dict[str, object]:
    """Rank of winning numbers by within-window frequency (0=hottest, 48=coldest). Null mean=24."""
    train_ranks, oos_ranks = [], []
    for t in range(warmup, len(main)):
        history = [main[j] for j in range(t - 1, -1, -1)]
        freq = m._freq_map(history[:80])
        ranked = sorted(freq.items(), key=lambda x: x[1], reverse=True)
        win_set = set(main[t])
        win_ranks = [rank for rank, (num, _) in enumerate(ranked) if num in win_set]
        if not win_ranks:
            continue
        avg_rank = sum(win_ranks) / len(win_ranks)
        (train_ranks if t < train_end else oos_ranks).append(avg_rank)

    def summarize(values: List[float]) -> Dict[str, float]:
        mean = sum(values) / len(values)
        se = math.sqrt((48.0 ** 2 / 12.0) / len(values))
        return {"mean_rank": mean, "z": (mean - 24.0) / se, "issues": len(values)}

    return {"train": summarize(train_ranks), "oos": summarize(oos_ranks)}


def evaluate(window: int, w_freq: float, w_mom: float, main: List[List[int]], warmup: int) -> List[int]:
    hits: List[int] = []
    cfg = {"window": float(window), "w_freq": w_freq, "w_omit": 0.0, "w_mom": w_mom}
    for t in range(warmup, len(main)):
        history = [main[j] for j in range(t - 1, -1, -1)]
        picks, _, _, _ = m._apply_weight_config(history, cfg, "热号策略")
        picked = [p[0] for p in picks]
        hits.append(len(set(picked) & set(main[t])))
    return hits


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=m.DB_PATH_DEFAULT)
    ap.add_argument("--train", type=int, default=1800, help="issues in TRAIN segment")
    ap.add_argument("--warmup", type=int, default=200)
    ap.add_argument("--json", default="", help="optional path to write JSON results")
    args = ap.parse_args()

    order, main = load(args.db)
    n = len(main)
    train_end = min(args.train, n)
    warmup = args.warmup
    print(f"issues={n} warmup={warmup} train=[{warmup},{train_end}) oos=[{train_end},{n})")
    print(f"random baseline avg_hit={EXPECTED:.4f} gate z>={GATE}")

    # 1) core hypothesis
    print("\n=== 1) core hypothesis: winning-number frequency rank (0=hottest,48=coldest) ===")
    hypo = frequency_hypothesis(main, warmup, train_end)
    for seg in ("train", "oos"):
        s = hypo[seg]
        print(f"  {seg:<5} mean_rank={s['mean_rank']:.2f} null=24.0 z={s['z']:+.2f} "
              f"(negative=winning numbers hotter) n={s['issues']}")

    # 2) config grid
    print("\n=== 2) config grid (TRAIN reports, OOS untouched) ===")
    results: Dict[str, List[int]] = {}
    grid_stats: Dict[str, Dict[str, float]] = {}
    for w, wf, wm in CONFIGS:
        hits = evaluate(w, wf, wm, main, warmup)
        tr, tr_z = stats(hits[warmup:train_end])
        oo, oo_z = stats(hits[train_end:])
        key = f"w{w}_f{wf:g}_m{wm:g}"
        results[key] = hits
        grid_stats[key] = {"train": tr, "train_z": tr_z, "oos": oo, "oos_z": oo_z}
        print(f"  {key:<18} train={tr:.4f} z={tr_z:+.2f} | oos={oo:.4f} z={oo_z:+.2f}")

    print("\n=== 3) OOS paired vs current (gain = alt - current) ===")
    cur = results["w80_f0.8_m0.2"]
    paired_stats: Dict[str, Dict[str, float]] = {}
    for key, hits in results.items():
        if key == "w80_f0.8_m0.2":
            continue
        gain, gz = paired(cur[train_end:], hits[train_end:])
        paired_stats[key] = {"gain": gain, "z": gz}
        print(f"  {key:<18} OOS gain={gain:+.4f} paired z={gz:+.2f}")

    # verdict: hypothesis must be supported AND a config must beat current significantly
    hypo_supported = abs(hypo["oos"]["z"]) >= GATE and hypo["oos"]["z"] < 0
    best_alt = None
    for key, ps in paired_stats.items():
        if ps["gain"] > 0 and ps["z"] >= GATE and grid_stats[key]["train_z"] >= GATE:
            best_alt = key
    if hypo_supported or best_alt:
        verdict = "ADOPT"
    else:
        verdict = "KEEP CURRENT STRUCTURE (no OOS evidence of a hot-number signal)"
    print(f"\nVERDICT: {verdict}")
    print(f"  hypothesis z (OOS)={hypo['oos']['z']:+.2f} — |z| must be >= {GATE} and negative to support hot")

    if args.json:
        payload = {
            "hypothesis": hypo,
            "grid": grid_stats,
            "paired_vs_current": paired_stats,
            "verdict": verdict,
        }
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        print(f"  written: {args.json}")


if __name__ == "__main__":
    main()
