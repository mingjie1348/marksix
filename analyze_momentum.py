#!/usr/bin/env python3
"""Walk-forward validation of momentum_v1's core assumption and tuning space.

momentum_v1 = _apply_weight_config(window=80, w_freq=0.1, w_omit=0, w_mom=0.9).
Its core hypothesis: numbers drawn RECENTLY are MORE likely to be drawn again
("hot hand" / momentum). If true, winning numbers should have systematically
HIGHER momentum than the pool, i.e. a lower momentum rank (0=hottest, 48=coldest).
This is the mirror image of cold_rebound_v1's hypothesis.

Protocol (no look-ahead):
  * For target issue t, momentum is computed from draws strictly before t,
    newest-first (draws[0] is the most recent draw before t).
  * The 6-number pool uses only pre-t history.
  * --warmup is the number of initial issues skipped; it is raised to at least
    MIN_HISTORY (80) so both the hypothesis test and the config grid use the
    same sample. --train is the exclusive TRAIN end index: TRAIN is
    [warmup, train), OOS is [train, n). Both segments need >= 2 issues.
  * TRAIN [warmup, train_end) reports; OOS [train_end, n) is never used to pick.
  * Per-issue paired z compares each variant against the current config on both
    TRAIN and OOS. Adoption requires the hypothesis to be supported AND a
    candidate to beat the current config on both segments after Bonferroni
    correction for the candidate family.

Usage:
  python3 analyze_momentum.py
  python3 analyze_momentum.py --json /tmp/momentum.json
  python3 analyze_momentum.py --train 1800 --warmup 200
"""
from __future__ import annotations

import argparse
import json
import math
from marksix_db import connect_db
from typing import Dict, List, Sequence, Tuple

import analyze_common as ac
import marksix.analysis as ma
from marksix import constants as _mc
from marksix import diagnostics as _diagnostics

EXPECTED = _diagnostics.RANDOM_MAIN_HITS
MIN_HISTORY = 80

# (window, w_freq, w_mom) — current first. w_omit=0 for all: momentum strategy
# deliberately excludes omission (that is cold_rebound's signal).
CONFIGS: Tuple[Tuple[int, float, float], ...] = (
    (80, 0.1, 0.9),   # current
    (80, 0.0, 1.0),   # pure momentum
    (80, 0.5, 0.5),
    (80, 0.9, 0.1),   # frequency-leaning (near "hot_v1")
    (40, 0.1, 0.9),
    (120, 0.1, 0.9),
    (160, 0.1, 0.9),
    (200, 0.1, 0.9),
    (120, 0.0, 1.0),
    (160, 0.5, 0.5),
)
GATE = max(_diagnostics.SIGNIFICANCE_Z_THRESHOLD, ac.family_z(len(CONFIGS) - 1))
CURRENT_KEY = "w80_f0.1_m0.9"


def load(db_path: str):
    conn = connect_db(db_path)
    draws = conn.execute(
        "SELECT issue_no, numbers_json FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall()
    order = [str(d["issue_no"]) for d in draws]
    main = [json.loads(d["numbers_json"]) for d in draws]
    conn.close()
    return order, main


def stats(values: Sequence[int]) -> Tuple[float, float]:
    info = ac.summarize(values, EXPECTED, ac.NULL_HIT_VARIANCE)
    return float(info["mean"]), float(info["z"])


def paired(a: Sequence[int], b: Sequence[int]) -> Tuple[float, float]:
    info = ac.paired_stats(a, b)
    return float(info["mean_diff"]), float(info["z"])


def momentum_hypothesis(main: List[List[int]], warmup: int, train_end: int) -> Dict[str, object]:
    """Rank of winning numbers by recent momentum (0=hottest, 48=coldest). Null mean=24."""
    train_ranks, oos_ranks = [], []
    for t in range(max(warmup, MIN_HISTORY), len(main)):
        history = [main[j] for j in range(t - 1, max(-1, t - 1 - MIN_HISTORY), -1)]
        mom = ma.momentum_map(history)
        ranked = sorted(mom.items(), key=lambda x: (-x[1], x[0]))
        win_set = set(main[t])
        win_ranks = [rank for rank, (num, _) in enumerate(ranked) if num in win_set]
        if not win_ranks:
            continue
        avg_rank = sum(win_ranks) / len(win_ranks)
        (train_ranks if t < train_end else oos_ranks).append(avg_rank)

    return {"train": ac.rank_summary(train_ranks), "oos": ac.rank_summary(oos_ranks)}


def _config(window: int, w_freq: float, w_mom: float) -> Dict[str, float]:
    return {"window": float(window), "w_freq": w_freq, "w_omit": 0.0, "w_mom": w_mom}


def evaluate(window: int, w_freq: float, w_mom: float, main: List[List[int]], warmup: int) -> List[int]:
    key = "cfg"
    cfg = _config(window, w_freq, w_mom)
    return ac.evaluate_weight_grid([(key, cfg, "近期动量")], main, warmup)[key]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=_mc.DB_PATH_DEFAULT)
    ap.add_argument("--train", type=int, default=None,
                    help="TRAIN end index: TRAIN = [warmup, train); default 60%% of usable issues")
    ap.add_argument("--warmup", type=int, default=200, help="initial issues skipped (min 80)")
    ap.add_argument("--json", default="", help="optional path to write JSON results")
    args = ap.parse_args()

    order, main = load(args.db)
    n = len(main)
    warmup = max(args.warmup, MIN_HISTORY)
    train_arg = ac.default_train_end(n, warmup) if args.train is None else args.train
    warmup, train_end, sufficient = ac.resolve_split(n, warmup, train_arg)
    print(f"issues={n} warmup={warmup} train=[{warmup},{train_end}) oos=[{train_end},{n})")
    print(f"random baseline avg_hit={EXPECTED:.4f} gate z>={GATE:.2f}")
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

    # 1) core hypothesis
    print("\n=== 1) core hypothesis: winning-number momentum rank (0=hottest,48=coldest) ===")
    hypo = momentum_hypothesis(main, warmup, train_end)
    for seg in ("train", "oos"):
        s = hypo[seg]
        print(f"  {seg:<5} mean_rank={float(s['mean_rank']):.2f} null=24.0 z={float(s['z']):+.2f} "
              f"(negative=winning numbers hotter) n={s['issues']} status={s['status']}")

    # 2) config grid
    print("\n=== 2) config grid (TRAIN reports, OOS reported but not used to select) ===")
    entries = []
    key_order = []
    for w, wf, wm in CONFIGS:
        key = f"w{w}_f{wf:g}_m{wm:g}"
        key_order.append(key)
        entries.append((key, _config(w, wf, wm), "近期动量"))
    results = ac.evaluate_weight_grid(entries, main, warmup)
    train_len = max(0, train_end - warmup)
    grid_stats: Dict[str, Dict[str, object]] = {}
    for key in key_order:
        hits = results[key]
        train_info = ac.summarize(hits[:train_len], EXPECTED, ac.NULL_HIT_VARIANCE)
        oos_info = ac.summarize(hits[train_len:], EXPECTED, ac.NULL_HIT_VARIANCE)
        grid_stats[key] = {
            "train": float(train_info["mean"]),
            "train_z": float(train_info["z"]),
            "train_issues": int(train_info["issues"]),
            "oos": float(oos_info["mean"]),
            "oos_z": float(oos_info["z"]),
            "oos_issues": int(oos_info["issues"]),
        }
        print(f"  {key:<18} train={float(train_info['mean']):.4f} z={float(train_info['z']):+.2f} "
              f"| oos={float(oos_info['mean']):.4f} z={float(oos_info['z']):+.2f}")

    print("\n=== 3) paired vs current (gain = alt - current; TRAIN + OOS) ===")
    cur = results[CURRENT_KEY]
    paired_stats: Dict[str, Dict[str, object]] = {}
    for key, hits in results.items():
        if key == CURRENT_KEY:
            continue
        train_pair = ac.paired_stats(cur[:train_len], hits[:train_len])
        oos_pair = ac.paired_stats(cur[train_len:], hits[train_len:])
        paired_stats[key] = {
            "gain": float(oos_pair["mean_diff"]),
            "z": float(oos_pair["z"]),
            "oos_gain": float(oos_pair["mean_diff"]),
            "oos_z": float(oos_pair["z"]),
            "oos_n": int(oos_pair["n"]),
            "oos_exact": bool(oos_pair["exact"]),
            "train_gain": float(train_pair["mean_diff"]),
            "train_z": float(train_pair["z"]),
            "train_n": int(train_pair["n"]),
        }
        print(f"  {key:<18} OOS gain={float(oos_pair['mean_diff']):+.4f} paired z={float(oos_pair['z']):+.2f} "
              f"| TRAIN gain={float(train_pair['mean_diff']):+.4f} z={float(train_pair['z']):+.2f}")

    hypo_supported = (
        int(hypo["oos"]["issues"]) >= 2
        and abs(float(hypo["oos"]["z"])) >= GATE
        and float(hypo["oos"]["z"]) < 0
    )
    passing = [
        key
        for key, ps in paired_stats.items()
        if ps["train_n"] >= 2
        and ps["oos_n"] >= 2
        and ps["train_gain"] > 0
        and ps["train_z"] >= GATE
        and ps["oos_gain"] > 0
        and ps["oos_z"] >= GATE
    ]
    best_alt = (
        max(passing, key=lambda key: paired_stats[key]["oos_gain"]) if passing else None
    )
    if hypo_supported and best_alt is not None:
        verdict = "ADOPT"
    else:
        verdict = "KEEP CURRENT STRUCTURE (no OOS evidence of a momentum signal)"
    print(f"\nVERDICT: {verdict}")
    print(f"  hypothesis z (OOS)={float(hypo['oos']['z']):+.2f} — |z| must be >= {GATE:.2f} and negative to support momentum")
    print(f"  hypothesis_supported={hypo_supported} best_alt={best_alt}")

    if args.json:
        payload = {
            "status": "ok",
            "gate": GATE,
            "hypothesis": hypo,
            "grid": grid_stats,
            "paired_vs_current": paired_stats,
            "hypothesis_supported": hypo_supported,
            "best_alt": best_alt,
            "verdict": verdict,
        }
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        print(f"  written: {args.json}")


if __name__ == "__main__":
    main()
