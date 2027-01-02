#!/usr/bin/env python3
"""
TSG (Trend-Shrinkage Gate): marksix 号码趋势分析与样本外闸门原型。

设计原则：
1. 所有特征严格只用目标期之前的数据（无前视）。
2. 用经验贝叶斯把短期频率/动量/遗漏收缩到均匀先验 p0=6/49，抑制小样本过拟合。
3. 用精确超几何零假设 + 配对 z + Max-T 置换检验做样本外闸门；
   未通过闸门时明确输出 ABSTAIN（均匀展示 + 风险声明），不给出"中奖预测"。

依赖：numpy, scipy, duckdb
用法（在 WSL 项目环境内）：
    python3 marksix_trend_gate.py --db /home/mingjie/marksix/marksix/parquet_data
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass, asdict
from pathlib import Path

import numpy as np
from scipy import stats

P0 = 6.0 / 49.0                       # 单个号码在主号 6/49 中的边际概率
NULL_MEAN = 36.0 / 49.0               # 6 个主号的期望命中数 ≈ 0.7347
NULL_VAR = 6 * (6 / 49) * (1 - 6 / 49) * (49 - 6) / (49 - 1)  # = 0.5776


@dataclass
class Config:
    w_short: int = 20                 # 短期热度窗口（期）
    w_mid: int = 80                   # 中期热度窗口（期）
    prior_kappa: float = 50.0         # 等效先验期数（收缩强度）
    decay: float = 0.98               # 动量指数衰减
    weights: tuple = (0.45, 0.20, 0.15, 0.20)  # (短期频率, 中期频率, 遗漏回补, 动量)
    tilt_beta: float = 0.25           # 分数→概率偏移强度
    min_history: int = 100            # 最小回测历史期数
    n_folds: int = 3                  # 样本外分段数
    n_permutations: int = 400         # Max-T 置换次数
    alpha: float = 0.05               # 族错误率
    seed: int = 42


def load_draws(db_dir: str):
    import duckdb
    con = duckdb.connect()
    path = str(Path(db_dir) / "draws.parquet")
    df = con.execute(
        f"SELECT issue_no, draw_date, numbers_json, special_number FROM read_parquet('{path}') "
        "ORDER BY draw_date, issue_no"
    ).fetchdf()
    if df.empty:
        raise ValueError("draws.parquet 为空")
    rows = []
    bad = 0
    for r in df.itertuples(index=False):
        nums = json.loads(r.numbers_json)
        ok = (len(nums) == 6 and len(set(nums)) == 6
              and all(isinstance(x, int) and 1 <= x <= 49 for x in nums)
              and isinstance(r.special_number, int) and 1 <= r.special_number <= 49
              and r.special_number not in nums)
        if not ok:
            bad += 1
            continue
        rows.append((r.issue_no, r.draw_date, sorted(nums), r.special_number))
    if bad:
        raise ValueError(f"发现 {bad} 条非法开奖记录，请先修复数据")
    return rows


def build_matrix(rows):
    n = len(rows)
    A = np.zeros((n, 49), dtype=np.float64)
    S = np.zeros((n, 49), dtype=np.float64)
    for t, (_, _, main, special) in enumerate(rows):
        A[t, np.array(main) - 1] = 1.0
        S[t, special - 1] = 1.0
    return A, S


def zscore(x: np.ndarray) -> np.ndarray:
    sd = x.std()
    return (x - x.mean()) / (sd if sd > 1e-12 else 1.0)


def feature_scores(A: np.ndarray, t: int, cfg: Config) -> dict[str, np.ndarray]:
    """仅使用 [0, t) 的历史数据为目标期 t 计算特征。"""
    w1 = min(cfg.w_short, t)
    w2 = min(cfg.w_mid, t)
    c1 = A[t - w1:t].sum(axis=0)
    c2 = A[t - w2:t].sum(axis=0)
    # 经验贝叶斯后验均值：(c + kappa*p0)/(n + kappa)
    p_short = (c1 + cfg.prior_kappa * P0) / (w1 + cfg.prior_kappa)
    p_mid = (c2 + cfg.prior_kappa * P0) / (w2 + cfg.prior_kappa)
    # 遗漏（距上次出现的期数）：越长越大；归一化为相对平均间隔 (49/6 - 1)
    last = np.array([np.where(A[:t, i] > 0)[0][-1] if A[:t, i].any() else -1 for i in range(49)])
    omission = (t - 1 - last) / (49.0 / 6.0 - 1.0)
    # 指数衰减动量
    k = np.arange(1, w1 + 1, dtype=np.float64)
    decay_w = cfg.decay ** (k - 1)
    decay_w /= decay_w.sum()
    mom = decay_w @ A[t - w1:t]
    p_mom = (mom * w1 + cfg.prior_kappa * P0) / (w1 + cfg.prior_kappa)

    feats = {
        "short_freq": zscore(p_short),
        "mid_freq": zscore(p_mid),
        "omission": zscore(omission),
        "momentum": zscore(p_mom),
    }
    w = cfg.weights
    blended = (w[0] * feats["short_freq"] + w[1] * feats["mid_freq"]
               + w[2] * feats["omission"] + w[3] * feats["momentum"])
    feats["blended"] = zscore(blended)
    # 概率倾斜：q_i ∝ p0 * exp(beta * z_i)，保证 49 个边际概率之和 = 6
    tilt = np.clip(cfg.tilt_beta * feats["blended"], -0.8, 0.8)
    q = P0 * np.exp(tilt)
    q = q * (49 * P0 / q.sum())
    feats["posterior_prob"] = q
    # 后验标准差（二项近似，用于不确定性展示）
    feats["posterior_sd"] = np.sqrt(p_short * (1 - p_short) / (w1 + cfg.prior_kappa))
    return feats


def hit_means(A: np.ndarray, cfg: Config, pick_topk: int = 6) -> dict[str, np.ndarray]:
    """对每期 t 用 [0,t) 选号，返回各策略逐期命中数。"""
    n = A.shape[0]
    t0 = max(cfg.min_history, cfg.w_mid)
    strategies = ["short_freq", "mid_freq", "omission", "momentum", "blended", "uniform"]
    hits = {s: np.zeros(n - t0, dtype=np.float64) for s in strategies}
    for idx, t in enumerate(range(t0, n)):
        f = feature_scores(A, t, cfg)
        for s in strategies:
            score = f[s] if s != "uniform" else np.zeros(49)
            pick = np.argpartition(-score, pick_topk - 1)[:pick_topk]
            hits[s][idx] = A[t, pick].sum()
    return hits


def exact_z(x: np.ndarray) -> float:
    return float((x.mean() - NULL_MEAN) / math.sqrt(NULL_VAR / len(x)))


def run(db_dir: str, cfg: Config):
    rows = load_draws(db_dir)
    A, _ = build_matrix(rows)
    n = len(A)
    t0 = max(cfg.min_history, cfg.w_mid)
    hits = hit_means(A, cfg)
    m = len(hits["blended"])
    strat_names = list(hits.keys())
    z_obs = {s: exact_z(hits[s]) for s in strat_names}
    # Bonferroni 双侧门槛（K 个策略）
    z_gate = float(stats.norm.isf(cfg.alpha / (2 * len(strat_names))))

    # Max-T 置换检验：随机打乱各期顺序，破坏时间结构，重算 max|z|
    rng = np.random.default_rng(cfg.seed)
    max_t_null = np.empty(cfg.n_permutations)
    for b in range(cfg.n_permutations):
        perm = rng.permutation(m)
        max_t_null[b] = max(abs(exact_z(hits[s][perm])) for s in strat_names)
    p_fwer = float((max_t_null >= max(abs(z) for z in z_obs.values())).mean())

    # 三段样本外稳定性
    folds = np.array_split(np.arange(m), cfg.n_folds)
    fold_z = {s: [round(exact_z(hits[s][f]), 3) for f in folds] for s in strat_names}

    best = max(strat_names, key=lambda s: z_obs[s])
    active = (z_obs[best] >= z_gate and p_fwer < cfg.alpha
              and hits[best].mean() > NULL_MEAN
              and sum(1 for z in fold_z[best] if z > 0) >= 2)

    # 目标期（下一期）分数
    next_f = feature_scores(A, n, cfg)
    q = next_f["posterior_prob"]
    top6 = (np.argsort(-q)[:6] + 1).tolist()
    top10 = (np.argsort(-q)[:10] + 1).tolist()
    per_number = [
        {
            "number": i + 1,
            "posterior_prob": round(float(q[i]), 5),
            "baseline_prob": round(P0, 5),
            "excess_pct": round(float((q[i] / P0 - 1) * 100), 2),
            "score_z": round(float(next_f["blended"][i]), 3),
            "posterior_sd": round(float(next_f["posterior_sd"][i]), 5),
        }
        for i in range(49)
    ]
    return {
        "algorithm": "TSG (Trend-Shrinkage Gate) v1",
        "data": {"draws": n, "last_issue": rows[-1][0], "last_date": rows[-1][1],
                 "evaluated_oos_draws": m},
        "null_baseline": {"mean_hits": round(NULL_MEAN, 4), "sd_hits": round(math.sqrt(NULL_VAR), 4),
                          "hit_rate_6_pct": round(P0 * 100, 2), "special_hit_rate_pct": round(100 / 49, 2)},
        "config": asdict(cfg),
        "oos_metrics": {
            s: {"mean_hits": round(float(hits[s].mean()), 4),
                "hit_rate_pct": round(float(hits[s].mean() / 6 * 100), 2),
                "z_exact_hypergeom": round(z_obs[s], 3),
                "p_two_sided": round(float(2 * stats.norm.sf(abs(z_obs[s]))), 4),
                "fold_z": fold_z[s]}
            for s in strat_names
        },
        "gate": {"bonferroni_z_threshold": round(z_gate, 3), "max_t_fwer_p": round(p_fwer, 4),
                 "best_strategy": best, "decision": "ACTIVE" if active else "ABSTAIN"},
        "next_draw_display": {
            "status": "趋势描述（未通过样本外闸门，无证据优于等概率）" if not active else "样本外通过（仍需谨慎，不保证中奖）",
            "top6": top6, "top10": top10,
            "per_number": per_number,
        },
        "disclaimer": "六合彩为独立随机抽样，任何算法都不能提高中奖概率；本输出仅作统计趋势描述与公平性审计，不构成投注建议。",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/home/mingjie/marksix/marksix/parquet_data")
    ap.add_argument("--json", default=None)
    args = ap.parse_args()
    result = run(args.db, Config())
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.json:
        Path(args.json).write_text(text, encoding="utf-8")
    else:
        print(text)


if __name__ == "__main__":
    main()
