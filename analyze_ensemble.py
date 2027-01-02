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
  * Temperature T is selected on TRAIN and must beat equal weight with a paired
    z clearing the Bonferroni gate on BOTH TRAIN and OOS; OOS is never used to
    pick T.

All five ensemble members use window=80, so feature maps are computed once per
issue via marksix.analysis.compute_feature_maps and reused. Member configs are
derived from marksix.strategies.STRATEGY_SPECS (mined member uses the cached winning
config when available). Read-only: this script never writes to the database.

Usage:
  python3 analyze_ensemble.py [--db PATH] [--train 1300:1800] [--oos 1800:2300]
                              [--json OUTPUT]
"""
from __future__ import annotations

import argparse
import json
import math
from typing import Dict, List, Optional, Tuple

import analyze_common as ac
import marksix.analysis as ma
from marksix import constants as _mc
from marksix import diagnostics as _diagnostics
from marksix import queries as _queries
from marksix import strategies as _strategies

FLOOR = 0.05
MEMBER_ALIASES = ("hot", "cold", "mom", "bal", "mined")
MEMBER_STRATEGIES = tuple(ma.VOTE_MEMBER_ORDER) + ("pattern_mined_v1",)
NAMES = list(MEMBER_ALIASES)


def member_configs(mined_cfg: Optional[Dict[str, float]] = None) -> Dict[str, Dict[str, float]]:
    """Member configs derived from STRATEGY_SPECS (single source of truth)."""
    configs = ma.vote_member_configs(mined_cfg)
    return {alias: dict(cfg) for alias, cfg in zip(MEMBER_ALIASES, configs)}


MEMBERS = member_configs()
K = len(NAMES)
SCHEMES: List[Tuple[str, Optional[float]]] = [("equal", None)]
SCHEMES += [("softmax", t) for t in (0.10, 0.15, 0.20, 0.30, 0.50)]
SCHEMES.append(("inv_linear", None))


def load(db_path: str) -> List[List[int]]:
    conn = _queries.connect_db(db_path)
    rows = ma.draws_ordered_asc(conn)
    conn.close()
    return [json.loads(r["numbers_json"]) for r in rows]


def load_context(db_path: str) -> Tuple[List[List[int]], Dict[str, Dict[str, float]]]:
    conn = _queries.connect_db(db_path)
    rows = ma.draws_ordered_asc(conn)
    mined_cfg = _strategies.cached_mined_config(conn)
    conn.close()
    return [json.loads(r["numbers_json"]) for r in rows], member_configs(mined_cfg)


def feats_for(
    main: List[List[int]], i: int, window: int = 80
) -> Optional[Dict[str, Dict[int, float]]]:
    hist = [main[j] for j in range(i - 1, max(-1, i - 1 - max(window, 20)), -1)]
    if len(hist) < 20:
        return None
    return ma.compute_feature_maps(hist, window)


def score_map(cfg: Dict[str, float], f: Dict[str, Dict[int, float]]) -> Dict[int, float]:
    """Weighted score map using the exact live scoring formula."""
    return ma.weighted_score_map(f, cfg)


def member_score_maps(
    main: List[List[int]],
    i: int,
    members: Dict[str, Dict[str, float]],
) -> Optional[Dict[str, Dict[int, float]]]:
    """Per-member score maps for issue i, honouring each member's own window.

    Feature maps are computed once per distinct window size and shared across
    members (the original helper hard-coded window 80, which silently
    mis-simulated a mined member configured with 40/60/120/160).
    """
    windows = {
        name: max(20, int(cfg.get("window", 80))) for name, cfg in members.items()
    }
    max_window = max(windows.values()) if windows else 20
    hist = [main[j] for j in range(i - 1, max(-1, i - 1 - max_window), -1)]
    if len(hist) < 20:
        return None
    feature_cache: Dict[int, Dict[str, Dict[int, float]]] = {}
    maps: Dict[str, Dict[int, float]] = {}
    for name, cfg in members.items():
        window = windows[name]
        features = feature_cache.get(window)
        if features is None:
            features = ma.compute_feature_maps(hist, window)
            feature_cache[window] = features
        maps[name] = ma.weighted_score_map(features, cfg)
    return maps


def weights_for(rank_maps: Dict[str, Dict[int, float]], scheme: str,
                temp: Optional[float]) -> Dict[str, float]:
    names = list(rank_maps)
    if not names:
        raise ValueError("weights_for requires at least one member")
    if scheme == "equal":
        return {name: 1.0 / len(names) for name in names}
    if scheme not in ("inv_linear", "softmax"):
        raise ValueError(f"Unknown diversity weighting scheme: {scheme!r}")
    avg_corr = {}
    for a in names:
        cs = [ma.rank_correlation(rank_maps[a], rank_maps[b]) for b in names if b != a]
        avg_corr[a] = sum(cs) / len(cs) if cs else 0.0
    if scheme == "inv_linear":
        raw = {name: max(0.0, 1.0 - avg_corr[name]) for name in names}
    else:
        if temp is None or float(temp) <= 0.0:
            raise ValueError(f"softmax temperature must be positive, got {temp!r}")
        peak = max(-avg_corr[n] for n in names)
        exps = {n: math.exp((-avg_corr[n] - peak) / float(temp)) for n in names}
        tot = sum(exps.values())
        raw = {n: exps[n] / tot for n in names}
    if sum(raw.values()) <= 0.0:
        return {name: 1.0 / len(names) for name in names}
    raw_sum = sum(raw.values())
    k = len(names)
    return {n: FLOOR + (1.0 - k * FLOOR) * raw[n] / raw_sum for n in names}


def weighted_vote(score_maps: Dict[str, Dict[int, float]],
                  weights: Dict[str, float]) -> Dict[int, float]:
    votes = {n: 0.0 for n in _mc.ALL_NUMBERS}
    for name in score_maps:
        ranked = sorted(score_maps[name].items(), key=lambda x: (-x[1], x[0]))
        w = weights[name]
        for rank, (n, _) in enumerate(ranked):
            votes[n] += w * float(49 - rank)
    return ma.normalize_scores(votes)


def evaluate(
    main: List[List[int]],
    seg: Tuple[int, int],
    members: Optional[Dict[str, Dict[str, float]]] = None,
) -> Dict[Tuple[str, Optional[float]], List[Tuple[int, int]]]:
    active = MEMBERS if members is None else members
    active_names = list(active)
    equal_weights = {n: 1.0 / len(active_names) for n in active_names}

    def issue_hits(i: int):
        score_maps = member_score_maps(main, i, active)
        if score_maps is None:
            return None
        target = set(main[i])
        rank_maps = {name: ma.percentile_rank_map(score_maps[name]) for name in active_names}
        equal_hit = ac.hits_of(weighted_vote(score_maps, equal_weights), target)
        hits: Dict[Tuple[str, Optional[float]], int] = {}
        for scheme in SCHEMES:
            hits[scheme] = (
                equal_hit
                if scheme[0] == "equal"
                else ac.hits_of(weighted_vote(score_maps, weights_for(rank_maps, *scheme)), target)
            )
        return hits

    baseline = next(scheme for scheme in SCHEMES if scheme[0] == "equal")
    return ac.collect_variant_pairs(main, seg, issue_hits, SCHEMES, baseline)


def paired_stats(pairs: List[Tuple[int, int]]) -> Dict[str, object]:
    return ac.paired_pick_stats(pairs, baseline_key="eq")


parse_span = ac.parse_span
clamp_span = ac.clamp_span


def main() -> None:
    ap = argparse.ArgumentParser(description="Walk-forward evaluation of ensemble diversity weighting")
    ap.add_argument("--db", default=_mc.DB_PATH_DEFAULT, help="Path to the Parquet data directory")
    ap.add_argument("--train", default=None, help="TRAIN span start:end (default auto 60%%)")
    ap.add_argument("--oos", default=None, help="OOS span start:end (default auto 40%%)")
    ap.add_argument("--json", help="Optional path to write full results as JSON")
    args = ap.parse_args()

    main_draws, members = load_context(args.db)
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
    gate = max(_diagnostics.SIGNIFICANCE_Z_THRESHOLD, ac.family_z(len(SCHEMES) - 1))
    print(f"draws={n} TRAIN={train} OOS={oos} floor={FLOOR} gate z>={gate:.2f}")
    print("gain = (diversity命中 - 等权重命中)/6; z = 配对检验\n")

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
    train_res = {s: paired_stats(v) for s, v in train_pairs.items()}
    print("=" * 72)
    print("TRAIN: 按配对增益选择权重方案（未选 equal）")
    print("=" * 72)
    for s in SCHEMES:
        r = train_res[s]
        print(f"  {str(s):22s} eq={r['eq']:.4f} alt={r['alt']:.4f} "
              f"gain={r['gain']:+.4f} z={r['z']:+.2f} n={r['n']}")
    alternatives = [s for s in SCHEMES if s[0] != "equal"]
    best = max(alternatives, key=lambda s: train_res[s]["gain"])
    print(f"\n  TRAIN 最佳: {best} (gain={train_res[best]['gain']:+.4f}, "
          f"z={train_res[best]['z']:+.2f})")

    oos_pairs = evaluate(main_draws, oos, members)
    oos_res = {s: paired_stats(v) for s, v in oos_pairs.items()}
    print("\n" + "=" * 72)
    print("OOS: TRAIN 选定方案的样本外表现")
    print("=" * 72)
    for s in SCHEMES:
        r = oos_res[s]
        mark = "  <== 选定" if s == best else ""
        print(f"  {str(s):22s} eq={r['eq']:.4f} alt={r['alt']:.4f} "
              f"gain={r['gain']:+.4f} z={r['z']:+.2f}{mark}")

    train_sel = train_res[best]
    sel = oos_res[best]
    passed = (
        int(train_sel["n"]) >= 2 and int(sel["n"]) >= 2
        and train_sel["status"] != "insufficient"
        and sel["status"] != "insufficient"
        and train_sel["gain"] > 0 and train_sel["z"] >= gate
        and sel["gain"] > 0 and sel["z"] >= gate
    )
    print("\n" + "=" * 72)
    print(f"判定 (TRAIN 与 OOS 配对 z >= {gate:.2f} 且 gain > 0):")
    print("=" * 72)
    print(f"  TRAIN {best}: gain={train_sel['gain']:+.4f} z={train_sel['z']:+.2f} n={train_sel['n']}")
    print(f"  OOS   {best}: gain={sel['gain']:+.4f} z={sel['z']:+.2f} n={sel['n']}")
    verdict = "ADOPT" if passed else "KEEP EQUAL WEIGHT (no OOS evidence)"
    print(f"  VERDICT: {verdict}")

    if args.json:
        payload = {
            "status": "ok",
            "issues": n,
            "gate": gate,
            "train_span": list(train),
            "oos_span": list(oos),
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
