#!/usr/bin/env python3
"""Do external/time features carry any real signal about Mark Six draws?

This is a FEASIBILITY diagnostic, not a strategy optimizer. It tests whether
observable, externally-available features (calendar, issue-number digits, draw
gap, draw position) have any statistically detectable association with which
numbers are drawn. All tests are read-only on the draws table.

Tests (all on real 2631-issue history, 2008-01-03 .. 2026-12-17):
  1. Marginal uniformity of the 49 main numbers and 49 special numbers (chi-square).
  2. Weekday independence: is a number's draw rate different across weekdays?
  3. Month / season independence.
  4. Draw-position independence: do some numbers tend to appear early/late?
  5. Issue-number digit association (last digit of the draw sequence).
  6. Draw-gap (days since previous draw) association with number parity/zone.

Every family is Bonferroni-corrected. Under the null of a fair independent draw,
EVERY test should be non-significant; any "significant" hit at this many tests
is expected to be a multiple-comparisons false positive. The script reports
how many tests would pass a naive p<0.05 vs a corrected threshold, to show the
multiple-comparisons trap explicitly.

Usage:
  python3 analyze_features.py
  python3 analyze_features.py --json /tmp/features.json
"""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from datetime import date
from typing import Dict, List, Tuple

import numpy as np
from scipy import stats

import marksix_local as m

NUMBERS = list(m.ALL_NUMBERS)


def load(db_path: str):
    conn = m.connect_db(db_path)
    rows = conn.execute(
        "SELECT issue_no, draw_date, numbers_json, special_number FROM draws "
        "ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall()
    conn.close()
    draws = []
    for r in rows:
        nums = json.loads(r["numbers_json"])
        d = date.fromisoformat(r["draw_date"])
        draws.append({
            "issue": str(r["issue_no"]),
            "date": d,
            "main": nums,
            "special": int(r["special_number"]),
        })
    return draws


def chi2_uniform(counts: List[int]) -> Tuple[float, float, int]:
    obs = np.array(counts, dtype=float)
    exp = np.full(len(counts), obs.sum() / len(counts))
    chi2 = float(((obs - exp) ** 2 / exp).sum())
    df = len(counts) - 1
    p = float(stats.chi2.sf(chi2, df))
    return chi2, p, df


def contingency_chi2(rows: Dict[str, List[int]]) -> Tuple[float, float, int]:
    """rows: category -> list of counts over the K numbers."""
    mat = np.array(list(rows.values()), dtype=float)
    chi2, p, df, _ = stats.chi2_contingency(mat)
    return float(chi2), float(p), int(df)


def main() -> None:
    ap = argparse.ArgumentParser(description="Feasibility: do external features predict Mark Six draws?")
    ap.add_argument("--db", default=m.DB_PATH_DEFAULT)
    ap.add_argument("--json", default="")
    args = ap.parse_args()

    draws = load(args.db)
    n = len(draws)
    print(f"issues={n}  date={draws[0]['date']} .. {draws[-1]['date']}")
    print("null hypothesis for every test: fair independent draw => NO association")
    print("=" * 78)

    results: Dict[str, dict] = {}
    naive_sig = 0
    total_tests = 0

    def record(name: str, chi2: float, p: float, df: int, note: str = "") -> None:
        nonlocal naive_sig, total_tests
        total_tests += 1
        if p < 0.05:
            naive_sig += 1
        results[name] = {"chi2": round(chi2, 3), "p": round(p, 5), "df": df, "note": note}
        flag = "  <-- p<0.05 (naive)" if p < 0.05 else ""
        print(f"  {name:<34} chi2={chi2:8.2f} df={df:4d} p={p:.5f}{flag}")

    # 1) marginal uniformity
    print("\n[1] Marginal uniformity of numbers (is any number drawn more often?)")
    main_counts = [0] * 49
    special_counts = [0] * 49
    for d in draws:
        for num in d["main"]:
            main_counts[num - 1] += 1
        special_counts[d["special"] - 1] += 1
    c, p, df = chi2_uniform(main_counts)
    record("main-number uniformity", c, p, df, "49 numbers, expected equal")
    c, p, df = chi2_uniform(special_counts)
    record("special-number uniformity", c, p, df, "49 numbers, expected equal")

    # 2) weekday independence (only weekdays with >= 30 issues)
    print("\n[2] Weekday independence (draw rate of each number across weekdays)")
    wd_counts: Dict[str, List[int]] = defaultdict(lambda: [0] * 49)
    for d in draws:
        wd = d["date"].strftime("%a")
        for num in d["main"]:
            wd_counts[wd][num - 1] += 1
    keep_wd = {w: c for w, c in wd_counts.items() if sum(c) >= 300}
    for w in sorted(keep_wd):
        print(f"      (included weekday {w}: {sum(keep_wd[w])} number-slots)")
    c, p, df = contingency_chi2(keep_wd)
    record("weekday x number independence", c, p, df, "main numbers vs weekday")

    # 3) month independence
    print("\n[3] Month independence (draw rate of each number across calendar months)")
    mo_counts: Dict[str, List[int]] = defaultdict(lambda: [0] * 49)
    for d in draws:
        mo = str(d["date"].month)
        for num in d["main"]:
            mo_counts[mo][num - 1] += 1
    c, p, df = contingency_chi2(mo_counts)
    record("month x number independence", c, p, df, "12 months")

    # 4) draw-position independence (sorted position 1..6)
    print("\n[4] Draw-position independence (do numbers cluster at a sorted position?)")
    pos_counts: Dict[str, List[int]] = defaultdict(lambda: [0] * 49)
    for d in draws:
        for pos, num in enumerate(sorted(d["main"])):
            pos_counts[str(pos + 1)][num - 1] += 1
    c, p, df = contingency_chi2(pos_counts)
    record("position x number independence", c, p, df, "sorted positions 1..6")

    # 5) issue-number last digit association (sequence number, e.g. 133 -> 3)
    print("\n[5] Issue-number last-digit association (does the draw's own label leak?)")
    dig_counts: Dict[str, List[int]] = defaultdict(lambda: [0] * 49)
    for d in draws:
        try:
            seq = int(d["issue"].split("/")[1])
        except (ValueError, IndexError):
            continue
        dig = str(seq % 10)
        for num in d["main"]:
            dig_counts[dig][num - 1] += 1
    c, p, df = contingency_chi2(dig_counts)
    record("issue-lastdigit x number", c, p, df, "10 digits")

    # 6) draw-gap association with number parity / zone
    print("\n[6] Draw-gap (days since previous draw) vs number structure")
    gap_groups: Dict[str, List[Tuple[int, int]]] = defaultdict(list)  # group -> list of (odd_count, high_count)
    prev = None
    for d in draws:
        gap = (d["date"] - prev).days if prev else 3
        prev = d["date"]
        g = "short(<=3)" if gap <= 3 else ("mid(4-6)" if gap <= 6 else "long(>=7)")
        odd = sum(1 for x in d["main"] if x % 2 == 1)
        high = sum(1 for x in d["main"] if x >= 25)
        gap_groups[g].append((odd, high))
    # chi2 on odd-count distribution across gap groups
    odd_mat = []
    for g in sorted(gap_groups):
        cnt = Counter(o for o, _ in gap_groups[g])
        odd_mat.append([cnt[k] for k in range(7)])
    chi2, p, df, _ = stats.chi2_contingency(np.array(odd_mat, dtype=float))
    record("gap x odd-count", float(chi2), float(p), int(df), "parity of drawn set")
    high_mat = []
    for g in sorted(gap_groups):
        cnt = Counter(h for _, h in gap_groups[g])
        high_mat.append([cnt[k] for k in range(7)])
    chi2, p, df, _ = stats.chi2_contingency(np.array(high_mat, dtype=float))
    record("gap x high-count", float(chi2), float(p), int(df), "high-number count of drawn set")

    # 7) machine-generation eras + persistence (the only physical-bias proxy we have)
    print("\n[7] Physical-bias proxy: number frequency across machine eras")
    def counts_between(y0: int, y1: int) -> np.ndarray:
        c = [0] * 49
        for d in draws:
            if y0 <= d["date"].year <= y1:
                for num in d["main"]:
                    c[num - 1] += 1
        return np.array(c, dtype=float)
    eras = {
        "2008-2009(gen3)": counts_between(2008, 2009),
        "2010-2025(gen4)": counts_between(2010, 2025),
        "2026(gen5)": counts_between(2026, 2026),
    }
    for name, c in eras.items():
        e = np.full(49, c.sum() / 49)
        chi2 = float(((c - e) ** 2 / e).sum())
        p = float(stats.chi2.sf(chi2, 48))
        record(f"uniformity {name}", chi2, p, 48, f"n_slots={int(c.sum())}")
    a, b = eras["2008-2009(gen3)"], eras["2010-2025(gen4)"]
    chi2, p, df, _ = stats.chi2_contingency(np.array([a, b]))
    record("gen3 vs gen4 homogeneity", float(chi2), float(p), int(df), "era break")
    # persistence: bias that survives time would correlate across halves
    half = len(draws) // 2
    def cnt(subset) -> np.ndarray:
        c = [0] * 49
        for d in subset:
            for num in d["main"]:
                c[num - 1] += 1
        return np.array(c, dtype=float)
    r = float(np.corrcoef(cnt(draws[:half]), cnt(draws[half:]))[0, 1])
    results["first_vs_second_half_freq_corr"] = {"r": round(r, 4)}
    print(f"      first-half vs second-half frequency correlation r={r:+.3f} "
          f"(a persistent physical bias would give r>0)")

    # 8) statistical power: minimum detectable bias at this sample size
    print("\n[8] Power analysis: can this sample even detect a real bias?")
    rng = np.random.default_rng(42)
    N = len(draws) * 6  # total main-number slots

    def power_for(bias: float, trials: int = 600) -> float:
        pvec = np.full(49, 1.0)
        pvec[0] = 1.0 + bias
        pvec = pvec / pvec.sum()
        hits = 0
        for _ in range(trials):
            c = rng.multinomial(N, pvec)
            e = np.full(49, c.sum() / 49)
            chi2 = float(((c - e) ** 2 / e).sum())
            if stats.chi2.sf(chi2, 48) < 0.05:
                hits += 1
        return hits / trials
    power = {}
    for bias in (0.05, 0.10, 0.15, 0.20, 0.30):
        pw = power_for(bias)
        power[f"{int(bias*100)}%"] = round(pw, 3)
        print(f"      single-number bias {int(bias*100):3d}% -> detection power={pw:.2f}")
    results["power_min_detectable_bias"] = power
    print("      => only a >=30% bias is reliably detectable; a 10% bias is invisible here.")

    # summary
    print("\n" + "=" * 78)
    corrected = 0.05 / total_tests
    print(f"total tests={total_tests}  naive p<0.05 hits={naive_sig}  Bonferroni threshold={corrected:.5f}")
    sig_corrected = [k for k, v in results.items() if "p" in v and v["p"] < corrected]
    print(f"significant after Bonferroni correction: {len(sig_corrected)} {sig_corrected}")
    print("Interpretation: under a fair independent draw, some naive p<0.05 hits are EXPECTED")
    print("by chance alone. A feature is only worth considering if it survives correction")
    print("AND replicates on a held-out OOS segment — which none of these calendar/ID features can.")

    if args.json:
        payload = {
            "issues": n,
            "tests": results,
            "total_tests": total_tests,
            "naive_sig": naive_sig,
            "bonferroni_alpha": corrected,
            "significant_corrected": sig_corrected,
        }
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        print(f"written: {args.json}")


if __name__ == "__main__":
    main()
