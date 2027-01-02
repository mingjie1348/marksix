"""marksix.diagnostics — generated from the former marksix_local.py monolith."""

from __future__ import annotations

import argparse
import base64
import csv
import io
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.request import Request, urlopen

from marksix_db import (
    DatabaseConnection,
    DEFAULT_DB_PATH,
    DuckDBAuditError,
    DuckDBDatabase,
    database_exists,
    audit_legacy_tables,
)

from marksix import constants as _m_constants

from marksix import strategies as _m_strategies


RANDOM_MAIN_RATE =6.0 /49.0 


RANDOM_MAIN_HITS =6.0 *RANDOM_MAIN_RATE 


RANDOM_SPECIAL_RATE =1.0 /49.0 


SIGNIFICANCE_Z_THRESHOLD =2.73 # Bonferroni-corrected for 8 strategies at alpha=0.05


def strategy_significance (conn :DatabaseConnection )->List [Dict [str ,object ]]:
    """Compare each reviewed strategy with the random-selection baseline.

    Uses the exact hypergeometric null variance (``NULL_HIT_VARIANCE``) so this
    table and the Monte Carlo diagnostics share one authoritative null. The
    legacy Bernoulli approximation is kept only as ``z_legacy`` in
    ``mc_null_diagnostics`` for comparison.
    """
    variance =NULL_HIT_VARIANCE 
    rows =conn .execute (
    """
        SELECT strategy, COUNT(*) AS c, AVG(hit_count) AS avg_hit
        FROM prediction_runs WHERE status='REVIEWED'
        GROUP BY strategy ORDER BY avg_hit DESC, strategy ASC
        """
    ).fetchall ()
    result :List [Dict [str ,object ]]=[]
    for row in rows :
        count =int (row ["c"])
        avg_hit =float (row ["avg_hit"]or 0.0 )
        se =math .sqrt (variance /count )if count else 0.0 
        z =(avg_hit -RANDOM_MAIN_HITS )/se if se else 0.0 
        if abs (z )>=SIGNIFICANCE_Z_THRESHOLD :
            verdict ="显著优于随机"if z >0 else "显著低于随机"
        elif abs (z )>=2.0 :
            verdict ="边缘（可能是噪声）"
        else :
            verdict ="与随机无异"
        result .append (
        {
        "strategy":str (row ["strategy"]),
        "count":count ,
        "avg_hit":avg_hit ,
        "excess":avg_hit -RANDOM_MAIN_HITS ,
        "z":z ,
        "verdict":verdict ,
        }
        )
    return result 


def special_rate_diagnostics (count :int ,special_rate :float )->Dict [str ,float ]:
    """P0-2: deviation and z of a reviewed special-hit rate against 1/49."""
    deviation =float (special_rate )-RANDOM_SPECIAL_RATE 
    se =(
    math .sqrt (RANDOM_SPECIAL_RATE *(1.0 -RANDOM_SPECIAL_RATE )/count )
    if count >0 
    else 0.0 
    )
    return {
    "baseline":RANDOM_SPECIAL_RATE ,
    "deviation":deviation ,
    "z":deviation /se if se >0 else 0.0 ,
    }


def constraint_coverage_stats (draws :Sequence [Sequence [int ]])->Dict [str ,object ]:
    """P1-2/P2: coverage of the pick constraints on historical winning numbers."""
    total =len (draws )
    parity_violations =0 
    zone_violations =0 
    sum_violations =0 
    covered =0 
    for numbers in draws :
        if not _m_strategies._odd_even_ok (numbers ):
            parity_violations +=1 
        if not _m_strategies._zone_limit_ok (numbers ):
            zone_violations +=1 
        if not (95 <=sum (numbers )<=205 ):
            sum_violations +=1 
        if _m_strategies._satisfies_constraints (numbers ):
            covered +=1 
    return {
    "total":total ,
    "covered":covered ,
    "coverage_rate":covered /total if total else 0.0 ,
    "parity_violations":parity_violations ,
    "zone_violations":zone_violations ,
    "sum_violations":sum_violations ,
    }


def summary_stats (conn :DatabaseConnection )->Dict [str ,object ]:
    """P0-3: baselines, 95% CI, corrected z and time-stratified z per strategy."""
    rows =conn .execute (
    """
        SELECT r.strategy, r.hit_count, r.hit_count_10, r.hit_count_14, r.hit_count_20,
               COALESCE(r.special_hit, 0) AS special_hit,
               SUBSTR(d.draw_date, 1, 4) AS year
        FROM prediction_runs r
        LEFT JOIN draws d ON d.issue_no = r.issue_no
        WHERE r.status = 'REVIEWED'
        """
    ).fetchall ()
    grouped :Dict [str ,List [sqlite3 .Row ]]={}
    for row in rows :
        grouped .setdefault (str (row ["strategy"]),[]).append (row )

    strategies :List [Dict [str ,object ]]=[]
    for strategy in sorted (grouped ):
        items =grouped [strategy ]
        n =len (items )
        avg_hit =sum (float (r ["hit_count"]or 0 )for r in items )/n 
        se =math .sqrt (NULL_HIT_VARIANCE /n )
        z =(avg_hit -RANDOM_MAIN_HITS )/se if se >0 else 0.0 
        ci_half =1.96 *se 
        special_rate =sum (float (r ["special_hit"]or 0 )for r in items )/n 
        special_diag =special_rate_diagnostics (n ,special_rate )
        pool_avgs ={
        size :sum (float (r [f"hit_count_{size }"]or 0 )for r in items )/n 
        for size in (10 ,14 ,20 )
        }
        period_z :Dict [str ,Optional [float ]]={}
        for start_year ,end_year ,label in PERIOD_STRATA :
            subset =[
            r for r in items 
            if r ["year"]and start_year <=int (str (r ["year"]))<=end_year 
            ]
            if not subset :
                period_z [label ]=None 
                continue 
            period_avg =sum (float (r ["hit_count"]or 0 )for r in subset )/len (subset )
            period_se =math .sqrt (NULL_HIT_VARIANCE /len (subset ))
            period_z [label ]=(period_avg -RANDOM_MAIN_HITS )/period_se if period_se >0 else 0.0 
        strategies .append (
        {
        "strategy":strategy ,
        "count":n ,
        "avg_hit":avg_hit ,
        "ci95_low":avg_hit -ci_half ,
        "ci95_high":avg_hit +ci_half ,
        "excess":avg_hit -RANDOM_MAIN_HITS ,
        "z":z ,
        "significant":abs (z )>=SIGNIFICANCE_Z_THRESHOLD ,
        "prize_3plus_rate":sum (1 for r in items if int (r ["hit_count"]or 0 )>=3 )/n ,
        "pool_avg_hits":pool_avgs ,
        "special_rate":special_rate ,
        "special_deviation":special_diag ["deviation"],
        "special_z":special_diag ["z"],
        "period_z":period_z ,
        }
        )
    return {
    "baselines":{
    "avg_hits":RANDOM_MAIN_HITS ,
    "hit_variance":NULL_HIT_VARIANCE ,
    "prize_3plus":PRIZE3_BASELINE ,
    "pool_hits":dict (POOL_BASELINE_HITS ),
    "special_rate":RANDOM_SPECIAL_RATE ,
    "bonferroni_z":SIGNIFICANCE_Z_THRESHOLD ,
    "strategy_count":len (_m_constants.STRATEGY_IDS ),
    },
    "strategies":strategies ,
    }


LEGACY_HIT_VARIANCE =6.0 *RANDOM_MAIN_RATE *(1.0 -RANDOM_MAIN_RATE )


NULL_HIT_VARIANCE =LEGACY_HIT_VARIANCE *(43.0 /48.0 )


PRIZE3_BASELINE =sum (math .comb (6 ,k )*math .comb (43 ,6 -k )for k in range (3 ,7 ))/math .comb (49 ,6 )


POOL_BASELINE_HITS ={size :size *RANDOM_MAIN_RATE for size in (6 ,10 ,14 ,20 )}


PERIOD_STRATA =((2020 ,2022 ,"2020-22"),(2023 ,2024 ,"2023-24"),(2025 ,2026 ,"2025-26"))


MC_DEFAULT_RUNS =10_000 


MC_DEFAULT_SEED =42 


MC_CHUNK_SEASONS =200 


def _normal_one_sided_p (z :float )->float :
    return 0.5 *math .erfc (z /math .sqrt (2.0 ))


def _normal_two_sided_p (z :float )->float :
    return math .erfc (abs (z )/math .sqrt (2.0 ))


def mc_null_diagnostics (
conn :DatabaseConnection ,
*,
runs :int =MC_DEFAULT_RUNS ,
seed :int =MC_DEFAULT_SEED ,
)->Dict [str ,object ]:
    """Monte Carlo diagnostics under the exact 6/49 hypergeometric null.

    Every fixed 6-number pool has the same null hit distribution,
    Hypergeometric(N=49, K=6, n=6), so one exact-null simulation can serve all
    strategies. Each MC replicate draws one independent null season per strategy
    and returns empirical one-/two-sided p-values, max-T family-wise error rate
    (FWER) p-values with an empirical 95% max-|z| threshold, and Holm-Bonferroni
    adjusted one-sided p-values.

    Uses numpy for exact hypergeometric sampling; falls back to analytic normal
    tails with a Bonferroni threshold when numpy is unavailable.
    """
    rows =conn .execute (
    """
        SELECT strategy, COUNT(*) AS c, AVG(hit_count) AS avg_hit
        FROM prediction_runs
        WHERE status='REVIEWED' AND hit_count IS NOT NULL
        GROUP BY strategy ORDER BY avg_hit DESC, strategy ASC
        """
    ).fetchall ()
    if not rows :
        return {"strategies":[],"runs":max (100 ,int (runs )),"seed":int (seed )}

    runs =max (100 ,int (runs ))
    strategies =[str (r ["strategy"])for r in rows ]
    counts =[max (1 ,int (r ["c"]))for r in rows ]
    avgs =[float (r ["avg_hit"]or 0.0 )for r in rows ]
    z_exact =[
    (avg -RANDOM_MAIN_HITS )/math .sqrt (NULL_HIT_VARIANCE /count )
    for avg ,count in zip (avgs ,counts )
    ]
    z_legacy =[
    (avg -RANDOM_MAIN_HITS )/math .sqrt (LEGACY_HIT_VARIANCE /count )
    for avg ,count in zip (avgs ,counts )
    ]
    s_count =len (strategies )
    alpha =0.05 

    try :
        import numpy as np 
    except ImportError :
        np =None 

    if np is None :
        p_one =[_normal_one_sided_p (z )for z in z_exact ]
        p_two =[_normal_two_sided_p (z )for z in z_exact ]
        p_fwer =[min (1.0 ,s_count *p )for p in p_two ]
        fwer_threshold =SIGNIFICANCE_Z_THRESHOLD 
        engine ="analytic"
    else :
        rng =np .random .default_rng (seed )
        null_z =np .empty ((runs ,s_count ),dtype =np .float64 )
        by_count :Dict [int ,List [int ]]={}
        for idx ,count in enumerate (counts ):
            by_count .setdefault (count ,[]).append (idx )
        for count ,idxs in by_count .items ():
            se =math .sqrt (NULL_HIT_VARIANCE /count )
            total =runs *len (idxs )
            simulated =np .empty (total ,dtype =np .float64 )
            produced =0 
            while produced <total :
                chunk =min (MC_CHUNK_SEASONS ,total -produced )
                hits =rng .hypergeometric (6 ,43 ,6 ,size =(chunk ,count ))
                simulated [produced :produced +chunk ]=(
                hits .sum (axis =1 ,dtype =np .int32 )/count -RANDOM_MAIN_HITS 
                )/se 
                produced +=chunk 
            for slot ,idx in enumerate (idxs ):
                null_z [:,idx ]=simulated [slot ::len (idxs )]
        z_arr =np .asarray (z_exact ,dtype =np .float64 )
        p_one =[
        float ((1 +np .count_nonzero (null_z [:,i ]>=z_arr [i ]))/(runs +1 ))
        for i in range (s_count )
        ]
        p_two =[
        float ((1 +np .count_nonzero (np .abs (null_z [:,i ])>=abs (z_arr [i ])))/(runs +1 ))
        for i in range (s_count )
        ]
        max_abs_z =np .abs (null_z ).max (axis =1 )
        p_fwer =[
        float ((1 +np .count_nonzero (max_abs_z >=abs (z_exact [i ])))/(runs +1 ))
        for i in range (s_count )
        ]
        fwer_threshold =float (np .quantile (max_abs_z ,1.0 -alpha ))
        engine ="numpy"

    order =sorted (range (s_count ),key =lambda i :p_one [i ])
    p_holm =[0.0 ]*s_count 
    running_max =0.0 
    for rank ,idx in enumerate (order ):
        running_max =max (running_max ,min (1.0 ,(s_count -rank )*p_one [idx ]))
        p_holm [idx ]=running_max 

    items :List [Dict [str ,object ]]=[]
    for i ,strategy in enumerate (strategies ):
        if p_fwer [i ]<alpha and z_exact [i ]>0 :
            verdict ="显著优于随机 (MC-FWER)"
        elif p_fwer [i ]<alpha and z_exact [i ]<0 :
            verdict ="显著低于随机 (MC-FWER)"
        elif p_holm [i ]<alpha and z_exact [i ]>0 :
            verdict ="显著优于随机 (Holm)"
        else :
            verdict ="与随机无异"
        items .append (
        {
        "strategy":strategy ,
        "label":_m_constants.STRATEGY_LABELS .get (strategy ,strategy ),
        "count":counts [i ],
        "avg_hit":avgs [i ],
        "excess":avgs [i ]-RANDOM_MAIN_HITS ,
        "z_exact":z_exact [i ],
        "z_legacy":z_legacy [i ],
        "p_one_sided":p_one [i ],
        "p_two_sided":p_two [i ],
        "p_fwer":p_fwer [i ],
        "p_holm":p_holm [i ],
        "verdict":verdict ,
        }
        )
    return {
    "engine":engine ,
    "runs":int (runs ),
    "seed":int (seed ),
    "alpha":alpha ,
    "null_mean":RANDOM_MAIN_HITS ,
    "null_variance":NULL_HIT_VARIANCE ,
    "legacy_variance":LEGACY_HIT_VARIANCE ,
    "z_inflation":math .sqrt (LEGACY_HIT_VARIANCE /NULL_HIT_VARIANCE ),
    "fwer_z_threshold":fwer_threshold ,
    "bonferroni_z_threshold":SIGNIFICANCE_Z_THRESHOLD ,
    "strategies":items ,
    }


def print_mc_diagnostics (report :Dict [str ,object ])->None :
    items =report .get ("strategies")or []
    print ("\n精确零假设蒙特卡洛诊断 (6/49 超几何, 非 Bernoulli 近似):")
    if not items :
        print ("  (暂无复盘)")
        return 
    print (
    f"  零假设均值={float (report ['null_mean']):.4f} "
    f"| 精确方差={float (report ['null_variance']):.4f} "
    f"| 旧近似方差={float (report ['legacy_variance']):.4f} "
    f"| z 修正系数={float (report ['z_inflation']):.4f}"
    )
    print (
    f"  引擎={report ['engine']} 抽样={report ['runs']} 次 seed={report ['seed']} "
    f"| alpha={float (report ['alpha']):.2f} "
    f"| Max-T 经验门槛 |z|>={float (report ['fwer_z_threshold']):.2f} "
    f"(Bonferroni {float (report ['bonferroni_z_threshold']):.2f})"
    )
    for item in items :
        print (
        f"  - {item ['label']}: 次数={item ['count']} 平均命中={float (item ['avg_hit']):.3f} "
        f"超额={float (item ['excess']):+.3f} "
        f"z_精确={float (item ['z_exact']):+.2f} (旧={float (item ['z_legacy']):+.2f}) "
        f"p_单侧={float (item ['p_one_sided']):.4f} "
        f"p_FWER={float (item ['p_fwer']):.4f} "
        f"p_Holm={float (item ['p_holm']):.4f} {item ['verdict']}"
        )


POOL_SIZES =(6 ,10 ,14 ,20 )


DEFAULT_TICKET_STAKE_HKD =10.0 


DEFAULT_JACKPOT_HKD =8_000_000.0 


DEFAULT_SEASON_DRAWS =260 


PRIZE_DIVIDENDS_HKD ={
(5 ,1 ):100_000.0 ,
(5 ,0 ):20_000.0 ,
(4 ,1 ):9_600.0 ,
(4 ,0 ):640.0 ,
(3 ,1 ):320.0 ,
(3 ,0 ):40.0 ,
}


def _pool_null_moments (pool_size :int )->Tuple [float ,float ]:
    """Exact mean/variance of main hits for a fixed k-number pool in one 6/49 draw."""
    p =float (pool_size )/49.0 
    return 6.0 *p ,6.0 *p *(1.0 -p )*(43.0 /48.0 )


def _prize_for_hits (main_hits :int ,special_hit :bool ,jackpot :float )->float :
    if main_hits >=6 :
        return float (jackpot )
    return PRIZE_DIVIDENDS_HKD .get ((main_hits ,1 if special_hit else 0 ),0.0 )


def _exact_prize_moments (jackpot :float )->Tuple [float ,float ]:
    """Exact per-ticket payout mean and variance under the 6/49 + 1 null."""
    denom =math .comb (49 ,6 )
    mean =0.0 
    second =0.0 
    for main_hits in range (7 ):
        for special_in_mains in range (2 ):
            rest =6 -main_hits -special_in_mains 
            if rest <0 or rest >42 :
                continue 
            p_main =math .comb (6 ,main_hits )*math .comb (1 ,special_in_mains )*math .comb (42 ,rest )/denom 
            for special_hit in (0 ,1 ):
                if special_in_mains :
                    p_special =1.0 if special_hit ==0 else 0.0 
                else :
                    p_special =1.0 /43.0 if special_hit else 42.0 /43.0 
                p =p_main *p_special 
                if p <=0.0 :
                    continue 
                payout =_prize_for_hits (main_hits ,bool (special_hit ),jackpot )
                mean +=p *payout 
                second +=p *payout *payout 
    return mean ,max (0.0 ,second -mean *mean )


def _pool_tail_probability (pool_size :int ,threshold :int )->float :
    return sum (
    math .comb (pool_size ,j )*math .comb (49 -pool_size ,6 -j )/math .comb (49 ,6 )
    for j in range (threshold ,7 )
    if 0 <=6 -j <=49 -pool_size 
    )


def mc_pool_diagnostics (
conn :DatabaseConnection ,
*,
runs :int =MC_DEFAULT_RUNS ,
seed :int =MC_DEFAULT_SEED ,
)->Dict [str ,object ]:
    """Monte Carlo + exact hypergeometric diagnostics for 6/10/14/20 candidate pools.

    For a fixed k-number pool, covered main hits follow Hypergeometric(49, k, 6).
    Compares observed coverage (mean, P(>=1/2/3), special hit rate) against both
    the exact null and per-draw MC sampling, and reports exact season-mean z.
    """
    rows =conn .execute (
    """
        SELECT hit_count, hit_count_10, hit_count_14, hit_count_20, special_hit
        FROM prediction_runs
        WHERE status='REVIEWED' AND hit_count IS NOT NULL
          AND hit_count_10 IS NOT NULL AND hit_count_14 IS NOT NULL
          AND hit_count_20 IS NOT NULL
        """
    ).fetchall ()
    runs =max (100 ,int (runs ))
    if not rows :
        return {"strategies":[],"pools":[],"runs":runs ,"seed":int (seed )}

    try :
        import numpy as np 
    except ImportError :
        np =None 

    n_obs =len (rows )
    rng =np .random .default_rng (seed )if np is not None else None 
    special_obs =sum (int (r ["special_hit"]or 0 )for r in rows )/n_obs 
    special_se =math .sqrt ((1.0 /49.0 )*(48.0 /49.0 )/n_obs )
    special_z =(special_obs -1.0 /49.0 )/special_se 

    pools :List [Dict [str ,object ]]=[]
    for k in POOL_SIZES :
        col ="hit_count"if k ==6 else f"hit_count_{k }"
        values =[int (r [col ])for r in rows ]
        obs_mean =sum (values )/n_obs 
        null_mean ,null_var =_pool_null_moments (k )
        se =math .sqrt (null_var /n_obs )
        z =(obs_mean -null_mean )/se 
        tails_obs =[sum (1 for v in values if v >=t )/n_obs for t in (1 ,2 ,3 )]
        tails_exact =[_pool_tail_probability (k ,t )for t in (1 ,2 ,3 )]
        pmf_exact =[
        math .comb (k ,j )*math .comb (49 -k ,6 -j )/math .comb (49 ,6 )
        for j in range (7 )
        if 6 -j <=49 -k 
        ]
        if rng is None :
            mc_mean =null_mean 
            mc_sd =math .sqrt (null_var )
            mc_tails =tails_exact 
            engine ="analytic"
        else :
            draws =rng .hypergeometric (k ,49 -k ,6 ,size =runs )
            mc_mean =float (draws .mean ())
            mc_sd =float (draws .std ())
            mc_tails =[float ((draws >=t ).mean ())for t in (1 ,2 ,3 )]
            engine ="numpy"
        pools .append (
        {
        "pool_size":k ,
        "count":n_obs ,
        "obs_mean":obs_mean ,
        "null_mean":null_mean ,
        "null_var":null_var ,
        "mc_mean":mc_mean ,
        "mc_sd":mc_sd ,
        "z":z ,
        "p_one_sided":_normal_one_sided_p (z ),
        "tails_obs":tails_obs ,
        "tails_exact":tails_exact ,
        "tails_mc":mc_tails ,
        "pmf_exact":pmf_exact ,
        "verdict":"显著偏离随机"if abs (z )>=SIGNIFICANCE_Z_THRESHOLD else "与随机无异",
        }
        )
    return {
    "engine":engine ,
    "runs":runs ,
    "seed":int (seed ),
    "count":n_obs ,
    "pools":pools ,
    "special":{
    "obs_rate":special_obs ,
    "null_rate":1.0 /49.0 ,
    "z":special_z ,
    "p_one_sided":_normal_one_sided_p (special_z ),
    },
    }


def print_mc_pool_diagnostics (report :Dict [str ,object ])->None :
    pools =report .get ("pools")or []
    print ("\n候选池覆盖 MC 诊断 (精确超几何零假设):")
    if not pools :
        print ("  (暂无复盘)")
        return 
    print (
    f"  复盘期数={report ['count']} 引擎={report ['engine']} "
    f"每档 MC 抽样={report ['runs']} 次 seed={report ['seed']}"
    )
    for pool in pools :
        obs_tails =pool ["tails_obs"]
        exact_tails =pool ["tails_exact"]
        print (
        f"  - {pool ['pool_size']} 码池: 实测覆盖={float (pool ['obs_mean']):.4f} "
        f"精确期望={float (pool ['null_mean']):.4f} (MC={float (pool ['mc_mean']):.4f}) "
        f"z={float (pool ['z']):+.2f} p_单侧={float (pool ['p_one_sided']):.4f} "
        f"| >=1/2/3 实测={obs_tails [0 ]*100 :.2f}%/{obs_tails [1 ]*100 :.2f}%/{obs_tails [2 ]*100 :.2f}% "
        f"精确={exact_tails [0 ]*100 :.2f}%/{exact_tails [1 ]*100 :.2f}%/{exact_tails [2 ]*100 :.2f}% "
        f"{pool ['verdict']}"
        )
    sp =report ["special"]
    print (
    f"  - 特别号: 实测命中率={float (sp ['obs_rate'])*100 :.2f}% "
    f"精确期望={float (sp ['null_rate'])*100 :.2f}% "
    f"z={float (sp ['z']):+.2f} p_单侧={float (sp ['p_one_sided']):.4f}"
    )


def _replay_ticket_payouts (
conn :DatabaseConnection ,
*,
strategy :Optional [str ]=None ,
jackpot :float =DEFAULT_JACKPOT_HKD ,
)->Dict [str ,object ]:
    """Replay actual 6+1 picks against actual draws through the prize table."""
    total =0.0 
    draws =0 
    prizes =0 
    if strategy :
        label =_m_constants.STRATEGY_LABELS .get (strategy ,strategy )
        run_rows =conn .execute (
        """
            SELECT r.id, d.numbers_json, d.special_number
            FROM prediction_runs r
            JOIN draws d ON d.issue_no = r.issue_no
            WHERE r.status='REVIEWED' AND r.strategy=? AND r.hit_count IS NOT NULL
              AND d.numbers_json IS NOT NULL AND d.special_number IS NOT NULL
            ORDER BY r.id
            """,
        (strategy ,),
        ).fetchall ()
        pick_rows =conn .execute (
        """
            SELECT p.run_id, p.pick_type, p.number
            FROM prediction_picks p
            JOIN prediction_runs r ON r.id = p.run_id
            WHERE r.status='REVIEWED' AND r.strategy=? AND r.hit_count IS NOT NULL
            """,
        (strategy ,),
        ).fetchall ()
        picks_by_run :Dict [int ,Dict [str ,object ]]={}
        for p in pick_rows :
            item =picks_by_run .setdefault (int (p ["run_id"]),{"main":set (),"special":None })
            if p ["pick_type"]=="SPECIAL":
                item ["special"]=int (p ["number"])
            else :
                item ["main"].add (int (p ["number"]))
        for r in run_rows :
            item =picks_by_run .get (int (r ["id"]))
            if not item or len (item ["main"])!=6 or item ["special"]is None :
                continue 
            winning =set (json .loads (str (r ["numbers_json"])))
            main_hits =len (item ["main"]&winning )
            total +=_prize_for_hits (main_hits ,item ["special"]==int (r ["special_number"]),jackpot )
            if main_hits >=3 :
                prizes +=1 
            draws +=1 
    else :
        rows =conn .execute (
        "SELECT numbers_json, special_number FROM draws ORDER BY issue_no"
        ).fetchall ()
        label ="固定参照票 (主号 1-6, 特别号 7)"
        ticket_main =set (range (1 ,7 ))
        ticket_special =7 
        for r in rows :
            winning =set (json .loads (str (r ["numbers_json"])))
            main_hits =len (ticket_main &winning )
            total +=_prize_for_hits (main_hits ,ticket_special ==int (r ["special_number"]),jackpot )
            if main_hits >=3 :
                prizes +=1 
            draws +=1 
    return {"label":label ,"draws":draws ,"payout":total ,"prizes":prizes }


def mc_bankroll_diagnostics (
conn :DatabaseConnection ,
*,
runs :int =MC_DEFAULT_RUNS ,
seed :int =MC_DEFAULT_SEED ,
season_draws :int =DEFAULT_SEASON_DRAWS ,
jackpot :float =DEFAULT_JACKPOT_HKD ,
stake :float =DEFAULT_TICKET_STAKE_HKD ,
strategy :Optional [str ]=None ,
)->Dict [str ,object ]:
    """Monte Carlo bankroll variance diagnostics for one straight 6+1 ticket.

    Simulates independent seasons of `season_draws` draws from the exact 6/49+1
    null, using a multivariate hypergeometric draw for (6 ticket mains, 1 ticket
    special, 42 others) plus the exact 1/43 special-ball condition. Reports ROI
    distribution, loss probability, and a historical replay for comparison.
    Fixed 4th-7th dividends + configurable illustrative jackpot are used;
    parimutuel rollover is not modelled.
    """
    runs =max (100 ,int (runs ))
    season_draws =max (1 ,int (season_draws ))
    stake =float (stake )
    jackpot =float (jackpot )
    mean_payout ,var_payout =_exact_prize_moments (jackpot )
    reg_mean ,reg_var =_exact_prize_moments (0.0 )
    jackpot_mean =mean_payout -reg_mean 
    jackpot_var =max (0.0 ,var_payout -reg_var )
    jackpot_share =jackpot_var /var_payout if var_payout >0 else 0.0 
    roi_mean =mean_payout /stake -1.0 
    roi_sd =math .sqrt (var_payout /season_draws )/stake 
    reg_roi_mean =reg_mean /stake -1.0 
    reg_roi_sd =math .sqrt (reg_var /season_draws )/stake 
    first_prize_prob =1.0 /math .comb (49 ,6 )
    replay =_replay_ticket_payouts (conn ,strategy =strategy ,jackpot =jackpot )

    try :
        import numpy as np 
    except ImportError :
        np =None 

    if np is None :
        return {
        "engine":"analytic",
        "runs":runs ,
        "seed":int (seed ),
        "season_draws":season_draws ,
        "stake":stake ,
        "jackpot":jackpot ,
        "exact_mean_payout":mean_payout ,
        "exact_sd_payout":math .sqrt (var_payout ),
        "roi_mean":roi_mean ,
        "roi_sd":roi_sd ,
        "reg_roi_mean":reg_roi_mean ,
        "reg_roi_sd":reg_roi_sd ,
        "jackpot_mean":jackpot_mean ,
        "jackpot_var_share":jackpot_share ,
        "first_prize_prob":first_prize_prob ,
        "loss_prob":_normal_one_sided_p (-reg_roi_mean /reg_roi_sd )if reg_roi_sd >0 else 0.0 ,
        "mc_roi_mean":reg_roi_mean ,
        "mc_roi_sd":reg_roi_sd ,
        "roi_p05":reg_roi_mean -1.64485 *reg_roi_sd ,
        "roi_p50":reg_roi_mean ,
        "roi_p95":reg_roi_mean +1.64485 *reg_roi_sd ,
        "roi_max":0.0 ,
        "prize_hit_rate":0.0 ,
        "replay":replay ,
        }

    rng =np .random .default_rng (seed )
    # Stratified MC: simulate regular tiers (2-7) directly; treat the ultra-rare
    # 1st prize analytically to avoid heavy-tail sampling noise dominating ROI.
    grid =np .array (
    [[_prize_for_hits (m ,bool (s ),0.0 )for s in (0 ,1 )]for m in range (7 )],
    dtype =np .float64 ,
    )
    chunk_size =max (1 ,min (200 ,520_000 //season_draws ))
    season_rois =np .empty (runs ,dtype =np .float64 )
    prize_draws =0 
    total_draws =0 
    produced =0 
    while produced <runs :
        chunk =min (chunk_size ,runs -produced )
        counts =rng .multivariate_hypergeometric ([6 ,1 ,42 ],6 ,size =(chunk ,season_draws ))
        main_hits =counts [...,0 ]
        special_in_mains =counts [...,1 ]
        special_hit =(special_in_mains ==0 )&(rng .random ((chunk ,season_draws ))<1.0 /43.0 )
        payout =grid [main_hits ,special_hit .astype (np .int8 )]
        prize_draws +=int (np .count_nonzero (payout >0 ))
        total_draws +=chunk *season_draws 
        season_rois [produced :produced +chunk ]=(
        payout .sum (axis =1 )-stake *season_draws 
        )/(stake *season_draws )
        produced +=chunk 

    replay_result :Dict [str ,object ]=dict (replay )
    if replay ["draws"]>0 :
        replay_roi =(replay ["payout"]-stake *replay ["draws"])/(stake *replay ["draws"])
        replay_z =(replay_roi -reg_roi_mean )/(math .sqrt (reg_var /replay ["draws"])/stake )
        replay_runs =min (runs ,2_000 )
        replay_seasons =np .empty (replay_runs ,dtype =np .float64 )
        replay_chunk =max (1 ,min (200 ,520_000 //replay ["draws"]))
        produced =0 
        while produced <replay_runs :
            chunk =min (replay_chunk ,replay_runs -produced )
            counts =rng .multivariate_hypergeometric ([6 ,1 ,42 ],6 ,size =(chunk ,replay ["draws"]))
            special_hit =(counts [...,1 ]==0 )&(rng .random ((chunk ,replay ["draws"]))<1.0 /43.0 )
            payout =grid [counts [...,0 ],special_hit .astype (np .int8 )]
            replay_seasons [produced :produced +chunk ]=(
            payout .sum (axis =1 )-stake *replay ["draws"]
            )/(stake *replay ["draws"])
            produced +=chunk 
        replay_result .update (
        {
        "roi":replay_roi ,
        "z":replay_z ,
        "p_one_sided":float ((1 +np .count_nonzero (replay_seasons >=replay_roi ))/(replay_runs +1 )),
        "mc_runs":replay_runs ,
        }
        )
    return {
    "engine":"numpy",
    "runs":runs ,
    "seed":int (seed ),
    "season_draws":season_draws ,
    "stake":stake ,
    "jackpot":jackpot ,
    "exact_mean_payout":mean_payout ,
    "exact_sd_payout":math .sqrt (var_payout ),
    "roi_mean":roi_mean ,
    "roi_sd":roi_sd ,
    "reg_roi_mean":reg_roi_mean ,
    "reg_roi_sd":reg_roi_sd ,
    "jackpot_mean":jackpot_mean ,
    "jackpot_var_share":jackpot_share ,
    "first_prize_prob":first_prize_prob ,
    "mc_roi_mean":float (season_rois .mean ()),
    "mc_roi_sd":float (season_rois .std ()),
    "loss_prob":float ((season_rois <0 ).mean ()),
    "roi_p05":float (np .quantile (season_rois ,0.05 )),
    "roi_p50":float (np .quantile (season_rois ,0.50 )),
    "roi_p95":float (np .quantile (season_rois ,0.95 )),
    "roi_max":float (season_rois .max ()),
    "prize_hit_rate":prize_draws /total_draws ,
    "replay":replay_result ,
    }


def print_mc_bankroll_diagnostics (report :Dict [str ,object ])->None :
    print ("\n单注资金方差 MC 诊断 (HK$10 单式 6+1, 固定派彩参考):")
    print (
    f"  每季={report ['season_draws']} 期 抽样={report ['runs']} 次 seed={report ['seed']} "
    f"引擎={report ['engine']} | 头奖参考=HK${float (report ['jackpot']):,.0f} "
    f"(四至七奖固定 9600/640/320/40; 不含多宝累积)"
    )
    print (
    f"  精确全奖级: 单注期望派彩=HK${float (report ['exact_mean_payout']):.4f} "
    f"标准差=HK${float (report ['exact_sd_payout']):.2f} "
    f"| 理论 ROI={float (report ['roi_mean'])*100 :.2f}% "
    f"季节 ROI 标准差={float (report ['roi_sd'])*100 :.2f}%"
    )
    print (
    f"  头奖分层 (精确): 期望贡献=HK${float (report ['jackpot_mean']):.4f}/注 "
    f"占单注方差={float (report ['jackpot_var_share'])*100 :.2f}% "
    f"| 头奖概率=1/{1.0 /float (report ['first_prize_prob']):,.0f} "
    f"每季期望中头奖={float (report ['season_draws'])*float (report ['first_prize_prob']):.5f} 次"
    )
    print (
    f"  常规奖级 (2-7奖) MC: 理论 ROI={float (report ['reg_roi_mean'])*100 :.2f}% "
    f"标准差={float (report ['reg_roi_sd'])*100 :.2f}% "
    f"| MC 均值={float (report ['mc_roi_mean'])*100 :.2f}% "
    f"标准差={float (report ['mc_roi_sd'])*100 :.2f}%"
    )
    print (
    f"  MC 分位 P5/P50/P95={float (report ['roi_p05'])*100 :.1f}%/"
    f"{float (report ['roi_p50'])*100 :.1f}%/{float (report ['roi_p95'])*100 :.1f}% "
    f"最大={float (report ['roi_max'])*100 :.1f}% "
    f"| 亏损概率={float (report ['loss_prob'])*100 :.2f}% "
    f"中奖注占比={float (report ['prize_hit_rate'])*100 :.2f}%"
    )
    replay =report .get ("replay")or {}
    if replay .get ("draws"):
        line =(
        f"  历史回放 [{replay ['label']}]: {replay ['draws']} 期 "
        f"总派彩=HK${float (replay ['payout']):,.0f} "
        f"中奖={replay ['prizes']} 次"
        )
        if "roi"in replay :
            line +=(
            f" | ROI={float (replay ['roi'])*100 :.2f}% "
            f"z={float (replay ['z']):+.2f} "
            f"p_单侧={float (replay ['p_one_sided']):.4f}"
            )
        print (line )


BAYES_DEFAULT_PRIOR_ALPHA =1.0 


BAYES_DEFAULT_PRIOR_SD =0.02 # prior SD of excess main hits per draw, in counts


BAYES_DEFAULT_RISK_AVERSION =1e-5 # CARA gamma per HKD


def _logistic (log_odds :float )->float :
    """Numerically stable expit, avoiding overflow for large negative log BF."""
    if log_odds >=0.0 :
        return 1.0 /(1.0 +math .exp (-log_odds ))
    e =math .exp (log_odds )
    return e /(1.0 +e )


def _dirichlet_multinomial_log_bf (counts :Sequence [int ],alpha :float )->Dict [str ,object ]:
    """Log Bayes factor for a biased 49-number Dirichlet model vs uniform.

    Under the biased model p ~ Dirichlet(alpha, ..., alpha), each of the N balls
    is drawn independently from p (Dirichlet-multinomial marginal likelihood);
    under the uniform model p_i = 1/49. The combinatorial factor (6!)^T of
    unordered main-6 draws cancels in the ratio, as does 1 for the special draw.
    """
    alpha =float (alpha )
    if alpha <=0.0 :
        raise ValueError ("alpha must be positive")
    categories =49 
    total =sum (counts )
    if total <=0 :
        return {
        "alpha":alpha ,
        "total":0 ,
        "log_bf":0.0 ,
        "posterior_prob_biased":0.5 ,
        "posterior_probs":[1.0 /categories ]*categories ,
        "top_number":1 ,
        "top_posterior_prob":1.0 /categories ,
        "bottom_number":1 ,
        "bottom_posterior_prob":1.0 /categories ,
        }
    log_ml_biased =(
    math .lgamma (categories *alpha )
    -math .lgamma (categories *alpha +total )
    +sum (math .lgamma (alpha +n )-math .lgamma (alpha )for n in counts )
    )
    log_ml_uniform =-total *math .log (categories )
    log_bf =log_ml_biased -log_ml_uniform 
    denom =categories *alpha +total 
    posterior =[(alpha +n )/denom for n in counts ]
    top =max (range (categories ),key =lambda i :posterior [i ])
    bottom =min (range (categories ),key =lambda i :posterior [i ])
    return {
    "alpha":alpha ,
    "total":total ,
    "log_ml_biased":log_ml_biased ,
    "log_ml_uniform":log_ml_uniform ,
    "log_bf":log_bf ,
    "posterior_prob_biased":_logistic (log_bf ),
    "posterior_probs":posterior ,
    "top_number":top +1 ,
    "top_posterior_prob":posterior [top ],
    "bottom_number":bottom +1 ,
    "bottom_posterior_prob":posterior [bottom ],
    }


def bayes_uniformity_diagnostics (
conn :DatabaseConnection ,
*,
alpha :float =BAYES_DEFAULT_PRIOR_ALPHA ,
)->Dict [str ,object ]:
    """Compare 'some numbers are biased' against 'all 49 numbers uniform'."""
    rows =conn .execute ("SELECT numbers_json, special_number FROM draws").fetchall ()
    main_counts =[0 ]*49 
    special_counts =[0 ]*49 
    for row in rows :
        for num in json .loads (row ["numbers_json"]):
            main_counts [num -1 ]+=1 
        special_counts [int (row ["special_number"])-1 ]+=1 
    main =_dirichlet_multinomial_log_bf (main_counts ,alpha )
    special =_dirichlet_multinomial_log_bf (special_counts ,alpha )
    return {
    "alpha":float (alpha ),
    "draws":len (rows ),
    "main":main ,
    "special":special ,
    "verdict":"与均匀假设一致"if main ["log_bf"]<0 and special ["log_bf"]<0 else "存在有偏证据",
    }


def print_bayes_uniformity_diagnostics (report :Dict [str ,object ])->None :
    print ("\n贝叶斯均匀性模型比较 (Dirichlet-Multinomial vs 均匀, 等先验):")
    if not report ["draws"]:
        print ("  (暂无开奖数据)")
        return 
    print (
    f"  期数={report ['draws']} | 先验浓度 alpha={float (report ['alpha']):g} "
    f"| M_biased: p ~ Dirichlet(alpha×49), M_uniform: p_i=1/49 "
    f"(按球独立抽样的 Dirichlet-Multinomial 近似)"
    )
    for label ,key in (("主号","main"),("特别号","special")):
        item =report [key ]
        log_bf =float (item ["log_bf"])
        odds_text =(
        f"均匀优势 {math .exp (min (-log_bf ,700 )):.3g}:1"
        if log_bf <0 
        else f"有偏优势 {math .exp (min (log_bf ,700 )):.3g}:1"
        )
        print (
        f"  - {label } (N={item ['total']}): log BF={log_bf :+.2f} "
        f"({odds_text }) | P(M_biased|D)={float (item ['posterior_prob_biased']):.3e}"
        )
        print (
        f"      后验号码概率: 最高 {item ['top_number']:02d} 号 "
        f"{float (item ['top_posterior_prob'])*100 :.3f}% "
        f"| 最低 {item ['bottom_number']:02d} 号 "
        f"{float (item ['bottom_posterior_prob'])*100 :.3f}% "
        f"| 均匀基准 {100.0 /49 :.3f}%"
        )
    print (f"  结论: {report ['verdict']} (后验号码差异仅反映抽样噪声)")


def bayes_strategy_shrinkage (
conn :DatabaseConnection ,
*,
prior_sd :float =BAYES_DEFAULT_PRIOR_SD ,
)->Dict [str ,object ]:
    """Normal-normal hierarchical shrinkage of each strategy's excess hit rate.

    Prior: excess main hits per draw d ~ N(0, prior_sd^2) ('sceptical prior').
    Likelihood: observed excess ~ N(d, NULL_HIT_VARIANCE / n) using the exact
    hypergeometric null variance. Savage-Dickey gives BF01 = p(d=0|D)/p(d=0),
    quantifying evidence for the null directly.
    """
    prior_sd =float (prior_sd )
    if prior_sd <=0.0 :
        raise ValueError ("prior_sd must be positive")
    rows =conn .execute (
    """
        SELECT strategy, COUNT(*) AS c, AVG(hit_count) AS avg_hit
        FROM prediction_runs
        WHERE status='REVIEWED' AND hit_count IS NOT NULL
        GROUP BY strategy ORDER BY avg_hit DESC, strategy ASC
        """
    ).fetchall ()
    if not rows :
        return {"prior_sd":prior_sd ,"strategies":[]}

    items :List [Dict [str ,object ]]=[]
    prior_prec =1.0 /(prior_sd *prior_sd )
    for row in rows :
        count =max (1 ,int (row ["c"]))
        avg_hit =float (row ["avg_hit"]or 0.0 )
        excess =avg_hit -RANDOM_MAIN_HITS 
        se =math .sqrt (NULL_HIT_VARIANCE /count )
        post_var =1.0 /(prior_prec +1.0 /(se *se ))
        post_sd =math .sqrt (post_var )
        post_mean =excess *post_var /(se *se )
        cri_low =post_mean -1.9599639845 *post_sd 
        cri_high =post_mean +1.9599639845 *post_sd 
        p_positive =_normal_one_sided_p (-post_mean /post_sd )if post_sd >0 else 0.5 
        # Savage-Dickey density ratio: posterior density at 0 / prior density at 0.
        log_bf01 =math .log (prior_sd /post_sd )-0.5 *post_mean *post_mean /post_var 
        bf01 =math .exp (min (log_bf01 ,700 ))
        items .append (
        {
        "strategy":str (row ["strategy"]),
        "label":_m_constants.STRATEGY_LABELS .get (str (row ["strategy"]),str (row ["strategy"])),
        "count":count ,
        "avg_hit":avg_hit ,
        "excess":excess ,
        "se":se ,
        "z_exact":excess /se ,
        "posterior_mean":post_mean ,
        "posterior_sd":post_sd ,
        "cri_low":cri_low ,
        "cri_high":cri_high ,
        "shrinkage":(1.0 -post_mean /excess )if excess else 0.0 ,
        "p_positive":p_positive ,
        "bf01":bf01 ,
        "verdict":"后验支持有偏"if cri_low >0 else "后验与零超额相容",
        }
        )
    max_p_positive =max (float (i ["p_positive"])for i in items )
    return {
    "prior_mean":0.0 ,
    "prior_sd":prior_sd ,
    "strategies":items ,
    "max_p_positive":max_p_positive ,
    "family_p_positive_bound":min (1.0 ,len (items )*(1.0 -max_p_positive )),
    }


def print_bayes_strategy_shrinkage (report :Dict [str ,object ])->None :
    items =report .get ("strategies")or []
    print ("\n贝叶斯策略超额命中收缩 (怀疑先验 N(0, sd^2), 精确超几何似然):")
    if not items :
        print ("  (暂无复盘)")
        return 
    print (
    f"  先验: 超额命中/期 ~ N(0, {float (report ['prior_sd']):.3f}^2) "
    f"| 95% 可信区间包含 0 即与随机无异 | BF01>1 支持零假设"
    )
    for item in items :
        print (
        f"  - {item ['label']}: 观测超额={float (item ['excess']):+.4f} "
        f"后验均值={float (item ['posterior_mean']):+.4f} "
        f"95% CrI=[{float (item ['cri_low']):+.4f}, {float (item ['cri_high']):+.4f}] "
        f"P(超额>0)={float (item ['p_positive']):.4f} "
        f"BF01={float (item ['bf01']):.2f} {item ['verdict']}"
        )
    print (
    f"  族层面: 最强 P(超额>0)={float (report ['max_p_positive']):.4f} "
    f"| Bonferroni 上界={float (report ['family_p_positive_bound']):.4f} "
    f"({len (items )} 个策略同时考察)"
    )


def bayes_decision_diagnostics (
conn :DatabaseConnection ,
*,
jackpot :float =DEFAULT_JACKPOT_HKD ,
stake :float =DEFAULT_TICKET_STAKE_HKD ,
risk_aversion :float =BAYES_DEFAULT_RISK_AVERSION ,
strategy :Optional [str ]=None ,
)->Dict [str ,object ]:
    """CARA expected-utility decision on how many straight 6+1 tickets to buy.

    U(w) = -exp(-gamma * w); for independent tickets the certainty equivalent of
    T stakes is CE(T) = T * (mu - gamma * sigma^2 / 2), where mu and sigma^2 are
    the exact per-ticket net-payout moments. The optimum is T*=0 whenever
    mu - gamma*sigma^2/2 <= 0, and for gamma >= 0 this holds whenever mu < 0.
    """
    jackpot =float (jackpot )
    stake =float (stake )
    risk_aversion =float (risk_aversion )
    if stake <=0.0 :
        raise ValueError ("stake must be positive")
    if risk_aversion <0.0 :
        raise ValueError ("risk_aversion must be non-negative")
    mean_payout ,var_payout =_exact_prize_moments (jackpot )
    mu =mean_payout -stake 
    # Matches _prize_for_hits: the reference jackpot is paid on 6 main hits.
    first_prize_prob =1.0 /math .comb (49 ,6 )
    ce_by_gamma ={
    f"{g :g}":mu -g *var_payout /2.0 
    for g in (0.0 ,risk_aversion ,10.0 *risk_aversion )
    }
    # E[payout] is linear in the reference jackpot; solve for risk-neutral break-even.
    break_even_jackpot =max (0.0 ,jackpot +(stake -mean_payout )/first_prize_prob )
    replay =_replay_ticket_payouts (conn ,strategy =strategy ,jackpot =jackpot )
    replay_net =(float (replay ["payout"])-stake *replay ["draws"])if replay ["draws"]else 0.0 
    return {
    "jackpot":jackpot ,
    "stake":stake ,
    "risk_aversion":risk_aversion ,
    "mean_payout":mean_payout ,
    "sd_payout":math .sqrt (var_payout ),
    "net_mean":mu ,
    "first_prize_prob":first_prize_prob ,
    "ce_by_gamma":ce_by_gamma ,
    "optimal_tickets":0 if mu -risk_aversion *var_payout /2.0 <=0 else 1 ,
    "break_even_jackpot":break_even_jackpot ,
    "replay":replay ,
    "replay_net":replay_net ,
    "verdict":"期望效用最优为不投注 (0 注)"if mu <0 else "存在正期望 (仅参考头奖设定)",
    }


def print_bayes_decision_diagnostics (report :Dict [str ,object ])->None :
    print ("\n贝叶斯决策论效用分析 (CARA U(w)=-exp(-gamma*w), 单式 6+1):")
    print (
    f"  每注本金=HK${float (report ['stake']):.2f} | 参考头奖=HK${float (report ['jackpot']):,.0f} "
    f"(不含多宝累积) | 风险厌恶 gamma={float (report ['risk_aversion']):g}/HKD"
    )
    print (
    f"  精确净收益均值=HK${float (report ['net_mean']):+.4f}/注 "
    f"| 派彩标准差=HK${float (report ['sd_payout']):,.2f} "
    f"| 头奖概率=1/{1.0 /float (report ['first_prize_prob']):,.0f}"
    )
    ce_text =" | ".join (
    f"gamma={g }: CE={v :+.4f}"
    for g ,v in report ["ce_by_gamma"].items ()
    )
    print (f"  确定性等价 (每注): {ce_text }")
    print (
    f"  风险中性盈亏平衡头奖≈HK${float (report ['break_even_jackpot']):,.0f} "
    f"| 最优投注数={report ['optimal_tickets']} -> {report ['verdict']}"
    )
    replay =report .get ("replay")or {}
    if replay .get ("draws"):
        print (
        f"  历史回放 [{replay ['label']}]: {replay ['draws']} 期 "
        f"净收益=HK${float (report ['replay_net']):+,.0f}"
        )


def ensemble_integration_diagnostics (conn :DatabaseConnection )->List [Dict [str ,object ]]:
    """Paired test: does each combination strategy beat the mean of its members?

    For every reviewed issue, compare the ensemble's hit_count against the mean
    hit_count of its member experts on that same issue. A paired test removes the
    shared per-issue difficulty, so it is far more sensitive than comparing raw
    hit rates. This is a retrospective diagnostic on existing results, not a
    parameter search: it never selects weights from the same data it scores.
    """
    placeholders =",".join ("?"for _ in _m_constants.ENSEMBLE_MEMBER_IDS )
    rows =conn .execute (
    f"""
        SELECT issue_no, strategy, hit_count
        FROM prediction_runs
        WHERE status='REVIEWED' AND strategy IN (
            {placeholders }, 'ensemble_v2', 'ensemble_v3', '{_m_constants.ADAPTIVE_STRATEGY_ID }'
        )
        ORDER BY issue_no
        """,
    list (_m_constants.ENSEMBLE_MEMBER_IDS ),
    ).fetchall ()
    by_issue :Dict [str ,Dict [str ,float ]]={}
    for row in rows :
        by_issue .setdefault (str (row ["issue_no"]),{})[str (row ["strategy"])]=float (row ["hit_count"])

    ensembles =("ensemble_v2","ensemble_v3",_m_constants.ADAPTIVE_STRATEGY_ID )
    result :List [Dict [str ,object ]]=[]
    for ens in ensembles :
        reference_ids =_m_constants.ADAPTIVE_EXPERT_IDS if ens ==_m_constants.ADAPTIVE_STRATEGY_ID else _m_constants.ENSEMBLE_MEMBER_IDS 
        diffs :List [float ]=[]
        for issue ,scores in by_issue .items ():
            if ens not in scores :
                continue 
            members =[scores [s ]for s in reference_ids if s in scores ]
            if len (members )<len (reference_ids ):
                continue 
            diffs .append (scores [ens ]-sum (members )/len (members ))
        n =len (diffs )
        if n <2 :
            continue 
        mean_diff =sum (diffs )/n 
        var =sum ((d -mean_diff )**2 for d in diffs )/(n -1 )
        se =math .sqrt (var /n )
        # Zero variance with a nonzero mean is a deterministic gain/loss.
        z =mean_diff /se if se else (math .copysign (_m_constants.PAIRED_EXACT_Z ,mean_diff )if mean_diff else 0.0 )
        if abs (z )>=SIGNIFICANCE_Z_THRESHOLD :
            verdict ="集成增益显著"if z >0 else "显著劣于成员均值"
        elif abs (z )>=2.0 :
            verdict ="边缘（可能是噪声）"
        else :
            verdict ="与成员均值无异"
        result .append (
        {
        "strategy":ens ,
        "label":_m_constants.STRATEGY_LABELS .get (ens ,ens ),
        "count":n ,
        "gain":mean_diff /6.0 ,
        "z":z ,
        "verdict":verdict ,
        }
        )
    return result 


def meta_ensemble_diagnostics (conn :DatabaseConnection )->Dict [str ,object ]:
    """Paired test of the adaptive meta-ensemble: does the 6th expert help?

    ensemble_v3 adds coherence_adaptive_v3 as a 6th voter to the 5-expert
    ensemble_v2. For each reviewed issue where both were scored, compare their
    hit_count. A paired test removes per-issue difficulty. Also compares the
    adaptive expert against the mean of its 4 base experts. Read-only on real
    review history; the full TRAIN/OOS run lives in analyze_meta.py.
    """
    rows =conn .execute (
    f"""
        SELECT issue_no, strategy, hit_count
        FROM prediction_runs
        WHERE status='REVIEWED' AND strategy IN (
            'ensemble_v2', '{_m_constants.ADAPTIVE_ENSEMBLE_STRATEGY_ID }', '{_m_constants.ADAPTIVE_STRATEGY_ID }',
            {",".join ("?"for _ in _m_constants.ADAPTIVE_EXPERT_IDS )}
        )
        ORDER BY issue_no
        """,
    list (_m_constants.ADAPTIVE_EXPERT_IDS ),
    ).fetchall ()
    by_issue :Dict [str ,Dict [str ,float ]]={}
    for row in rows :
        by_issue .setdefault (str (row ["issue_no"]),{})[str (row ["strategy"])]=float (row ["hit_count"])

    def pair_stats (pairs :List [Tuple [float ,float ]])->Dict [str ,float ]:
        diffs =[alt -ref for ref ,alt in pairs ]
        n =len (diffs )
        mean =sum (diffs )/n 
        var =sum ((d -mean )**2 for d in diffs )/(n -1 )if n >1 else 0.0 
        se =math .sqrt (var /n )
        # Zero variance with a nonzero mean is a deterministic gain/loss.
        z =mean /se if se else (math .copysign (_m_constants.PAIRED_EXACT_Z ,mean )if mean else 0.0 )
        return {"n":n ,"gain":mean /6.0 ,"z":z }

        # v3 vs v2
    v3_pairs =[
    (s ["ensemble_v2"],s [_m_constants.ADAPTIVE_ENSEMBLE_STRATEGY_ID ])
    for s in by_issue .values ()
    if "ensemble_v2"in s and _m_constants.ADAPTIVE_ENSEMBLE_STRATEGY_ID in s 
    ]
    if not v3_pairs :
        return {}
    v3_stats =pair_stats (v3_pairs )

    # adaptive expert vs mean of its 4 base experts
    ad_pairs =[
    (sum (s [e ]for e in _m_constants.ADAPTIVE_EXPERT_IDS )/len (_m_constants.ADAPTIVE_EXPERT_IDS ),s [_m_constants.ADAPTIVE_STRATEGY_ID ])
    for s in by_issue .values ()
    if _m_constants.ADAPTIVE_STRATEGY_ID in s and all (e in s for e in _m_constants.ADAPTIVE_EXPERT_IDS )
    ]
    if not ad_pairs :
        ad_stats ={"n":0 ,"gain":0.0 ,"z":0.0 }
    else :
        ad_stats =pair_stats (ad_pairs )

    def verdict (st :Dict [str ,float ])->str :
        if st ["n"]<2 :
            return "样本不足"
        if st ["gain"]>0 and st ["z"]>=SIGNIFICANCE_Z_THRESHOLD :
            return "增益显著"
        if st ["gain"]<0 and st ["z"]<=-SIGNIFICANCE_Z_THRESHOLD :
            return "显著劣于参照"
        if abs (st ["z"])>=2.0 :
            return "边缘（可能是噪声）"
        return "与参照无异"

    v3_verdict =verdict (v3_stats )
    adaptive_verdict =verdict (ad_stats )
    if v3_stats ["n"]<2 or ad_stats ["n"]<2 :
        overall ="样本不足，暂维持当前元集成结构"
    elif v3_verdict =="增益显著"or adaptive_verdict =="增益显著":
        overall =f"检测到显著增益（v3={v3_verdict }，自适应={adaptive_verdict }），建议进一步样本外验证"
    else :
        overall =f"无显著增益（v3={v3_verdict }，自适应={adaptive_verdict }），维持当前元集成结构"
    return {
    "v3_vs_v2":v3_stats ,
    "v3_verdict":v3_verdict ,
    "adaptive_vs_base":ad_stats ,
    "adaptive_verdict":adaptive_verdict ,
    "verdict":overall ,
    }


def _expert_history_desc (main :List [List [int ]],position :int ,window :int =200 )->List [List [int ]]:
    """Newest-first slice strictly before ``main[position]`` (ascending input)."""
    if position <=0 :
        return []
    return [main [j ]for j in range (position -1 ,max (-1 ,position -1 -window ),-1 )]


def coherence_structure_diagnostics (conn :DatabaseConnection )->Dict [str ,object ]:
    """Descriptive snapshot of the adaptive ensemble's coherence weights.

    Recomputes each expert's full 49-number score map from draws strictly before
    the issue (newest-first, no look-ahead), converts it to the full percentile
    rank map and computes coherence weights with the exact
    ``_adaptive_coherence_weights`` rule used by generate_adaptive_strategy.
    Reports WHO the current conformist rule rewards; out-of-sample direction /
    coefficient tests live in analyze_coherence.py.
    """
    placeholders =",".join ("?"for _ in _m_constants.ADAPTIVE_EXPERT_IDS )
    issue_rows =conn .execute (
    f"""
        SELECT issue_no
        FROM prediction_runs
        WHERE status='REVIEWED' AND strategy IN ({placeholders })
        GROUP BY issue_no
        HAVING COUNT(DISTINCT strategy) = ?
        ORDER BY issue_no
        """,
    list (_m_constants.ADAPTIVE_EXPERT_IDS )+[len (_m_constants.ADAPTIVE_EXPERT_IDS )],
    ).fetchall ()
    if not issue_rows :
        return {}
    draw_rows =conn .execute (
    "SELECT issue_no, numbers_json FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall ()
    main =[json .loads (row ["numbers_json"])for row in draw_rows ]
    position ={str (row ["issue_no"]):idx for idx ,row in enumerate (draw_rows )}

    weight_sums ={strategy :0.0 for strategy in _m_constants.ADAPTIVE_EXPERT_IDS }
    issues_used =0 
    for item in issue_rows :
        issue =str (item ["issue_no"])
        idx =position .get (issue )
        if idx is None :
            continue 
        history_desc =_expert_history_desc (main ,idx )
        feature_cache :Dict [int ,Dict [str ,Dict [int ,float ]]]={}
        rank_maps ={
        strategy :_m_strategies._percentile_rank_map (
        _m_strategies.generate_strategy (
        history_desc ,strategy ,feature_cache =feature_cache 
        )[3 ]
        )
        for strategy in _m_constants.ADAPTIVE_EXPERT_IDS 
        }
        weights =_m_strategies._adaptive_coherence_weights (rank_maps )
        for strategy in _m_constants.ADAPTIVE_EXPERT_IDS :
            weight_sums [strategy ]+=weights [strategy ]
        issues_used +=1 

    if issues_used ==0 :
        return {}
    avg ={strategy :weight_sums [strategy ]/issues_used for strategy in _m_constants.ADAPTIVE_EXPERT_IDS }
    top =max (avg ,key =avg .get )if hasattr (avg ,"get")else max (avg ,key =lambda k :avg [k ])
    spread =max (avg .values ())-min (avg .values ())
    if issues_used <10 :
        verdict =f"样本不足（{issues_used } 期），维持当前结构"
    elif spread <0.01 :
        verdict ="各专家权重接近均匀，维持当前结构"
    else :
        verdict =(
        f"当前结构奖励从众，{_m_constants.STRATEGY_LABELS .get (top ,top )} 平均权重最高"
        f"（{avg [top ]:.3f}）；方向/系数显著性以 analyze_coherence.py 配对检验为准"
        )
    return {
    "issues":issues_used ,
    "weights":avg ,
    "top_strategy":top ,
    "direction":"conformist",
    "verdict":verdict ,
    }


def cold_rebound_diagnostics (conn :DatabaseConnection ,*,limit :int =0 )->Dict [str ,object ]:
    """Test cold_rebound's core assumption: do winning numbers run cold?

    For each issue t, omission is computed from the 80 draws strictly before t
    (no look-ahead). Winning numbers are ranked 0=coldest .. 48=hottest by that
    omission. Under the null (random draw) the mean rank is 24. A negative z
    (winners colder than random) would support the rebound hypothesis. This is a
    read-only diagnostic on draw data; the full config grid lives in
    analyze_cold.py.
    """
    rows =conn .execute (
    "SELECT numbers_json FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall ()
    main =[json .loads (r ["numbers_json"])for r in rows ]
    if limit >0 :
        main =main [-limit :]
    if len (main )<120 :
        return {}

    ranks :List [float ]=[]
    for t in range (80 ,len (main )):
        history =_expert_history_desc (main ,t ,80 )# newest-first, 80 draws before t
        om =_m_strategies._omission_map (history )
        ranked =sorted (om .items (),key =lambda x :x [1 ],reverse =True )
        win_set =set (main [t ])
        win_ranks =[rank for rank ,(num ,_ )in enumerate (ranked )if num in win_set ]
        if win_ranks :
            ranks .append (sum (win_ranks )/len (win_ranks ))
    if not ranks :
        return {}
    mean_rank =sum (ranks )/len (ranks )
    se =math .sqrt (_m_constants.AVG_PICK_RANK_VAR /len (ranks ))
    z =(mean_rank -24.0 )/se 
    if z <=-SIGNIFICANCE_Z_THRESHOLD :
        verdict ="冷号回补信号显著"
    elif z >=SIGNIFICANCE_Z_THRESHOLD :
        verdict ="中奖号反而偏热"
    elif abs (z )>=2.0 :
        verdict ="边缘（可能是噪声）"
    else :
        verdict ="冷度与随机无异"
    return {"issues":len (ranks ),"mean_rank":mean_rank ,"null_rank":24.0 ,"z":z ,"verdict":verdict }


def momentum_diagnostics (conn :DatabaseConnection ,*,limit :int =0 )->Dict [str ,object ]:
    """Test momentum_v1's core assumption: do winning numbers run hot?

    For each issue t, momentum is computed from the 80 draws strictly before t
    (no look-ahead). Winning numbers are ranked 0=hottest .. 48=coldest by that
    momentum. Under the null (random draw) the mean rank is 24. A negative z
    (winners hotter than random) would support the momentum/hot-hand hypothesis.
    This is the mirror image of cold_rebound_diagnostics. Read-only diagnostic on
    draw data; the full config grid lives in analyze_momentum.py.
    """
    rows =conn .execute (
    "SELECT numbers_json FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall ()
    main =[json .loads (r ["numbers_json"])for r in rows ]
    if limit >0 :
        main =main [-limit :]
    if len (main )<120 :
        return {}

    ranks :List [float ]=[]
    for t in range (80 ,len (main )):
        history =_expert_history_desc (main ,t ,80 )# newest-first, 80 draws before t
        mom =_m_strategies._momentum_map (history )
        ranked =sorted (mom .items (),key =lambda x :x [1 ],reverse =True )
        win_set =set (main [t ])
        win_ranks =[rank for rank ,(num ,_ )in enumerate (ranked )if num in win_set ]
        if win_ranks :
            ranks .append (sum (win_ranks )/len (win_ranks ))
    if not ranks :
        return {}
    mean_rank =sum (ranks )/len (ranks )
    se =math .sqrt (_m_constants.AVG_PICK_RANK_VAR /len (ranks ))
    z =(mean_rank -24.0 )/se 
    if z <=-SIGNIFICANCE_Z_THRESHOLD :
        verdict ="近期动量信号显著"
    elif z >=SIGNIFICANCE_Z_THRESHOLD :
        verdict ="中奖号反而偏冷"
    elif abs (z )>=2.0 :
        verdict ="边缘（可能是噪声）"
    else :
        verdict ="热度与随机无异"
    return {"issues":len (ranks ),"mean_rank":mean_rank ,"null_rank":24.0 ,"z":z ,"verdict":verdict }


def hot_diagnostics (conn :DatabaseConnection ,*,limit :int =0 )->Dict [str ,object ]:
    """Test hot_v1's core assumption: do winning numbers run hot?

    For each issue t, flat within-window frequency is computed from the 80 draws
    strictly before t (no look-ahead). Winning numbers are ranked 0=hottest ..
    48=coldest by that frequency. Under the null (random draw) the mean rank is
    24. A negative z (winners hotter than random) would support the hot-number
    hypothesis. Read-only diagnostic on draw data; full config grid lives in
    analyze_hot.py. Distinct from momentum_diagnostics (time-decayed weights).
    """
    rows =conn .execute (
    "SELECT numbers_json FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall ()
    main =[json .loads (r ["numbers_json"])for r in rows ]
    if limit >0 :
        main =main [-limit :]
    if len (main )<120 :
        return {}

    ranks :List [float ]=[]
    for t in range (80 ,len (main )):
        history =_expert_history_desc (main ,t ,80 )# newest-first, 80 draws before t
        freq =_m_strategies._freq_map (history )
        ranked =sorted (freq .items (),key =lambda x :x [1 ],reverse =True )
        win_set =set (main [t ])
        win_ranks =[rank for rank ,(num ,_ )in enumerate (ranked )if num in win_set ]
        if win_ranks :
            ranks .append (sum (win_ranks )/len (win_ranks ))
    if not ranks :
        return {}
    mean_rank =sum (ranks )/len (ranks )
    se =math .sqrt (_m_constants.AVG_PICK_RANK_VAR /len (ranks ))
    z =(mean_rank -24.0 )/se 
    if z <=-SIGNIFICANCE_Z_THRESHOLD :
        verdict ="热号信号显著"
    elif z >=SIGNIFICANCE_Z_THRESHOLD :
        verdict ="中奖号反而偏冷"
    elif abs (z )>=2.0 :
        verdict ="边缘（可能是噪声）"
    else :
        verdict ="热度与随机无异"
    return {"issues":len (ranks ),"mean_rank":mean_rank ,"null_rank":24.0 ,"z":z ,"verdict":verdict }


VOTE_RULE_LABELS ={
"borda_full":"Borda 全排名（当前）",
"top10":"Top10 截断",
"top15":"Top15 截断",
"top20":"Top20 截断",
"reciprocal":"排名倒数",
"mean_score":"分数均值",
}


_VOTE_MEMBER_ORDER =("hot_v1","cold_rebound_v1","momentum_v1","balanced_v1")


def _vote_member_configs (
mined_cfg :Optional [Dict [str ,float ]]=None ,
)->Tuple [Dict [str ,float ],...]:
    configs =[
    dict (_m_strategies.STRATEGY_SPECS [strategy ].config or {})
    for strategy in _VOTE_MEMBER_ORDER 
    ]
    configs .append (dict (mined_cfg )if mined_cfg is not None else _m_strategies._default_mined_config ())
    return tuple (configs )


_VOTE_MEMBER_CONFIGS :Tuple [Dict [str ,float ],...]=_vote_member_configs ()


def vote_aggregation_diagnostics (conn :DatabaseConnection ,*,limit :int =700 )->List [Dict [str ,object ]]:
    """Paired test: do alternative vote-aggregation rules beat Borda full-rank?

    For each issue t (no look-ahead), the five equal-weight member score maps
    are rebuilt from the 80 draws strictly before t, then each rule aggregates
    them into a 6-number pool. A paired test compares each alternative's hits
    against the current Borda rule on the same issue. The full TRAIN/OOS search
    lives in analyze_vote.py; this is a read-only snapshot on draw data.
    """
    rows =conn .execute (
    "SELECT numbers_json FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall ()
    main =[json .loads (r ["numbers_json"])for r in rows ]
    if len (main )<120 :
        return []
    start =max (80 ,len (main )-limit )if limit >0 else 80 
    rules =tuple (VOTE_RULE_LABELS )
    member_configs =_vote_member_configs (_m_strategies.cached_mined_config (conn ))
    max_window =max (20 ,max (int (cfg .get ("window",80 ))for cfg in member_configs ))
    pairs :Dict [str ,List [Tuple [int ,int ]]]={r :[]for r in rules }
    for t in range (start ,len (main )):
        history =_expert_history_desc (main ,t ,max_window )
        feature_cache :Dict [int ,Dict [str ,Dict [int ,float ]]]={}
        score_maps =[
        _m_strategies._apply_weight_config (history ,cfg ,"vote",feature_cache =feature_cache )[3 ]
        for cfg in member_configs 
        ]
        cur_picks ={n for n ,_ ,_ ,_ in _m_strategies._pick_top_six (_m_strategies._vote_score_by_rule (score_maps ,"borda_full"),"vote")}
        cur_hit =len (cur_picks &set (main [t ]))
        for r in rules :
            voted =_m_strategies._vote_score_by_rule (score_maps ,r )
            alt_picks ={n for n ,_ ,_ ,_ in _m_strategies._pick_top_six (voted ,"vote")}
            pairs [r ].append ((cur_hit ,len (alt_picks &set (main [t ]))))

    result :List [Dict [str ,object ]]=[]
    for r in rules :
        if r =="borda_full":
            continue 
        diffs =[alt -cur for cur ,alt in pairs [r ]]
        n =len (diffs )
        if n <2 :
            continue 
        mean =sum (diffs )/n 
        var =sum ((x -mean )**2 for x in diffs )/(n -1 )
        se =math .sqrt (var /n )
        z =mean /se if se else (math .copysign (_m_constants.PAIRED_EXACT_Z ,mean )if mean else 0.0 )
        gain =mean /6.0 
        if z >=SIGNIFICANCE_Z_THRESHOLD and gain >0 :
            verdict ="显著优于当前"
        elif z <=-SIGNIFICANCE_Z_THRESHOLD :
            verdict ="显著劣于当前"
        elif abs (z )>=2.0 :
            verdict ="边缘（可能是噪声）"
        else :
            verdict ="与当前无异"
        result .append (
        {
        "rule":r ,
        "label":VOTE_RULE_LABELS [r ],
        "n":n ,
        "gain":gain ,
        "z":z ,
        "verdict":verdict ,
        }
        )
    return result 
