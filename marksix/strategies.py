"""marksix.strategies — generated from the former marksix_local.py monolith."""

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
import threading
import time
from bisect import bisect_left, bisect_right
from contextlib import contextmanager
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

from marksix import domain as _m_domain

from marksix import queries as _m_queries


def _config_signature (config :Optional [Dict [str ,float ]])->Tuple [Tuple [str ,float ],...]:
    """Canonical hashable signature of scoring weights (P0-1 dedup)."""
    cfg =config or {}
    return tuple (
    (key ,float (cfg .get (key ,0.0 )))
    for key in _m_constants.SCORING_CONFIG_KEYS 
    )


def mined_config_is_default (config :Optional [Dict [str ,float ]])->bool :
    """True when mining produced no distinct config (not adopted or identical)."""
    return _config_signature (config )==_config_signature (_default_mined_config ())


def effective_ensemble_member_ids (mined_cfg :Optional [Dict [str ,float ]]=None )->List [str ]:
    """P0-1: deduplicate ENSEMBLE_MEMBER_IDS by config hash, keeping first occurrence."""
    seen :set =set ()
    members :List [str ]=[]
    for sid in _m_constants.ENSEMBLE_MEMBER_IDS :
        cfg =(
        (mined_cfg or _default_mined_config ())
        if sid =="pattern_mined_v1"
        else dict (STRATEGY_SPECS [sid ].config or {})
        )
        signature =_config_signature (cfg )
        if signature in seen :
            continue 
        seen .add (signature )
        members .append (sid )
    return members 


def strategy_display_label (
strategy :str ,
mining_diag :Optional [Dict [str ,object ]]=None ,
adaptive_status :Optional [Dict [str ,object ]]=None ,
)->str :
    """P0-1/P1-1/P1-3: truthful labels for non-adopted mining and adaptive cold start."""
    if strategy =="pattern_mined_v1"and mining_diag is not None and not mining_diag .get ("adopted",False ):
        return "规律挖掘（默认配置，挖掘未采纳）"
    if strategy in (_m_constants.ADAPTIVE_STRATEGY_ID ,_m_constants.ADAPTIVE_ENSEMBLE_STRATEGY_ID )and adaptive_status is not None :
        if not adaptive_status .get ("enabled",False ):
            return {
            _m_constants.ADAPTIVE_STRATEGY_ID :"一致性集成（性能权重未启用）",
            _m_constants.ADAPTIVE_ENSEMBLE_STRATEGY_ID :"一致性元集成（性能权重未启用）",
            }[strategy ]
    return _m_constants.STRATEGY_LABELS .get (strategy ,strategy )


def _normalize (score_map :Dict [int ,float ])->Dict [int ,float ]:
    values =list (score_map .values ())
    mn ,mx =min (values ),max (values )
    if mx ==mn :
        return {k :0.0 for k in score_map }
    return {k :(v -mn )/(mx -mn )for k ,v in score_map .items ()}


def _freq_map (draws :List [List [int ]])->Dict [int ,float ]:
    freq ={n :0.0 for n in _m_constants.ALL_NUMBERS }
    for draw in draws :
        for n in draw :
            freq [n ]+=1.0 
    return freq 


def _omission_map (draws :List [List [int ]])->Dict [int ,float ]:
    """Omission count per number. ``draws[0]`` is the most recent draw."""
    omission ={n :float (len (draws )+1 )for n in _m_constants.ALL_NUMBERS }
    for i ,draw in enumerate (draws ):
        for n in draw :
            omission [n ]=min (omission [n ],float (i +1 ))
    return omission 


def _momentum_map (draws :List [List [int ]])->Dict [int ,float ]:
    """Recency-weighted appearance score. ``draws[0]`` is the most recent draw."""
    m ={n :0.0 for n in _m_constants.ALL_NUMBERS }
    for i ,draw in enumerate (draws ):
        w =1.0 /(1.0 +i )
        for n in draw :
            m [n ]+=w 
    return m 


def _pair_affinity_map (draws :List [List [int ]],window :int =200 )->Dict [int ,float ]:
    """Co-occurrence affinity with the most recent draw, independent of frequency.

    For each number n this measures how often n appears alongside numbers from
    the latest draw (``draws[0]``), as a smoothed lift over the expected overlap
    given the window. Dividing by n's own appearance count removes the pure
    frequency component, so the signal is not collinear with ``frequency``.
    ``draws[0]`` must be the most recent draw.
    """
    w =draws [:window ]
    if len (w )<2 :
        return {n :0.0 for n in _m_constants.ALL_NUMBERS }
    recent =set (w [0 ])
    if not recent :
        return {n :0.0 for n in _m_constants.ALL_NUMBERS }
    expected =5.0 *len (recent )/48.0 
    appearances ={n :0 for n in _m_constants.ALL_NUMBERS }
    co ={n :0.0 for n in _m_constants.ALL_NUMBERS }
    for draw in w [1 :]:
        s =set (draw )
        overlap =float (len (s &recent ))
        for n in s :
            appearances [n ]+=1 
            co [n ]+=overlap -(1.0 if n in recent else 0.0 )
    smooth =5.0 
    return {
    n :((co [n ]+smooth *expected )/(appearances [n ]+smooth ))/expected 
    for n in _m_constants.ALL_NUMBERS 
    }


def _zone_cold_map (draws :List [List [int ]],window :int =80 )->Dict [int ,float ]:
    """Zone coldness map: positive values mean fewer appearances in the window.

    ``draws[0]`` is the most recent draw. The business semantics are deliberately
    "cold zone" (positive ``w_zone`` tilts toward under-represented zones), not
    "heat"; keep the sign explicit when tuning configs.
    """
    zone_counts =[0.0 ]*5 
    w =draws [:window ]
    if not w :
        return {n :0.0 for n in _m_constants.ALL_NUMBERS }
    for draw in w :
        for n in draw :
            zone =min (4 ,(n -1 )//10 )
            zone_counts [zone ]+=1.0 
    expected =6.0 *len (w )/5.0 
    zone_score =[expected -c for c in zone_counts ]
    return {n :zone_score [min (4 ,(n -1 )//10 )]for n in _m_constants.ALL_NUMBERS }


_zone_heat_map =_zone_cold_map 


def _odd_even_ok (numbers :Sequence [int ])->bool :
    odd_count =sum (1 for x in numbers if x %2 ==1 )
    return not (len (numbers )>=4 and (odd_count ==0 or odd_count ==len (numbers )))


def _zone_limit_ok (numbers :Sequence [int ])->bool :
    zone_counts :Dict [int ,int ]={}
    for x in numbers :
        z =min (4 ,(x -1 )//10 )
        zone_counts [z ]=zone_counts .get (z ,0 )+1 
    return not any (c >=4 for c in zone_counts .values ())


def _satisfies_constraints (numbers :Sequence [int ])->bool :
    """Full pick validity: 6 unique numbers, parity, zone and sum range."""
    if len (numbers )!=6 or len (set (numbers ))!=6 :
        return False 
    if not _odd_even_ok (numbers )or not _zone_limit_ok (numbers ):
        return False 
    return 95 <=sum (numbers )<=205 


def _rank_scores(scores: Dict[int, float]) -> List[Tuple[int, float]]:
    """Rank numbers by score descending, breaking ties by smaller number."""
    return [(n, scores[n]) for n in sorted(scores, key=lambda n: (-scores[n], n))]


def _find_legacy_replacement(
    top6: Sequence[int],
    alternatives: Sequence[int],
    score_by_num: Dict[int, float],
) -> Optional[Dict[int, int]]:
    """First parity/zone/sum-feasible single or double swap in legacy order.

    Semantically identical to scanning slots (lowest score first) and
    alternatives (rank order) while calling ``_satisfies_constraints`` for each
    candidate, but the additive constraints (number sum, odd count, per-zone
    count) are evaluated as bitmasks over the at most 43 alternatives, so each
    slot pair is resolved in O(1) mask lookups instead of up to ~27k checks.
    """
    n_alt = len(alternatives)
    if n_alt == 0:
        return None
    odd = [n & 1 for n in alternatives]
    zone = [min(4, (n - 1) // 10) for n in alternatives]
    odd_mask = 0
    zone_masks = [0, 0, 0, 0, 0]
    for idx, n in enumerate(alternatives):
        bit = 1 << idx
        if n & 1:
            odd_mask |= bit
        zone_masks[zone[idx]] |= bit
    all_mask = (1 << n_alt) - 1
    even_mask = all_mask ^ odd_mask

    # Prefix masks over numbers ordered ascending give O(log m) range masks.
    ordered = sorted((n, idx) for idx, n in enumerate(alternatives))
    sorted_nums = [n for n, _ in ordered]
    prefix_mask = [0] * (n_alt + 1)
    for pos, (_n, idx) in enumerate(ordered):
        prefix_mask[pos + 1] = prefix_mask[pos] | (1 << idx)

    def range_mask(lo: int, hi: int) -> int:
        if lo > hi:
            return 0
        left = bisect_left(sorted_nums, lo)
        right = bisect_right(sorted_nums, hi)
        return prefix_mask[right] ^ prefix_mask[left]

    def parity_mask(base_odd: int) -> int:
        # _odd_even_ok: final six numbers must not be all odd or all even.
        mask = 0
        if 1 <= base_odd <= 5:
            mask |= even_mask
        if 1 <= base_odd + 1 <= 5:
            mask |= odd_mask
        return mask

    top_zones = [min(4, (n - 1) // 10) for n in top6]
    top_odds = [n & 1 for n in top6]
    total_sum = sum(top6)
    total_odd = sum(top_odds)
    zone_counts = [0, 0, 0, 0, 0]
    for z in top_zones:
        zone_counts[z] += 1

    def zone_ok_mask(counts: Sequence[int]) -> int:
        mask = 0
        for z, count in enumerate(counts):
            if count > 3:
                return 0
            if count <= 2:
                mask |= zone_masks[z]
        return mask

    slots = sorted(range(6), key=lambda idx: (score_by_num[top6[idx]], top6[idx]))

    for slot in slots:
        old_zone = top_zones[slot]
        remaining_zone = list(zone_counts)
        remaining_zone[old_zone] -= 1
        base_sum = total_sum - top6[slot]
        base_odd = total_odd - top_odds[slot]
        allowed = (
            range_mask(95 - base_sum, 205 - base_sum)
            & parity_mask(base_odd)
            & zone_ok_mask(remaining_zone)
        )
        if allowed:
            idx = (allowed & -allowed).bit_length() - 1
            return {slot: alternatives[idx]}

    for a_pos in range(len(slots)):
        i = slots[a_pos]
        for b_pos in range(a_pos + 1, len(slots)):
            j = slots[b_pos]
            base_sum = total_sum - top6[i] - top6[j]
            base_odd = total_odd - top_odds[i] - top_odds[j]
            base_zone = list(zone_counts)
            base_zone[top_zones[i]] -= 1
            base_zone[top_zones[j]] -= 1
            if max(base_zone) > 3:
                continue
            for a_idx, alt_a in enumerate(alternatives):
                after_zone = list(base_zone)
                after_zone[zone[a_idx]] += 1
                if after_zone[zone[a_idx]] > 3:
                    continue
                partial_sum = base_sum + alt_a
                partial_odd = base_odd + odd[a_idx]
                allowed = (
                    range_mask(95 - partial_sum, 205 - partial_sum)
                    & parity_mask(partial_odd)
                    & zone_ok_mask(after_zone)
                    & ~(1 << a_idx)
                )
                if allowed:
                    b_idx = (allowed & -allowed).bit_length() - 1
                    return {i: alt_a, j: alternatives[b_idx]}
    return None


def _pick_top_six (
scores :Dict [int ,float ],
reason :str ,
diagnostics :Optional [Dict [str ,object ]]=None ,
)->List [Tuple [int ,int ,float ,str ]]:
    """Pick six numbers under parity, zone and sum constraints.

    Score order follows score descending. If the sum leaves [95, 205], search
    the bounded top-N candidate pool for the highest-total feasible combination
    and compare with the legacy single/double replacement so the chosen feasible
    set is never worse than the previous implementation. ``diagnostics`` records
    ``constraint_score_loss`` (unconstrained top-6 total minus the chosen total).
    """
    if len(scores )<6 :
        raise ValueError (f"_pick_top_six requires at least 6 scored numbers, got {len(scores )}")
    ranked =_rank_scores (scores )
    unconstrained_total =sum (s for _ ,s in ranked [:6 ])

    picked :List [Tuple [int ,float ]]=[]
    odd_count =0
    zones =[0 ,0 ,0 ,0 ,0 ]

    def backtrack (start :int )->bool :
        nonlocal odd_count
        remaining =6 -len (picked )
        if remaining ==0 :
            return True
        limit =len (ranked )-remaining +1
        for idx in range (start ,limit ):
            n ,s =ranked [idx ]
            zone =(n -1 )//10
            if zone >4 :
                zone =4
            next_odd =odd_count +(n &1 )
            next_len =7 -remaining
            # Same parity/zone rules as _odd_even_ok/_zone_limit_ok, applied
            # incrementally so partial candidates prune before recursion.
            if next_len >=4 and (next_odd ==0 or next_odd ==next_len ):
                continue
            if zones [zone ]>=3 :
                continue
            picked .append ((n ,s ))
            zones [zone ]+=1
            odd_count =next_odd
            if backtrack (idx +1 ):
                return True
            odd_count -=(n &1 )
            zones [zone ]-=1
            picked .pop ()
        return False

    if not backtrack (0 ):
        # Constraint-feasible sets always exist for 1..49; this is a defensive
        # guard for non-standard score maps.
        raise ValueError ("Unable to select 6 numbers satisfying parity/zone constraints")

    # Sum range adjustment: bounded optimal search over the top-N candidates,
    # with the legacy replacement kept as a guaranteed lower bound.
    top6 =[n for n ,_ in picked ]
    if not (95 <=sum (top6 )<=205 ):
        score_by_num =dict (scores )
        picked_set =set (top6 )
        alternatives =[n for n ,_ in ranked if n not in picked_set ]
        replacement =_find_legacy_replacement (top6 ,alternatives ,score_by_num )
        legacy_picked =list (picked )
        if replacement :
            for slot ,alt_n in replacement .items ():
                legacy_picked [slot ]=(alt_n ,score_by_num [alt_n ])
        else :
            _m_constants.LOGGER .warning (
            "Sum-range adjustment failed without breaking parity/zone constraints (sum=%d)",
            sum (top6 ),
            )
        legacy_total =sum (s for _ ,s in legacy_picked )

        pool =ranked [:_m_constants.PICK_TOP_N_CANDIDATES ]
        n_pool =len (pool )
        prefix_score =[0.0 ]
        for _ ,score in pool :
            prefix_score .append (prefix_score [-1 ]+score )
        # Exact min/max k-number sums per suffix via DP (O(K^2)) instead of
        # sorting every suffix (O(K^2 log K)) on each adjusted pick.
        min_sum =[[math .inf ]*7 for _ in range (n_pool +1 )]
        max_sum =[[-math .inf ]*7 for _ in range (n_pool +1 )]
        for start in range (n_pool +1 ):
            min_sum [start ][0 ]=0
            max_sum [start ][0 ]=0
        for start in range (n_pool -1 ,-1 ,-1 ):
            n_cur =pool [start ][0 ]
            limit =min (6 ,n_pool -start )
            for k in range (1 ,limit +1 ):
                take_min =n_cur +min_sum [start +1 ][k -1 ]
                skip_min =min_sum [start +1 ][k ]
                min_sum [start ][k ]=take_min if take_min <skip_min else skip_min
                take_max =n_cur +max_sum [start +1 ][k -1 ]
                skip_max =max_sum [start +1 ][k ]
                max_sum [start ][k ]=take_max if take_max >skip_max else skip_max

        best_total =-math .inf
        best_key :Optional [Tuple [int ,...]]=None
        best_combo :Optional [List [Tuple [int ,float ]]]=None
        pool_zones =[min (4 ,(n -1 )//10 )for n ,_ in pool ]

        def search (
        start :int ,
        chosen :List [Tuple [int ,float ]],
        score_sum :float ,
        num_sum :int ,
        odd_count :int ,
        zones :List [int ],
        )->None :
            nonlocal best_total ,best_key ,best_combo
            remaining =6 -len (chosen )
            if remaining ==0 :
                if 95 <=num_sum <=205 and 2 <=odd_count <=4 and max (zones )<4 :
                    key =tuple (sorted (n for n ,_ in chosen ))
                    if score_sum >best_total +1e-12 or (
                    abs (score_sum -best_total )<=1e-12
                    and (best_key is None or key <best_key )
                    ):
                        best_total =score_sum
                        best_key =key
                        best_combo =list (chosen )
                return
            if start +remaining >n_pool :
                return
            score_bound =prefix_score [start +remaining ]-prefix_score [start ]
            if best_combo is not None and score_sum +score_bound <=best_total +1e-12 :
                return
            if num_sum +min_sum [start ][remaining ]>205 or num_sum +max_sum [start ][remaining ]<95 :
                return
            for idx in range (start ,n_pool -remaining +1 ):
                n ,s =pool [idx ]
                zone =pool_zones [idx ]
                chosen .append ((n ,s ))
                zones [zone ]+=1
                search (idx +1 ,chosen ,score_sum +s ,num_sum +n ,odd_count +(n &1 ),zones )
                zones [zone ]-=1
                chosen .pop ()

        search (0 ,[],0.0 ,0 ,0 ,[0 ,0 ,0 ,0 ,0 ])
        picked =best_combo if best_combo is not None and best_total >=legacy_total -1e-12 else legacy_picked

    loss =max (0.0 ,unconstrained_total -sum (s for _ ,s in picked ))
    if diagnostics is not None :
        diagnostics ["constraint_score_loss"]=round (loss ,8 )
        diagnostics ["constraint_adjusted"]=loss >1e-12
        diagnostics ["constraint_search_pool"]=_m_constants.PICK_TOP_N_CANDIDATES

    # Final ordering is score-descending so rank reflects the actual score map.
    final =sorted (picked ,key =lambda item :(-item [1 ],item [0 ]))[:6 ]
    suffix =f" 约束损失={loss :.4f}"if loss >1e-12 else ""
    return [
    (n ,idx +1 ,s ,f"{reason } score={s :.4f}{suffix }")
    for idx ,(n ,s )in enumerate (final )
    ]


def _default_mined_config ()->Dict [str ,float ]:
    return {
    "window":80.0 ,
    "w_freq":0.40 ,
    "w_omit":0.30 ,
    "w_mom":0.20 ,
    "w_pair":0.05 ,
    "w_zone":0.05 ,
    "special_bonus":0.0 ,
    }


@dataclass (frozen =True )
class StrategySpec :
    """Single source of truth for a strategy's routing and base config."""

    id :str 
    kind :str # weighted | ensemble | adaptive | adaptive_ensemble
    config :Optional [Dict [str ,float ]]=None 
    uses_mined :bool =False 
    uses_adaptive :bool =False 

    @property 
    def label (self )->str :
        return _m_constants.STRATEGY_LABELS .get (self .id ,self .id )


_BASE_STRATEGY_CONFIGS :Dict [str ,Dict [str ,float ]]={
"balanced_v1":{
"window":80.0 ,
"w_freq":0.40 ,
"w_omit":0.30 ,
"w_mom":0.20 ,
"w_pair":0.05 ,
"w_zone":0.05 ,
},
"hot_v1":{"window":80.0 ,"w_freq":0.8 ,"w_omit":0.0 ,"w_mom":0.2 },
"cold_rebound_v1":{"window":80.0 ,"w_freq":0.0 ,"w_omit":0.7 ,"w_mom":0.3 },
"momentum_v1":{"window":80.0 ,"w_freq":0.1 ,"w_omit":0.0 ,"w_mom":0.9 },
}


STRATEGY_SPECS :Dict [str ,StrategySpec ]={
"balanced_v1":StrategySpec ("balanced_v1","weighted",dict (_BASE_STRATEGY_CONFIGS ["balanced_v1"])),
"hot_v1":StrategySpec ("hot_v1","weighted",dict (_BASE_STRATEGY_CONFIGS ["hot_v1"])),
"cold_rebound_v1":StrategySpec (
"cold_rebound_v1","weighted",dict (_BASE_STRATEGY_CONFIGS ["cold_rebound_v1"])
),
"momentum_v1":StrategySpec ("momentum_v1","weighted",dict (_BASE_STRATEGY_CONFIGS ["momentum_v1"])),
"ensemble_v2":StrategySpec ("ensemble_v2","ensemble",uses_mined =True ),
"pattern_mined_v1":StrategySpec ("pattern_mined_v1","weighted",uses_mined =True ),
_m_constants.ADAPTIVE_STRATEGY_ID :StrategySpec (_m_constants.ADAPTIVE_STRATEGY_ID ,"adaptive",uses_adaptive =True ),
_m_constants.ADAPTIVE_ENSEMBLE_STRATEGY_ID :StrategySpec (
_m_constants.ADAPTIVE_ENSEMBLE_STRATEGY_ID ,
"adaptive_ensemble",
uses_mined =True ,
uses_adaptive =True ,
),
}


def get_strategy_spec (strategy :str )->StrategySpec :
    try :
        return STRATEGY_SPECS [strategy ]
    except KeyError as exc :
        raise ValueError (f"Unknown strategy: {strategy }")from exc 


def _candidate_mined_configs ()->List [Dict [str ,float ]]:
    windows =[40 ,60 ,80 ,120 ,160 ]
    weight_triplets =[
    (0.50 ,0.30 ,0.20 ),
    (0.45 ,0.35 ,0.20 ),
    (0.40 ,0.40 ,0.20 ),
    (0.35 ,0.45 ,0.20 ),
    (0.30 ,0.50 ,0.20 ),
    (0.60 ,0.20 ,0.20 ),
    (0.20 ,0.60 ,0.20 ),
    (0.40 ,0.30 ,0.30 ),
    (0.30 ,0.40 ,0.30 ),
    ]
    pair_zone_sets =[
    (0.00 ,0.00 ),
    (0.05 ,0.05 ),
    (0.10 ,0.00 ),
    (0.00 ,0.10 ),
    ]
    out :List [Dict [str ,float ]]=[]
    for w in windows :
        for wf ,wo ,wm in weight_triplets :
            for wp ,wz in pair_zone_sets :
                out .append (
                {
                "window":float (w ),
                "w_freq":wf ,
                "w_omit":wo ,
                "w_mom":wm ,
                "w_pair":wp ,
                "w_zone":wz ,
                # Special-number hits are 1/49 and unpredictable; rewarding
                # them during selection only rewards luck, so score main hits.
                "special_bonus":0.0 ,
                }
                )
                # The default config must be selectable: otherwise "do nothing" is not an
                # option and the miner is forced to adopt a noise champion.
    out .append (_default_mined_config ())
    return out 


def _compute_feature_maps (
draws :List [List [int ]],
window_size :int ,
)->Dict [str ,Dict [int ,float ]]:
    """Compute normalized feature maps for one window size.

    Data contract: ``draws`` must be ordered newest-first (``draws[0]`` is the
    most recent draw before the target issue).
    """
    window =draws [:max (20 ,window_size )]
    return {
    "freq":_normalize (_freq_map (window )),
    "omission":_normalize (_omission_map (window )),
    "momentum":_normalize (_momentum_map (window )),
    "pair":_normalize (_pair_affinity_map (window ,window =min (200 ,len (window )))),
    "zone":_normalize (_zone_cold_map (window ,window =min (80 ,len (window )))),
    }


def _weighted_score_map (
features :Dict [str ,Dict [int ,float ]],
config :Dict [str ,float ],
)->Dict [int ,float ]:
    """Combine precomputed normalized feature maps with a weight config.

    Single implementation shared by ``_apply_weight_config`` (live/backtest)
    and analyze_ensemble / analyze_vote validation so the score formula
    cannot drift between production and analysis.
    """
    freq =features ["freq"]
    omission =features ["omission"]
    momentum =features ["momentum"]
    pair =features ["pair"]
    zone =features ["zone"]

    w_freq =float (config .get ("w_freq",0.45 ))
    w_omit =float (config .get ("w_omit",0.35 ))
    w_mom =float (config .get ("w_mom",0.20 ))
    w_pair =float (config .get ("w_pair",0.00 ))
    w_zone =float (config .get ("w_zone",0.00 ))

    return {
    n :(
    freq [n ]*w_freq 
    +omission [n ]*w_omit 
    +momentum [n ]*w_mom 
    +pair [n ]*w_pair 
    +zone [n ]*w_zone 
    )
    for n in _m_constants.ALL_NUMBERS 
    }


def _apply_weight_config (
draws :List [List [int ]],
config :Dict [str ,float ],
reason :str ,
feature_cache :Optional [Dict [int ,Dict [str ,Dict [int ,float ]]]]=None ,
diagnostics :Optional [Dict [str ,object ]]=None ,
)->Tuple [List [Tuple [int ,int ,float ,str ]],int ,float ,Dict [int ,float ]]:
    """Weighted strategy over newest-first history (``draws[0]`` = latest draw).

    ``feature_cache`` optionally maps a window size to precomputed feature maps
    for the same newest-first history, so multiple strategies / configs on one
    issue share the feature work without changing results.
    """
    window_size =int (config .get ("window",80 ))
    if feature_cache is not None and window_size in feature_cache :
        features =feature_cache [window_size ]
    else :
        features =_compute_feature_maps (draws ,window_size )
        if feature_cache is not None :
            feature_cache [window_size ]=features 

    scores =_weighted_score_map (features ,config )

    main_picks =_pick_top_six (scores ,reason ,diagnostics =diagnostics )
    main_set ={n for n ,_ ,_ ,_ in main_picks }
    special_candidates =[(n ,s )for n ,s in sorted (scores .items (),key =lambda x :(-x [1 ],x [0 ]))if n not in main_set ]
    if not special_candidates :
        special_candidates =[(n ,s )for n ,s in sorted (scores .items (),key =lambda x :(-x [1 ],x [0 ]))]
    special_number ,special_score =special_candidates [0 ]
    return main_picks ,special_number ,special_score ,scores 


_MINING_STATE = threading.local()


def _mining_session_state():
    return getattr(_MINING_STATE, "state", None)


@contextmanager
def mining_cache_session():
    """Reuse per-issue features and candidate outcomes across nested history prefixes.

    Only active while a caller (the historical backtest) evaluates many nested
    ``draws[:i]`` prefixes of one immutable draw sequence. Outside a session the
    same code runs with an ephemeral per-call cache, so results are unchanged.
    """
    state = getattr(_MINING_STATE, "state", None)
    if state is None:
        state = {"depth": 0, "features": {}, "outcomes": {}}
        _MINING_STATE.state = state
    state["depth"] += 1
    try:
        yield state
    finally:
        state["depth"] -= 1
        if state["depth"] <= 0:
            _MINING_STATE.state = None


def _candidate_signature(cfg: Dict[str, float]) -> Tuple[Tuple[str, float], ...]:
    return tuple(sorted((str(key), float(value)) for key, value in cfg.items()))


def _best_alternative_number(
    score_map: Dict[int, float],
    excluded: set,
) -> int:
    """Highest-ranked number not in ``excluded`` (fallback: overall top)."""
    best_n = None
    best_key = None
    fallback_n = None
    fallback_key = None
    for n, s in score_map.items():
        key = (-s, n)
        if fallback_key is None or key < fallback_key:
            fallback_key = key
            fallback_n = n
        if n in excluded:
            continue
        if best_key is None or key < best_key:
            best_key = key
            best_n = n
    return fallback_n if best_n is None else best_n


def _mining_outcome(
    score_map: Dict[int, float],
    winning_main: set,
    winning_special: int,
) -> Tuple[int, int]:
    """Hit counts for one (issue, candidate) score map."""
    picks = _pick_top_six(score_map, "规律挖掘")
    picked_main = [n for n, _, _, _ in picks]
    main_set = set(picked_main)
    special = _best_alternative_number(score_map, main_set)
    hit_count = len([n for n in picked_main if n in winning_main])
    special_hit = 1 if int(special) == winning_special else 0
    return hit_count, special_hit


def _feature_records_for_mining (
parsed_main :List [List [int ]],
start :int ,
end :int ,
windows :Sequence [int ],
issue_keys :Optional [Sequence [str ]]=None ,
state :Optional [Dict [str ,object ]]=None ,
only_indices :Optional [set ]=None ,
)->list [tuple ]:
    """Compute normalized feature maps per (issue, window) and flatten to rows.

    Feature maps depend only on the history window, not on the weight config,
    so they are computed once per (issue, window) and reused by all configs
    sharing that window. Inside a :func:`mining_cache_session` the maps are
    also reused across nested history prefixes of the same draw sequence.
    """
    min_history =20
    records :list [tuple ]=[]
    shared_cache =state ["features"]if state is not None and issue_keys is not None else None
    feature_cache :Dict [Tuple [int ,int ],Dict [str ,Dict [int ,float ]]]={}
    for i in range (start ,end ):
        if only_indices is not None and i not in only_indices :
            continue
        for w in windows :
            hist_start =max (0 ,i -w )
            history_desc =[parsed_main [j ]for j in range (i -1 ,hist_start -1 ,-1 )]
            if len (history_desc )<min_history :
                continue
            features =None
            shared_key =(str (issue_keys [i ]),int (w ))if shared_cache is not None else None
            if shared_cache is not None :
                features =shared_cache .get (shared_key )
            else :
                key =(i ,len (history_desc ))
                features =feature_cache .get (key )
            if features is None :
                features =_compute_feature_maps (history_desc ,w )
                if shared_cache is not None :
                    shared_cache [shared_key ]=features
                else :
                    feature_cache [key ]=features
            freq =features ["freq"]
            omission =features ["omission"]
            momentum =features ["momentum"]
            pair =features ["pair"]
            zone =features ["zone"]
            for n in _m_constants .ALL_NUMBERS :
                records .append ((i ,w ,n ,freq [n ],omission [n ],momentum [n ],pair [n ],zone [n ]))
    return records


def _finalize_fold_scores (accum :dict ,folds :int ):
    """Flatten per-fold accumulators: 1-D for folds=1, otherwise a matrix."""
    matrix =[
    [cell [0 ]/cell [1 ]if cell [1 ]else -1.0 for cell in cells ]
    for cells in accum .values ()
    ]
    if folds <=1 :
        return [row [0 ]for row in matrix ]
    return matrix 


def _duckdb_candidate_scores (
rows :Sequence [sqlite3 .Row ],
candidates :List [Dict [str ,float ]],
min_history :int =20 ,
eval_span :int =500 ,
folds :int =1 ,
):
    """Vectorized candidate scoring via DuckDB with a two-tier outcome path.

    DuckDB computes the weighted score for every (issue, config, number) and
    ranks numbers inside each (issue, config) partition. Pairs whose
    unconstrained top-6 satisfies the greedy parity/zone/sum rules are resolved
    entirely in SQL; only boundary pairs fall back to the exact Python
    selection reference. Inside a :func:`mining_cache_session`, per-(issue,
    candidate) outcomes are cached so nested history prefixes only score new
    issues; the fold aggregation replays the original accumulation order.
    """
    import duckdb
    import pandas as pd

    parsed_main =[json .loads (r ["numbers_json"])for r in rows ]
    parsed_special =[int (r ["special_number"])for r in rows ]
    winning_sets =[set (numbers )for numbers in parsed_main ]
    start =max (min_history ,len (rows )-eval_span )
    windows =sorted ({int (c ["window"])for c in candidates })
    n_folds =max (1 ,folds )
    span =max (1 ,len (rows )-start )
    accum ={k :[[0.0 ,0 ]for _ in range (n_folds )]for k in range (len (candidates ))}

    state =_mining_session_state ()
    issue_keys =None
    if state is not None :
        try :
            keys =[str (r ["issue_no"])for r in rows ]
        except (KeyError ,IndexError ,TypeError ):
            keys =None
        if keys is not None and len (set (keys ))==len (keys ):
            issue_keys =keys
    if state is None or issue_keys is None :
        state ={"features":{},"outcomes":{}}
        issue_keys =[f"#{i}"for i in range (len (rows ))]

    outcomes =state ["outcomes"]
    signatures =[_candidate_signature (c )for c in candidates ]
    needed_pairs =[
    (i ,cid )
    for i in range (start ,len (rows ))
    for cid in range (len (candidates ))
    if (issue_keys [i ],signatures [cid ])not in outcomes
    ]

    def _capture (row_i :int ,cid :int ,score_map :Dict [int ,float ])->None :
        cache_key =(issue_keys [row_i ],signatures [cid ])
        if cache_key in outcomes :
            return 
        outcomes [cache_key ]=_mining_outcome (score_map ,winning_sets [row_i ],parsed_special [row_i ])

    if needed_pairs :
        missing_issues ={i for i ,_ in needed_pairs }
        records =_feature_records_for_mining (
        parsed_main ,
        start ,
        len (rows ),
        windows ,
        issue_keys =issue_keys ,
        state =state ,
        only_indices =missing_issues ,
        )
        df_features =pd .DataFrame (
        records ,columns =["i","w","n","freq","omit","mom","pair","zone"]
        )
        df_configs =pd .DataFrame (
        [
        {
        "cid":k ,
        "window":int (c ["window"]),
        "w_freq":float (c ["w_freq"]),
        "w_omit":float (c ["w_omit"]),
        "w_mom":float (c ["w_mom"]),
        "w_pair":float (c ["w_pair"]),
        "w_zone":float (c ["w_zone"]),
        "bonus":float (c ["special_bonus"]),
        }
        for k ,c in enumerate (candidates )
        ]
        )
        df_needed =pd .DataFrame (needed_pairs ,columns =["i","cid"])
        df_wins =pd .DataFrame (
        [(i ,int (n ))for i in missing_issues for n in parsed_main [i ]],
        columns =["i","win_n"],
        )
        con =duckdb .connect ()
        try :
            con .register ("features",df_features )
            con .register ("configs",df_configs )
            con .register ("needed",df_needed )
            con .register ("wins",df_wins )
            con .execute (
            """
                CREATE TEMP TABLE scores AS
                SELECT f.i, nd.cid, f.n,
                       f.freq * c.w_freq + f.omit * c.w_omit + f.mom * c.w_mom
                       + f.pair * c.w_pair + f.zone * c.w_zone AS score
                FROM features f
                JOIN configs c ON f.w = c.window
                JOIN needed nd ON nd.i = f.i AND nd.cid = c.cid
                """
            )
            con .execute (
            """
                CREATE TEMP TABLE ranked AS
                SELECT i, cid, n, score,
                       LEAST(4, (n - 1) // 10) AS zone,
                       ROW_NUMBER() OVER (
                         PARTITION BY i, cid ORDER BY score DESC, n ASC
                       ) AS rn
                FROM scores
                """
            )
            # Fast path: greedy picks ranks 1..6 without skipping exactly when
            # every prefix of length 4..6 keeps mixed parity, no zone reaches 4
            # and the top-6 sum is already inside [95, 205]; the special number
            # is then rank 7.
            con .execute (
            """
                CREATE TEMP TABLE agg AS
                SELECT r.i, r.cid,
                       SUM(CASE WHEN r.rn<=6 THEN r.n ELSE 0 END) AS sum6,
                       SUM(CASE WHEN r.rn<=6 AND (r.n % 2)=1 THEN 1 ELSE 0 END) AS odd6,
                       SUM(CASE WHEN r.rn<=5 AND (r.n % 2)=1 THEN 1 ELSE 0 END) AS odd5,
                       SUM(CASE WHEN r.rn<=4 AND (r.n % 2)=1 THEN 1 ELSE 0 END) AS odd4,
                       SUM(CASE WHEN r.rn<=6 AND r.zone=0 THEN 1 ELSE 0 END) AS z0,
                       SUM(CASE WHEN r.rn<=6 AND r.zone=1 THEN 1 ELSE 0 END) AS z1,
                       SUM(CASE WHEN r.rn<=6 AND r.zone=2 THEN 1 ELSE 0 END) AS z2,
                       SUM(CASE WHEN r.rn<=6 AND r.zone=3 THEN 1 ELSE 0 END) AS z3,
                       SUM(CASE WHEN r.rn<=6 AND r.zone=4 THEN 1 ELSE 0 END) AS z4,
                       MAX(CASE WHEN r.rn=7 THEN r.n END) AS n7
                FROM ranked r
                WHERE r.rn<=7
                GROUP BY r.i, r.cid
                """
            )
            agg_rows =con .execute (
            """
                SELECT a.i, a.cid, a.n7,
                       (a.sum6 BETWEEN 95 AND 205
                        AND a.z0<=3 AND a.z1<=3 AND a.z2<=3 AND a.z3<=3 AND a.z4<=3
                        AND a.odd4 BETWEEN 1 AND 3
                        AND a.odd5 BETWEEN 1 AND 4
                        AND a.odd6 BETWEEN 1 AND 5) AS eligible,
                       COALESCE(h.hits, 0) AS hits
                FROM agg a
                LEFT JOIN (
                    SELECT r.i, r.cid, COUNT(*) AS hits
                    FROM ranked r
                    JOIN wins w ON w.i = r.i AND w.win_n = r.n
                    WHERE r.rn <= 6
                    GROUP BY r.i, r.cid
                ) h ON h.i = a.i AND h.cid = a.cid
                """
            ).fetchall ()
            fallback_pairs :List [Tuple [int ,int ]]=[]
            for row_i ,row_cid ,n7 ,eligible ,hits in agg_rows :
                row_i =int (row_i )
                row_cid =int (row_cid )
                cache_key =(issue_keys [row_i ],signatures [row_cid ])
                if cache_key in outcomes :
                    continue 
                if eligible and n7 is not None :
                    special_hit =1 if int (n7 )==parsed_special [row_i ]else 0 
                    outcomes [cache_key ]=(int (hits ),special_hit )
                else :
                    fallback_pairs .append ((row_i ,row_cid ))
            if fallback_pairs :
                con .register ("fallback_pairs",pd .DataFrame (fallback_pairs ,columns =["i","cid"]))
                cursor =con .execute (
                """
                    SELECT r.i, r.cid, r.n, r.score
                    FROM ranked r
                    JOIN fallback_pairs fb ON fb.i = r.i AND fb.cid = r.cid
                    ORDER BY r.i, r.cid, r.n
                    """
                )
                current_key :Optional [Tuple [int ,int ]]=None 
                score_map :Dict [int ,float ]={}
                while True :
                    chunk_rows =cursor .fetchmany (20_000 )
                    if not chunk_rows :
                        break 
                    for row_i ,row_cid ,row_n ,row_score in chunk_rows :
                        key =(int (row_i ),int (row_cid ))
                        if key !=current_key :
                            if current_key is not None :
                                _capture (current_key [0 ],current_key [1 ],score_map )
                            current_key =key 
                            score_map ={}
                        score_map [int (row_n )]=float (row_score )
                if current_key is not None :
                    _capture (current_key [0 ],current_key [1 ],score_map )
        finally :
            con .close ()

    for k in range (len (candidates )):
        bonus =float (candidates [k ].get ("special_bonus",0.0 ))
        signature =signatures [k ]
        for i in range (start ,len (rows )):
            entry =outcomes .get ((issue_keys [i ],signature ))
            if entry is None :
                continue 
            hit_count ,special_hit =entry 
            fold =min (n_folds -1 ,(i -start )*n_folds //span )
            cell =accum [k ][fold ]
            cell [0 ]+=hit_count /6.0 +bonus *special_hit 
            cell [1 ]+=1 
    return _finalize_fold_scores (accum ,folds )


def _python_candidate_scores (
rows :Sequence [sqlite3 .Row ],
candidates :List [Dict [str ,float ]],
min_history :int =20 ,
eval_span :int =500 ,
folds :int =1 ,
):
    """Pure-Python fallback/reference using a shared per-(issue, window) cache."""
    start =max (min_history ,len (rows )-eval_span )
    parsed_main =[json .loads (r ["numbers_json"])for r in rows ]
    parsed_special =[int (r ["special_number"])for r in rows ]
    n_folds =max (1 ,folds )
    span =max (1 ,len (rows )-start )
    windows =sorted ({int (c ["window"])for c in candidates })
    features :Dict [Tuple [int ,int ],Optional [Dict [str ,Dict [int ,float ]]]]={}
    for i in range (start ,len (rows )):
        for w in windows :
            hist_start =max (0 ,i -w )
            history_desc =[parsed_main [j ]for j in range (i -1 ,hist_start -1 ,-1 )]
            if len (history_desc )<min_history :
                features [(i ,w )]=None 
            else :
                features [(i ,w )]=_compute_feature_maps (history_desc ,w )

    accum ={k :[[0.0 ,0 ]for _ in range (n_folds )]for k in range (len (candidates ))}
    for k ,cfg in enumerate (candidates ):
        w =int (cfg ["window"])
        w_freq =float (cfg ["w_freq"])
        w_omit =float (cfg ["w_omit"])
        w_mom =float (cfg ["w_mom"])
        w_pair =float (cfg ["w_pair"])
        w_zone =float (cfg ["w_zone"])
        bonus =float (cfg .get ("special_bonus",0.0 ))
        for i in range (start ,len (rows )):
            feat =features .get ((i ,w ))
            if feat is None :
                continue 
            freq ,omission ,momentum =feat ["freq"],feat ["omission"],feat ["momentum"]
            pair ,zone =feat ["pair"],feat ["zone"]
            score_map ={
            n :freq [n ]*w_freq +omission [n ]*w_omit +momentum [n ]*w_mom 
            +pair [n ]*w_pair +zone [n ]*w_zone 
            for n in _m_constants.ALL_NUMBERS 
            }
            picks =_pick_top_six (score_map ,"规律挖掘")
            picked_main =[n for n ,_ ,_ ,_ in picks ]
            main_set =set (picked_main )
            special_candidates =[
            (n ,s )
            for n ,s in sorted (score_map .items (),key =lambda x :(-x [1 ],x [0 ]))
            if n not in main_set 
            ]
            if not special_candidates :
                special_candidates =sorted (score_map .items (),key =lambda x :(-x [1 ],x [0 ]))
            special =special_candidates [0 ][0 ]
            win_main =set (parsed_main [i ])
            hit_count =len ([n for n in picked_main if n in win_main ])
            special_hit =1 if int (special )==parsed_special [i ]else 0 
            fold =min (n_folds -1 ,(i -start )*n_folds //span )
            cell =accum [k ][fold ]
            cell [0 ]+=hit_count /6.0 +bonus *special_hit 
            cell [1 ]+=1 
    return _finalize_fold_scores (accum ,folds )


def _select_mined_config (
candidates :List [Dict [str ,float ]],
fold_scores :Sequence [Sequence [float ]],
folds :int ,
baseline_idx :int ,
)->Tuple [Dict [str ,float ],Dict [str ,object ]]:
    """Validate the selection procedure itself out-of-sample before adopting.

    For every validation fold f>0, pick the best candidate using only folds < f,
    then measure its excess over the default config on fold f. A mined config is
    adopted only when the mean out-of-sample gain is significantly positive;
    otherwise the default config is kept. This avoids adopting a noise champion
    selected by argmax over ~180 correlated candidates.
    """
    means =[sum (s )/len (s )for s in fold_scores ]
    final_pick =max (range (len (candidates )),key =lambda c :means [c ])if means else baseline_idx 
    gains :List [float ]=[]
    chosen :List [int ]=[]
    for f in range (1 ,folds ):
        train_means =[sum (s [:f ])/f for s in fold_scores ]
        pick =max (range (len (candidates )),key =lambda c :train_means [c ])
        chosen .append (pick )
        gains .append (fold_scores [pick ][f ]-fold_scores [baseline_idx ][f ])
    mean_gain =sum (gains )/len (gains )if gains else 0.0 
    gain_var =0.0 
    if len (gains )>=2 :
        gain_var =sum ((g -mean_gain )**2 for g in gains )/(len (gains )-1 )
        se =math .sqrt (gain_var /len (gains ))
        z =mean_gain /se if se >0 else (math .copysign (_m_constants.PAIRED_EXACT_Z ,mean_gain )if mean_gain else 0.0 )
    else :
        z =0.0 
    gain_std =math .sqrt (gain_var )
    # P1-1: require all OOS folds to gain in the same direction and keep fold
    # dispersion bounded; a single lucky fold must not adopt a mined config.
    stable =bool (gains )and all (g >0 for g in gains )and gain_std <=_m_constants.MINED_MAX_OOS_GAIN_STD 
    adopted =bool (mean_gain >0 and z >=_m_constants.MINED_SELECTION_Z and folds >=3 and stable )
    cfg =candidates [final_pick ]if adopted else _default_mined_config ()
    if adopted :
        verdict ="样本外显著且折间稳定，采用挖掘配置"
    elif not stable :
        verdict ="样本外折间不稳定，无样本外证据，回退默认配置"
    else :
        verdict ="无样本外证据，回退默认配置"
    diag :Dict [str ,object ]={
    "folds":folds ,
    "candidates":len (candidates ),
    "baseline_index":baseline_idx ,
    "final_pick":final_pick ,
    "final_rate":means [final_pick ]if means else 0.0 ,
    "baseline_rate":means [baseline_idx ]if means else 0.0 ,
    "mean_oos_gain":mean_gain ,
    "z":z ,
    "threshold":_m_constants.MINED_SELECTION_Z ,
    "adopted":adopted ,
    "stable":stable ,
    "oos_gain_std":gain_std ,
    "stability_threshold":_m_constants.MINED_MAX_OOS_GAIN_STD ,
    "oos_gains":[round (g ,6 )for g in gains ],
    "chosen_per_fold":chosen ,
    "verdict":verdict ,
    }
    return cfg ,diag 


def mine_pattern_result (rows :Sequence [sqlite3 .Row ])->Tuple [Dict [str ,float ],Dict [str ,object ]]:
    """Mine a config together with its walk-forward validation diagnostics."""
    if len (rows )<120 :
        return _default_mined_config (),{
        "folds":0 ,"adopted":False ,"verdict":"历史不足，使用默认配置",
        }

    candidates =_candidate_mined_configs ()
    baseline_idx =len (candidates )-1 # default config is appended last
    min_history =20 
    eval_span =min (500 ,len (rows )-min_history )
    folds =max (1 ,min (_m_constants.MINED_FOLDS ,eval_span //100 ))# at least 100 issues per fold

    # DuckDB is optional: fall back to the pure-Python path when the backend is
    # unavailable or fails for dependency/resource reasons. Unexpected data
    # errors still propagate so corrupt inputs are never silently masked.
    scoring_engine ="duckdb"
    fallback_reason =""
    try :
        scores =_duckdb_candidate_scores (rows ,candidates ,min_history ,eval_span ,folds =folds )
    except (ImportError ,ModuleNotFoundError )as exc :
        scoring_engine ,fallback_reason ="python",str (exc )
        scores =_python_candidate_scores (rows ,candidates ,min_history ,eval_span ,folds =folds )
    except Exception as exc :
        module_root =type (exc ).__module__ .split (".")[0 ]
        if module_root in ("duckdb","pandas","pyarrow")or isinstance (exc ,MemoryError ):
            scoring_engine ="python"
            fallback_reason =f"{type (exc ).__name__ }: {exc }"
            _m_constants.LOGGER .warning ("Mining DuckDB backend failed (%s); falling back to Python",fallback_reason )
            scores =_python_candidate_scores (rows ,candidates ,min_history ,eval_span ,folds =folds )
        else :
            raise 

            # Tolerate a 1-D return from patched/legacy scorers (single fold).
    if scores and not isinstance (scores [0 ],(list ,tuple )):
        scores =[[float (s )]for s in scores ]
        folds =1 
    cfg ,diag =_select_mined_config (candidates ,scores ,folds ,baseline_idx )
    diag ["eval_issues"]=eval_span 
    diag ["scoring_engine"]=scoring_engine 
    diag ["candidate_version"]=_m_constants.MINED_CANDIDATE_VERSION 
    if fallback_reason :
        diag ["fallback_reason"]=fallback_reason 
    return cfg ,diag 


def mine_pattern_config_from_rows (rows :Sequence [sqlite3 .Row ])->Dict [str ,float ]:
    """Compatibility wrapper returning only the selected config."""
    return mine_pattern_result (rows )[0 ]


def mined_config_for_history (rows :Sequence [sqlite3 .Row ],with_diagnostics :bool =False )->object :
    refit_count =(len (rows )//_m_constants.MINED_CONFIG_REBUILD_INTERVAL )*_m_constants.MINED_CONFIG_REBUILD_INTERVAL 
    if refit_count <120 :
        result :Tuple [Dict [str ,float ],Dict [str ,object ]]=(
        _default_mined_config (),
        {"folds":0 ,"adopted":False ,"verdict":"历史不足，使用默认配置"},
        )
    else :
        result =mine_pattern_result (rows [:refit_count ])
    return result if with_diagnostics else result [0 ]


def _mined_refit_boundary (rows :Sequence [sqlite3 .Row ])->Tuple [int ,str ]:
    """Return (training length, through_issue) for the shared 50-issue bucket.

    Both live prediction and backtest use the same rule: train on the first
    ``(len(rows)//50)*50`` draws, so a config is refit only when a new draw
    crosses a 50-issue boundary.
    """
    refit_count =(len (rows )//_m_constants.MINED_CONFIG_REBUILD_INTERVAL )*_m_constants.MINED_CONFIG_REBUILD_INTERVAL 
    through_issue =""
    if refit_count >0 :
        row =rows [refit_count -1 ]
        try :
            through_issue =str (row ["issue_no"])
        except (KeyError ,IndexError ,TypeError ):
            through_issue =""
    return refit_count ,through_issue 


def ensure_mined_pattern_config (conn :DatabaseConnection ,force :bool =False )->Dict [str ,float ]:
    rows =_m_queries._draws_ordered_asc (conn )
    refit_count ,through_issue =_mined_refit_boundary (rows )
    cache_meta ={
    "through_issue":through_issue ,
    "refit_count":refit_count ,
    "candidate_version":_m_constants.MINED_CANDIDATE_VERSION ,
    "key":_m_constants.MINED_CONFIG_KEY ,
    }
    if not force :
        cached =_m_queries.get_model_state (conn ,_m_constants.MINED_CONFIG_KEY )
        if cached :
            try :
                obj =json .loads (cached )
                if (
                isinstance (obj ,dict )
                and obj .get ("through_issue")==through_issue 
                and obj .get ("refit_count")==refit_count 
                and obj .get ("candidate_version")==_m_constants.MINED_CANDIDATE_VERSION 
                and obj .get ("key")==_m_constants.MINED_CONFIG_KEY 
                ):
                    cfg =obj .get ("config")
                    if isinstance (cfg ,dict ):
                        return cfg 
            except (TypeError ,ValueError ):
                pass 

    if refit_count <120 :
        cfg =_default_mined_config ()
        diag :Dict [str ,object ]={
        "folds":0 ,
        "adopted":False ,
        "verdict":"历史不足，使用默认配置",
        "training_issues":refit_count ,
        }
    else :
        try :
            result =mined_config_for_history (rows ,with_diagnostics =True )
            if isinstance (result ,tuple ):
                cfg ,diag =result 
            else :# patched/legacy shim returning only the config
                cfg ,diag =result ,{}
            if not isinstance (diag ,dict ):
                diag ={}
        except Exception as exc :
            _m_constants.LOGGER .warning ("Mining failed (%s); using default config",exc )
            cfg =_default_mined_config ()
            diag ={
            "folds":0 ,
            "adopted":False ,
            "verdict":f"挖掘失败，回退默认配置: {type (exc ).__name__ }: {exc }",
            "training_issues":refit_count ,
            "error":f"{type (exc ).__name__ }: {exc }",
            }
    _m_queries.set_model_state (
    conn ,
    _m_constants.MINED_CONFIG_KEY ,
    json .dumps (
    {**cache_meta ,"config":cfg ,"diagnostics":diag },
    ensure_ascii =False ,
    ),
    )
    conn .maybe_commit ()
    return cfg 


def cached_mined_config (conn :DatabaseConnection )->Dict [str ,float ]:
    """Read the last persisted mining config without recomputing (read-only)."""
    cached =_m_queries.get_model_state (conn ,_m_constants.MINED_CONFIG_KEY )
    if cached :
        try :
            obj =json .loads (cached )
            cfg =obj .get ("config")if isinstance (obj ,dict )else None 
            if isinstance (cfg ,dict ):
                return {**_default_mined_config (),**cfg }
        except (TypeError ,ValueError ):
            pass 
    return _default_mined_config ()


def mining_diagnostics (conn :DatabaseConnection )->Dict [str ,object ]:
    """Cached walk-forward diagnostics from the last config mining run."""
    cached =_m_queries.get_model_state (conn ,_m_constants.MINED_CONFIG_KEY )
    if not cached :
        return {}
    try :
        obj =json .loads (cached )
        diag =obj .get ("diagnostics")if isinstance (obj ,dict )else None 
        return diag if isinstance (diag ,dict )else {}
    except (TypeError ,ValueError ):
        return {}


def _rank_vote_score (score_maps :Sequence [Dict [int ,float ]])->Dict [int ,float ]:
    """Live ensemble rule: Borda full-rank vote (single implementation shared)."""
    return _vote_score_by_rule (score_maps ,"borda_full")


def _softmax_weights (values :Dict [str ,float ])->Dict [str ,float ]:
    if not values :
        return {}
    peak =max (values .values ())
    exps ={key :math .exp (value -peak )for key ,value in values .items ()}
    total =sum (exps .values ())
    return {key :value /total for key ,value in exps .items ()}


def _percentile_rank_map (score_map :Dict [int ,float ])->Dict [int ,float ]:
    items =sorted (score_map .items (),key =lambda x :(-x [1 ],x [0 ]))
    if not items :
        return {}
    ranks :Dict [int ,float ]={}
    index =0 
    while index <len (items ):
        end =index +1 
        while end <len (items )and abs (items [end ][1 ]-items [index ][1 ])<1e-12 :
            end +=1 
        average_rank =(index +end -1 )/2.0 
        value =1.0 -average_rank /(len (items )-1 )if len (items )>1 else 1.0 
        for item in items [index :end ]:
            ranks [item [0 ]]=value 
        index =end 
    return ranks 


def _rank_correlation (left :Dict [int ,float ],right :Dict [int ,float ])->float :
    numbers =[n for n in _m_constants.ALL_NUMBERS if n in left and n in right ]
    if len (numbers )<2 :
        return 0.0 
    left_mean =sum (left [n ]for n in numbers )/len (numbers )
    right_mean =sum (right [n ]for n in numbers )/len (numbers )
    left_var =sum ((left [n ]-left_mean )**2 for n in numbers )
    right_var =sum ((right [n ]-right_mean )**2 for n in numbers )
    if left_var <=1e-12 or right_var <=1e-12 :
        return 0.0 
    covariance =sum ((left [n ]-left_mean )*(right [n ]-right_mean )for n in numbers )
    return covariance /math .sqrt (left_var *right_var )


ADAPTIVE_VARIANCE_COEF =0.15 


ADAPTIVE_CONSENSUS_COEF =0.05 


ADAPTIVE_CONSENSUS_THRESHOLD =0.60 


def _adaptive_performance_history (
conn :DatabaseConnection ,
target_issue :str ,
)->Dict [str ,Dict [str ,List [float ]]]:
    """Reviewed main/special histories per expert, most recent first.

    P1-3: uses the composite ``(draw_date, issue_no)`` order so two draws on
    the same date neither mask each other nor leak future issues.
    """
    placeholders =",".join ("?"for _ in _m_constants.ADAPTIVE_EXPERT_IDS )
    target =conn .execute (
    "SELECT draw_date FROM draws WHERE issue_no = ?",
    (target_issue ,),
    ).fetchone ()
    params :List [object ]=list (_m_constants.ADAPTIVE_EXPERT_IDS )
    date_filter =""
    if target :
        date_filter ="AND (d.draw_date < ? OR (d.draw_date = ? AND r.issue_no < ?))"
        params .extend ((str (target ["draw_date"]),str (target ["draw_date"]),target_issue ))
    params .append (_m_constants.ADAPTIVE_PERFORMANCE_WINDOW )
    rows =conn .execute (
    f"""
        WITH ranked AS (
          SELECT r.strategy, r.hit_rate, COALESCE(r.special_hit, 0) AS special_hit,
                 d.draw_date, r.issue_no,
                 ROW_NUMBER() OVER (
                   PARTITION BY r.strategy
                   ORDER BY d.draw_date DESC, r.issue_no DESC
                 ) AS recency
          FROM prediction_runs r
          JOIN draws d ON d.issue_no = r.issue_no
          WHERE r.status = 'REVIEWED'
            AND r.strategy IN ({placeholders })
            {date_filter }
        )
        SELECT strategy, hit_rate, special_hit, draw_date, issue_no
        FROM ranked
        WHERE recency <= ?
        """,
    params ,
    ).fetchall ()

    # Deterministic composite sort; issue_sort_key guards zero-padding widths.
    rows =sorted (
    rows ,
    key =lambda row :(
    str (row ["draw_date"]),
    _m_domain.issue_sort_key (str (row ["issue_no"]))or -1 ,
    str (row ["issue_no"]),
    ),
    reverse =True ,
    )
    history :Dict [str ,Dict [str ,List [float ]]]={
    "main":{strategy :[]for strategy in _m_constants.ADAPTIVE_EXPERT_IDS },
    "special":{strategy :[]for strategy in _m_constants.ADAPTIVE_EXPERT_IDS },
    }
    for row in rows :
        strategy =str (row ["strategy"])
        if len (history ["main"][strategy ])>=_m_constants.ADAPTIVE_PERFORMANCE_WINDOW :
            continue 
        history ["main"][strategy ].append (float (row ["hit_rate"]))
        history ["special"][strategy ].append (float (row ["special_hit"]))
    return history 


def adaptive_performance_status (
history :Dict [str ,Dict [str ,List [float ]]],
)->Dict [str ,object ]:
    """P1-3: report cold-start status of adaptive performance weights."""
    counts ={strategy :len (history ["main"].get (strategy ,[]))for strategy in _m_constants.ADAPTIVE_EXPERT_IDS }
    reviewed =min (counts .values ())if counts else 0 
    enabled =reviewed >=_m_constants.ADAPTIVE_PERFORMANCE_MIN_REVIEWED 
    return {
    "enabled":enabled ,
    "reviewed_issues":reviewed ,
    "min_required":_m_constants.ADAPTIVE_PERFORMANCE_MIN_REVIEWED ,
    "note":""if enabled else "性能权重未启用，仅一致性权重（复盘样本 <30 期）",
    }


def adaptive_cold_start_report (
conn :DatabaseConnection ,
target_issue :Optional [str ]=None ,
)->Dict [str ,object ]:
    """Read-only cold-start status for the target (or latest) issue."""
    if target_issue is None :
        row =conn .execute (
        "SELECT issue_no FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1"
        ).fetchone ()
        target_issue =str (row ["issue_no"])if row else ""
    if not target_issue :
        return adaptive_performance_status (
        {"main":{s :[]for s in _m_constants.ADAPTIVE_EXPERT_IDS },"special":{s :[]for s in _m_constants.ADAPTIVE_EXPERT_IDS }}
        )
    return adaptive_performance_status (_adaptive_performance_history (conn ,target_issue ))


def _performance_logit (
values :Sequence [float ],
baseline :float ,
*,
decay :float =_m_constants.ADAPTIVE_PERFORMANCE_DECAY ,
prior :float =_m_constants.ADAPTIVE_PRIOR_STRENGTH ,
)->float :
    if not values :
        return 0.0 
    decay_weights =[decay **index for index in range (len (values ))]
    weight_sum =sum (decay_weights )
    mean =sum (weight *value for weight ,value in zip (decay_weights ,values ))/weight_sum 
    effective_n =weight_sum *weight_sum /sum (weight *weight for weight in decay_weights )
    shrunk_excess =(mean -baseline )*effective_n /(effective_n +prior )
    return max (-1.0 ,min (1.0 ,100.0 *shrunk_excess ))


def _adaptive_performance_weights_from_history (
history :Dict [str ,List [float ]],
*,
metric :str ,
decay :float =_m_constants.ADAPTIVE_PERFORMANCE_DECAY ,
prior :float =_m_constants.ADAPTIVE_PRIOR_STRENGTH ,
)->Dict [str ,float ]:
    baseline =6.0 /49.0 if metric =="main"else 1.0 /49.0 
    logits ={
    strategy :_performance_logit (
    history .get (strategy ,[]),baseline ,decay =decay ,prior =prior 
    )
    for strategy in _m_constants.ADAPTIVE_EXPERT_IDS 
    }
    return _softmax_weights (logits )


def _adaptive_performance_weights (
conn :DatabaseConnection ,
target_issue :str ,
metric :str ,
)->Dict [str ,float ]:
    histories =_adaptive_performance_history (conn ,target_issue )
    return _adaptive_performance_weights_from_history (histories [metric ],metric =metric )


def _adaptive_coherence_weights (rank_maps :Dict [str ,Dict [int ,float ]])->Dict [str ,float ]:
    if len (_m_constants.ADAPTIVE_EXPERT_IDS )<2 :
        return {strategy :1.0 /len (_m_constants.ADAPTIVE_EXPERT_IDS )for strategy in _m_constants.ADAPTIVE_EXPERT_IDS }
    coherence :Dict [str ,float ]={}
    for strategy in _m_constants.ADAPTIVE_EXPERT_IDS :
        correlations =[
        _rank_correlation (rank_maps [strategy ],rank_maps [other ])
        for other in _m_constants.ADAPTIVE_EXPERT_IDS 
        if other !=strategy 
        ]
        coherence [strategy ]=(sum (correlations )/len (correlations )+1.0 )/2.0 
    return _softmax_weights ({key :4.0 *(value -0.5 )for key ,value in coherence .items ()})


def _combine_adaptive_weights (
performance :Dict [str ,float ],
coherence :Dict [str ,float ],
beta :float =_m_constants.ADAPTIVE_COHERENCE_BETA ,
)->Dict [str ,float ]:
    mixed ={
    strategy :(1.0 -beta )*performance [strategy ]+beta *coherence [strategy ]
    for strategy in _m_constants.ADAPTIVE_EXPERT_IDS 
    }
    total =sum (mixed .values ())
    normalized ={strategy :value /total for strategy ,value in mixed .items ()}
    excess ={
    strategy :max (0.0 ,value -_m_constants.ADAPTIVE_WEIGHT_FLOOR )
    for strategy ,value in normalized .items ()
    }
    excess_total =sum (excess .values ())
    remaining =1.0 -_m_constants.ADAPTIVE_WEIGHT_FLOOR *len (_m_constants.ADAPTIVE_EXPERT_IDS )
    if excess_total <=0.0 :
        return {strategy :1.0 /len (_m_constants.ADAPTIVE_EXPERT_IDS )for strategy in _m_constants.ADAPTIVE_EXPERT_IDS }
    return {
    strategy :_m_constants.ADAPTIVE_WEIGHT_FLOOR +remaining *excess [strategy ]/excess_total 
    for strategy in _m_constants.ADAPTIVE_EXPERT_IDS 
    }


def adaptive_fusion_scores (
rank_maps :Dict [str ,Dict [int ,float ]],
weights :Dict [str ,float ],
*,
var_coef :float =ADAPTIVE_VARIANCE_COEF ,
cons_coef :float =ADAPTIVE_CONSENSUS_COEF ,
consensus_threshold :float =ADAPTIVE_CONSENSUS_THRESHOLD ,
)->Dict [int ,float ]:
    """Pure fusion scoring shared by live prediction and validation scripts."""
    scores :Dict [int ,float ]={}
    for number in _m_constants.ALL_NUMBERS :
        mean =sum (weights [s ]*rank_maps [s ][number ]for s in _m_constants.ADAPTIVE_EXPERT_IDS )
        variance =sum (
        weights [s ]*(rank_maps [s ][number ]-mean )**2 
        for s in _m_constants.ADAPTIVE_EXPERT_IDS 
        )
        consensus =sum (
        weights [s ]
        for s in _m_constants.ADAPTIVE_EXPERT_IDS 
        if rank_maps [s ][number ]>=consensus_threshold 
        )
        scores [number ]=mean -var_coef *variance +cons_coef *consensus 
    return scores 


def generate_adaptive_strategy (
conn :DatabaseConnection ,
target_issue :str ,
expert_score_maps :Dict [str ,Dict [int ,float ]],
diagnostics :Optional [Dict [str ,object ]]=None ,
)->Tuple [List [Tuple [int ,int ,float ,str ]],int ,float ,Dict [int ,float ]]:
    rank_maps ={
    strategy :_percentile_rank_map (expert_score_maps [strategy ])
    for strategy in _m_constants.ADAPTIVE_EXPERT_IDS 
    }
    histories =_adaptive_performance_history (conn ,target_issue )
    status =adaptive_performance_status (histories )
    if diagnostics is not None :
        diagnostics ["adaptive_performance"]=status 
        # P1-3: cold start uses coherence weights only, never claims full adaptation.
    beta =_m_constants.ADAPTIVE_COHERENCE_BETA if status ["enabled"]else 1.0 
    coherence =_adaptive_coherence_weights (rank_maps )
    main_weights =_combine_adaptive_weights (
    _adaptive_performance_weights_from_history (histories ["main"],metric ="main"),
    coherence ,
    beta =beta ,
    )
    special_weights =_combine_adaptive_weights (
    _adaptive_performance_weights_from_history (histories ["special"],metric ="special"),
    coherence ,
    beta =beta ,
    )

    scores =adaptive_fusion_scores (rank_maps ,main_weights )
    picked =_pick_top_six (
    scores ,
    strategy_display_label (_m_constants.ADAPTIVE_STRATEGY_ID ,adaptive_status =status ),
    diagnostics =diagnostics ,
    )
    main_set ={number for number ,_ ,_ ,_ in picked }
    special_scores ={
    number :sum (
    special_weights [strategy ]*rank_maps [strategy ][number ]
    for strategy in _m_constants.ADAPTIVE_EXPERT_IDS 
    )
    for number in _m_constants.ALL_NUMBERS 
    }
    candidates =[
    (number ,score )
    for number ,score in sorted (special_scores .items (),key =lambda x :(-x [1 ],x [0 ]))
    if number not in main_set 
    ]
    special_number ,special_score =candidates [0 ]
    return picked ,special_number ,special_score ,scores 


def _build_candidate_pools (scores :Dict [int ,float ],main6 :List [int ])->Dict [int ,List [int ]]:
    ranked =[n for n ,_ in sorted (scores .items (),key =lambda x :x [1 ],reverse =True )]
    main_unique =[]
    for n in main6 :
        if n not in main_unique :
            main_unique .append (n )

    rest =[n for n in ranked if n not in main_unique ]
    pool10 =main_unique +rest [:max (0 ,10 -len (main_unique ))]
    pool14 =main_unique +rest [:max (0 ,14 -len (main_unique ))]
    pool20 =main_unique +rest [:max (0 ,20 -len (main_unique ))]
    return {6 :main_unique [:6 ],10 :pool10 [:10 ],14 :pool14 [:14 ],20 :pool20 [:20 ]}


def _pool_hit_count (pool_numbers :Sequence [int ],winning :set [int ])->int :
    return len ([n for n in pool_numbers if n in winning ])


def _save_prediction_pools (conn :DatabaseConnection ,run_id :int ,pools :Dict [int ,List [int ]])->None :
    conn .execute ("DELETE FROM prediction_pools WHERE run_id = ?",(run_id ,))
    rows =[
    (run_id ,int (pool_size ),json .dumps (numbers ),_m_domain .utc_now ())
    for pool_size ,numbers in pools .items ()
    ]
    if rows :
        conn .executemany (
        """
            INSERT INTO prediction_pools(run_id, pool_size, numbers_json, created_at)
            VALUES (?, ?, ?, ?)
            """,
        rows ,
        )


def _ensemble_strategy (
draws :List [List [int ]],
mined_cfg :Optional [Dict [str ,float ]],
adaptive_score_map :Optional [Dict [int ,float ]]=None ,
feature_cache :Optional [Dict [int ,Dict [str ,Dict [int ,float ]]]]=None ,
diagnostics :Optional [Dict [str ,object ]]=None ,
)->Tuple [List [Tuple [int ,int ,float ,str ]],int ,float ,Dict [int ,float ]]:
    member_ids =("hot_v1","cold_rebound_v1","momentum_v1","balanced_v1")
    member_results =[
    _apply_weight_config (
    draws ,
    dict (STRATEGY_SPECS [sid ].config or {}),
    STRATEGY_SPECS [sid ].label ,
    feature_cache =feature_cache ,
    )
    for sid in member_ids 
    ]
    # P0-1: deduplicate ensemble members by config hash so a non-adopted mined
    # config (identical to balanced_v1) is not counted twice in the vote.
    seen_signatures ={
    _config_signature (dict (STRATEGY_SPECS [sid ].config or {}))for sid in member_ids 
    }
    mined =mined_cfg or _default_mined_config ()
    mined_signature =_config_signature (mined )
    if diagnostics is not None :
        diagnostics ["ensemble_member_ids"]=effective_ensemble_member_ids (mined )
    if mined_signature not in seen_signatures :
        member_results .append (
        _apply_weight_config (
        draws ,
        mined ,
        STRATEGY_SPECS ["pattern_mined_v1"].label ,
        feature_cache =feature_cache ,
        )
        )

    score_maps =[result [3 ]for result in member_results ]
    if adaptive_score_map is not None :
        score_maps .append (adaptive_score_map )

    voted =_rank_vote_score (score_maps )
    picked =_pick_top_six (voted ,"集成投票",diagnostics =diagnostics )
    main_set ={n for n ,_ ,_ ,_ in picked }
    candidates =[
    (n ,s )
    for n ,s in sorted (voted .items (),key =lambda x :(-x [1 ],x [0 ]))
    if n not in main_set 
    ]
    if not candidates :
        candidates =sorted (voted .items (),key =lambda x :(-x [1 ],x [0 ]))
    special_number ,special_score =candidates [0 ]
    return picked ,special_number ,special_score ,voted 


def generate_strategy (
draws :List [List [int ]],
strategy :str ,
mined_config :Optional [Dict [str ,float ]]=None ,
adaptive_score_map :Optional [Dict [int ,float ]]=None ,
feature_cache :Optional [Dict [int ,Dict [str ,Dict [int ,float ]]]]=None ,
diagnostics :Optional [Dict [str ,object ]]=None ,
)->Tuple [List [Tuple [int ,int ,float ,str ]],int ,float ,Dict [int ,float ]]:
    spec =get_strategy_spec (strategy )
    if spec .kind =="weighted":
        cfg =(
        (mined_config or _default_mined_config ())
        if spec .uses_mined 
        else dict (spec .config or {})
        )
        return _apply_weight_config (
        draws ,cfg ,spec .label ,feature_cache =feature_cache ,diagnostics =diagnostics 
        )
    if spec .kind =="ensemble":
        return _ensemble_strategy (
        draws ,mined_config ,feature_cache =feature_cache ,diagnostics =diagnostics 
        )
    if spec .kind =="adaptive_ensemble":
        if adaptive_score_map is None :
            raise ValueError ("Adaptive ensemble strategy requires the adaptive expert score map")
        return _ensemble_strategy (
        draws ,
        mined_config ,
        adaptive_score_map =adaptive_score_map ,
        feature_cache =feature_cache ,
        diagnostics =diagnostics ,
        )
    if spec .kind =="adaptive":
        raise ValueError (
        "coherence_adaptive_v3 requires generate_adaptive_strategy with expert score maps"
        )
    raise ValueError (f"Unsupported strategy kind for {strategy }: {spec .kind }")


def _vote_score_by_rule (score_maps :Sequence [Dict [int ,float ]],rule :str )->Dict [int ,float ]:
    """Aggregate equal-weight member score maps into votes under `rule`.

    Single implementation of every candidate aggregation rule; live ensemble
    uses ``borda_full`` via ``_rank_vote_score`` and analyze_vote.py imports
    this helper.
    """
    votes ={n :0.0 for n in _m_constants.ALL_NUMBERS }
    for scores in score_maps :
        if rule =="mean_score":
            norm =_normalize (scores )
            for n in _m_constants.ALL_NUMBERS :
                votes [n ]+=norm [n ]
            continue 
        ranked =sorted (scores .items (),key =lambda x :x [1 ],reverse =True )
        for rank ,(n ,_ )in enumerate (ranked ):
            if rule =="borda_full":
                votes [n ]+=float (49 -rank )
            elif rule .startswith ("top"):
                k =int (rule [3 :])
                if rank <k :
                    votes [n ]+=float (k -rank )
            elif rule =="reciprocal":
                votes [n ]+=1.0 /(1.0 +rank )
    return _normalize (votes )
