"""marksix.services — generated from the former marksix_local.py monolith."""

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
from typing import Any, Dict, List, Optional, Sequence, Tuple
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

from marksix import diagnostics as _m_diagnostics

from marksix import domain as _m_domain

from marksix import queries as _m_queries

from marksix import sources as _m_sources

from marksix import strategies as _m_strategies


def upsert_draw (conn :DatabaseConnection ,record :_m_domain.DrawRecord ,source :str )->str :
    _m_domain.validate_draw_record (record )
    now =_m_domain.utc_now ()
    existing =conn .execute ("SELECT issue_no FROM draws WHERE issue_no = ?",(record .issue_no ,)).fetchone ()
    if existing :
        conn .execute (
        """
            UPDATE draws
            SET draw_date = ?, numbers_json = ?, special_number = ?, source = ?, updated_at = ?
            WHERE issue_no = ?
            """,
        (record .draw_date ,json .dumps (record .numbers ),record .special_number ,source ,now ,record .issue_no ),
        )
        return "updated"
    conn .execute (
    """
        INSERT INTO draws(issue_no, draw_date, numbers_json, special_number, source, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
    (record .issue_no ,record .draw_date ,json .dumps (record .numbers ),record .special_number ,source ,now ,now ),
    )
    return "inserted"


def sync_from_records (conn :DatabaseConnection ,records :List [_m_domain.DrawRecord ],source :str )->Tuple [int ,int ,int ]:
    if records :
        date_counts :Dict [str ,int ]={}
        for r in records :
            if r .draw_date :
                date_counts [r .draw_date ]=date_counts .get (r .draw_date ,0 )+1 
        dup_dates =sorted (date for date ,count in date_counts .items ()if count >1 )
        if dup_dates :
            print (
            f"Warning: {source } contains duplicate draw dates "
            f"({len (dup_dates )}): {', '.join (dup_dates [:10 ])}"
            )
        latest_existing =conn .execute (
        "SELECT issue_no FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1"
        ).fetchone ()
        latest_incoming =max (records ,key =lambda r :_m_domain.issue_sort_key (r .issue_no )or -1 )
        if latest_existing :
            existing_key =_m_domain.issue_sort_key (str (latest_existing ["issue_no"]))
            incoming_key =_m_domain.issue_sort_key (latest_incoming .issue_no )
            if existing_key is not None and incoming_key is not None and incoming_key <existing_key :
                print (
                f"Warning: {source } latest issue {latest_incoming .issue_no } is behind "
                f"database latest {latest_existing ['issue_no']}."
                )
    inserted ,updated =0 ,0 
    for r in records :
        result =upsert_draw (conn ,r ,source )
        if result =="inserted":
            inserted +=1 
        else :
            updated +=1 
    conn .maybe_commit ()
    return len (records ),inserted ,updated 


def audit_issue_continuity (conn :DatabaseConnection )->Dict [str ,object ]:
    """Full-dataset issue integrity audit (format/order/continuity/quality).

    Read-only. Complements ``audit_legacy_tables`` (SQL row invariants) with
    sequence-level checks that are awkward in pure SQL: per-year continuity,
    issue/date ordering, year-prefix vs draw-date consistency, duplicate draw
    dates and canonical number order. Returns a JSON-ready report; a healthy
    database yields an empty ``anomalies`` list.
    """
    rows =conn .execute (
    "SELECT issue_no, draw_date, numbers_json, special_number FROM draws "
    "ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall ()
    anomalies :List [str ]=[]
    issue_counts :Dict [str ,int ]={}
    date_map :Dict [str ,List [str ]]={}
    by_year :Dict [str ,List [int ]]={}
    prev_key :Optional [int ]=None 
    prev_date =""
    invalid_format =0 
    order_violations =0 
    date_order_violations =0 
    year_mismatches =0 
    invalid_numbers =0 
    non_canonical_order =0 
    first_issue =""
    last_issue =""
    for row in rows :
        issue =str (row ["issue_no"])
        date_text =str (row ["draw_date"]or "")
        if not first_issue :
            first_issue =issue 
        last_issue =issue 
        parsed =_m_domain.parse_issue (issue )
        if parsed is None :
            invalid_format +=1 
            anomalies .append (f"{issue }: invalid issue format")
            continue 
        year_s ,seq ,_ =parsed 
        by_year .setdefault (year_s ,[]).append (seq )
        issue_counts [issue ]=issue_counts .get (issue ,0 )+1 
        if date_text :
            date_map .setdefault (date_text ,[]).append (issue )
            date_year =date_text [:4 ]
            if len (year_s )==2 and date_year .isdigit ()and int (date_year )%100 !=int (year_s ):
                year_mismatches +=1 
                anomalies .append (f"{issue }: year prefix {year_s } mismatches draw date {date_text }")
        key =_m_domain.issue_sort_key (issue )
        if key is not None :
            if prev_key is not None and key <=prev_key :
                order_violations +=1 
                anomalies .append (f"{issue }: issue order violation (previous sort key {prev_key })")
            prev_key =key 
        if prev_date and date_text and date_text <prev_date :
            date_order_violations +=1 
            anomalies .append (f"{issue }: draw date {date_text } earlier than previous {prev_date }")
        if date_text :
            prev_date =date_text 
        try :
            numbers =[int (x )for x in json .loads (row ["numbers_json"])]
            special =int (row ["special_number"])
        except (TypeError ,ValueError ):
            numbers ,special =[],0 
        if (
        len (numbers )!=6 
        or len (set (numbers ))!=6 
        or any (not (1 <=n <=49 )for n in numbers )
        or not (1 <=special <=49 )
        or special in numbers 
        ):
            invalid_numbers +=1 
            anomalies .append (f"{issue }: invalid numbers/special")
        elif numbers !=sorted (numbers ):
            non_canonical_order +=1 
    dup_issues =sorted (issue for issue ,count in issue_counts .items ()if count >1 )
    for issue in dup_issues :
        anomalies .append (f"{issue }: duplicate issue ({issue_counts [issue ]} rows)")
    dup_dates ={date :issues for date ,issues in sorted (date_map .items ())if len (issues )>1 }
    for date ,issues in dup_dates .items ():
        anomalies .append (f"{date }: duplicate draw date ({', '.join (issues )})")
    missing_by_year :Dict [str ,List [int ]]={}
    for year in sorted (by_year ):
        seqs =sorted (by_year [year ])
        present =set (seqs )
        missing =[seq for seq in range (1 ,max (seqs )+1 )if seq not in present ]
        if missing :
            missing_by_year [year ]=missing 
        for seq in missing :
            anomalies .append (f"{year }/{seq :03d}: missing issue")
    return {
    "total":len (rows ),
    "first_issue":first_issue ,
    "last_issue":last_issue ,
    "anomalies":anomalies ,
    "stats":{
    "invalid_issue_format":invalid_format ,
    "duplicate_issues":dup_issues ,
    "duplicate_draw_dates":dup_dates ,
    "missing_issues_by_year":missing_by_year ,
    "issue_order_violations":order_violations ,
    "date_order_violations":date_order_violations ,
    "year_prefix_mismatches":year_mismatches ,
    "invalid_number_records":invalid_numbers ,
    "non_canonical_number_order":non_canonical_order ,
    },
    }


def prune_stale_pending_runs (conn :DatabaseConnection ,target_issue :str )->int :
    """Drop PENDING runs superseded by ``target_issue`` (e.g. year-end rollover).

    Only parseable issue numbers strictly older than the active target are
    pruned; REVIEWED history and future issues are never touched.
    """
    target_key =_m_domain.issue_sort_key (target_issue )
    if target_key is None :
        return 0 
    stale_ids :List [int ]=[]
    for row in conn .execute (
    "SELECT id, issue_no FROM prediction_runs WHERE status = 'PENDING'"
    ).fetchall ():
        key =_m_domain.issue_sort_key (str (row ["issue_no"]))
        if key is not None and key <target_key :
            stale_ids .append (int (row ["id"]))
    if not stale_ids :
        return 0 
    placeholders =",".join ("?"for _ in stale_ids )
    conn .execute (f"DELETE FROM prediction_picks WHERE run_id IN ({placeholders })",stale_ids )
    conn .execute (f"DELETE FROM prediction_pools WHERE run_id IN ({placeholders })",stale_ids )
    conn .execute (f"DELETE FROM prediction_runs WHERE id IN ({placeholders })",stale_ids )
    return len (stale_ids )


def generate_predictions (conn :DatabaseConnection ,issue_no :Optional [str ]=None )->str :
    row =conn .execute (
    "SELECT issue_no, draw_date FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1"
    ).fetchone ()
    if not row :
        raise RuntimeError ("No draws found. Run sync/bootstrap first.")
    latest_issue =str (row ["issue_no"])
    target_issue =issue_no or _m_domain.next_issue (latest_issue ,str (row ["draw_date"]))
    as_of_rows =_m_queries.load_draw_rows_before_issue (conn ,target_issue )
    # Strategy functions require newest-first history (draws[0] = latest draw).
    raw_rows =as_of_rows [-200 :]
    draws =[json .loads (r ["numbers_json"])for r in reversed (raw_rows )]
    if len (draws )<20 :
        raise RuntimeError ("Need at least 20 draws to generate predictions.")
    latest_key =_m_domain.issue_sort_key (latest_issue )
    target_key =_m_domain.issue_sort_key (target_issue )
    prune_stale_pending_runs (conn ,target_issue )
    if latest_key is not None and target_key is not None and target_key <=latest_key :
        mined_cfg =_m_strategies.mined_config_for_history (as_of_rows )
    else :
        mined_cfg =_m_strategies.ensure_mined_pattern_config (conn ,force =False )
    issue_feature_cache :Dict [int ,Dict [str ,Dict [int ,float ]]]={}

    expert_score_maps :Dict [str ,Dict [int ,float ]]={}
    for strategy in _m_constants.STRATEGY_IDS :
        now =_m_domain.utc_now ()
        existing =conn .execute (
        "SELECT id, status FROM prediction_runs WHERE issue_no = ? AND strategy = ?",
        (target_issue ,strategy ),
        ).fetchone ()
        if existing and str (existing ["status"])=="REVIEWED":
            if strategy in _m_constants.ADAPTIVE_EXPERT_IDS :
                expert_score_maps [strategy ]=_m_strategies.generate_strategy (
                draws ,
                strategy ,
                mined_config =mined_cfg ,
                feature_cache =issue_feature_cache ,
                )[3 ]
            elif strategy ==_m_constants.ADAPTIVE_STRATEGY_ID :
                expert_score_maps [strategy ]=_m_strategies.generate_adaptive_strategy (
                conn ,
                target_issue ,
                expert_score_maps ,
                )[3 ]
            continue 
        if existing :
            run_id =existing ["id"]
            conn .execute (
            """
                UPDATE prediction_runs
                SET status='PENDING', hit_count=NULL, hit_rate=NULL,
                    hit_count_10=NULL, hit_rate_10=NULL,
                    hit_count_14=NULL, hit_rate_14=NULL,
                    hit_count_20=NULL, hit_rate_20=NULL,
                    special_hit=NULL, reviewed_at=NULL, created_at=?
                WHERE id=?
                """,
            (now ,run_id ),
            )
            conn .execute ("DELETE FROM prediction_picks WHERE run_id = ?",(run_id ,))
        else :
            cur =conn .execute (
            """
                INSERT INTO prediction_runs(issue_no, strategy, status, created_at)
                VALUES (?, ?, 'PENDING', ?)
                """,
            (target_issue ,strategy ,now ),
            )
            run_id =cur .lastrowid 

        if strategy ==_m_constants.ADAPTIVE_STRATEGY_ID :
            picks ,special_number ,special_score ,score_map =_m_strategies.generate_adaptive_strategy (
            conn ,
            target_issue ,
            expert_score_maps ,
            )
        else :
            picks ,special_number ,special_score ,score_map =_m_strategies.generate_strategy (
            draws ,
            strategy ,
            mined_config =mined_cfg ,
            adaptive_score_map =expert_score_maps .get (_m_constants.ADAPTIVE_STRATEGY_ID ),
            feature_cache =issue_feature_cache ,
            )
        if strategy in _m_constants.ADAPTIVE_EXPERT_IDS or strategy ==_m_constants.ADAPTIVE_STRATEGY_ID :
            expert_score_maps [strategy ]=score_map 
        main_numbers =[n for n ,_ ,_ ,_ in picks ]
        conn .executemany (
        """
            INSERT INTO prediction_picks(run_id, pick_type, number, rank, score, reason)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
        [(run_id ,"MAIN",n ,rank ,score ,reason )for n ,rank ,score ,reason in picks ]
        +[(run_id ,"SPECIAL",special_number ,1 ,special_score ,_m_constants.SPECIAL_PICK_REASON )],
        )
        # Build 6/10/14/20 pools from the strategy score ordering.
        # Use pick scores as primary signal and fill with remaining numbers by score rank.
        pools =_m_strategies._build_candidate_pools (score_map ,main_numbers )
        _m_strategies._save_prediction_pools (conn ,int (run_id ),pools )
    conn .maybe_commit ()
    return target_issue 


def run_historical_backtest (
conn :DatabaseConnection ,
min_history :int =20 ,
rebuild :bool =False ,
progress_every :int =20 ,
)->Tuple [int ,int ]:
    # Mining caches feature maps and per-(issue, candidate) outcomes across the
    # nested history prefixes of one backtest; cleared when the session exits.
    with _m_strategies .mining_cache_session ():
        return _run_historical_backtest_impl (conn ,min_history ,rebuild ,progress_every )


def _run_historical_backtest_impl (
conn :DatabaseConnection ,
min_history :int =20 ,
rebuild :bool =False ,
progress_every :int =20 ,
)->Tuple [int ,int ]:
    draws =_m_queries._draws_ordered_asc (conn )
    if len (draws )<=min_history :
        return 0 ,0 

    if rebuild :
        conn .execute (
        """
            DELETE FROM prediction_picks
            WHERE run_id IN (SELECT id FROM prediction_runs WHERE issue_no IN (SELECT issue_no FROM draws))
            """
        )
        conn .execute (
        """
            DELETE FROM prediction_pools
            WHERE run_id IN (SELECT id FROM prediction_runs WHERE issue_no IN (SELECT issue_no FROM draws))
            """
        )
        conn .execute (
        """
            DELETE FROM prediction_runs
            WHERE issue_no IN (SELECT issue_no FROM draws)
            """
        )

    issues_processed =0 
    runs_processed =0 
    total_targets =len (draws )-min_history 
    started_at =time .time ()
    main_lists =[json .loads (draw ["numbers_json"])for draw in draws ]
    winning_specials =[int (draw ["special_number"])for draw in draws ]
    max_history_window =200 

    mined_cfg_cache :Dict [int ,Dict [str ,float ]]={}
    print (
    f"[backtest] start: total_issues={total_targets }, strategies_per_issue={len (_m_constants.STRATEGY_IDS )}, rebuild={rebuild }",
    flush =True ,
    )

    for i in range (min_history ,len (draws )):
        target =draws [i ]
        issue_no =str (target ["issue_no"])
        existing_rows =conn .execute (
        "SELECT id, strategy, status FROM prediction_runs WHERE issue_no = ?",
        (issue_no ,),
        ).fetchall ()
        existing_by_strategy ={
        str (row ["strategy"]):(int (row ["id"]),str (row ["status"]))
        for row in existing_rows 
        }
        reviewed_strategies ={
        strategy for strategy ,(_run_id ,status )in existing_by_strategy .items ()if status =="REVIEWED"
        }
        if len (reviewed_strategies )>=len (_m_constants .STRATEGY_IDS ):
            continue 
        strategies_to_process =[
        strategy for strategy in _m_constants .STRATEGY_IDS if strategy not in reviewed_strategies 
        ]

        # Slice only the maximum window any strategy can read, newest-first.
        history_desc =main_lists [i -1 :max (-1 ,i -1 -max_history_window ):-1 ]
        winning_main =set (main_lists [i ])
        winning_special =winning_specials [i ]
        pending_results :List [Dict [str ,object ]]=[]
        issue_feature_cache :Dict [int ,Dict [str ,Dict [int ,float ]]]={}

        # One mined config per issue bucket, shared by every strategy (F2/F3).
        bucket =i //_m_constants.MINED_CONFIG_REBUILD_INTERVAL 
        if bucket not in mined_cfg_cache :
            mined_cfg_cache [bucket ]=_m_strategies.mined_config_for_history (draws [:i ])
        mined_cfg =mined_cfg_cache [bucket ]

        expert_score_maps :Dict [str ,Dict [int ,float ]]={}
        expert_results :Dict [str ,Tuple [List [Tuple [int ,int ,float ,str ]],int ,float ,Dict [int ,float ]]]={}
        needs_adaptive =(
        _m_constants.ADAPTIVE_STRATEGY_ID in strategies_to_process 
        or _m_constants.ADAPTIVE_ENSEMBLE_STRATEGY_ID in strategies_to_process 
        )
        if needs_adaptive :
            for expert in _m_constants.ADAPTIVE_EXPERT_IDS :
                result =_m_strategies.generate_strategy (
                history_desc ,
                expert ,
                mined_config =mined_cfg ,
                feature_cache =issue_feature_cache ,
                )
                expert_results [expert ]=result 
                expert_score_maps [expert ]=result [3 ]
            if _m_constants.ADAPTIVE_STRATEGY_ID not in strategies_to_process :
                result =_m_strategies.generate_adaptive_strategy (
                conn ,
                issue_no ,
                expert_score_maps ,
                )
                expert_results [_m_constants.ADAPTIVE_STRATEGY_ID ]=result 
                expert_score_maps [_m_constants.ADAPTIVE_STRATEGY_ID ]=result [3 ]

        for strategy in strategies_to_process :
            if strategy ==_m_constants.ADAPTIVE_STRATEGY_ID :
                main_picks ,special_number ,special_score ,score_map =_m_strategies.generate_adaptive_strategy (
                conn ,
                issue_no ,
                expert_score_maps ,
                )
            elif strategy in expert_results :
                main_picks ,special_number ,special_score ,score_map =expert_results [strategy ]
            else :
                main_picks ,special_number ,special_score ,score_map =_m_strategies.generate_strategy (
                history_desc ,
                strategy ,
                mined_config =mined_cfg ,
                adaptive_score_map =expert_score_maps .get (_m_constants.ADAPTIVE_STRATEGY_ID ),
                feature_cache =issue_feature_cache ,
                )
            if strategy in _m_constants.ADAPTIVE_EXPERT_IDS or strategy ==_m_constants.ADAPTIVE_STRATEGY_ID :
                expert_score_maps [strategy ]=score_map 
            picked_main =[n for n ,_ ,_ ,_ in main_picks ]
            pools =_m_strategies._build_candidate_pools (score_map ,picked_main )
            hit_count =len ([n for n in picked_main if n in winning_main ])
            hit_rate =round (hit_count /6.0 ,4 )
            hit_count_10 =_m_strategies._pool_hit_count (pools [10 ],winning_main )
            hit_count_14 =_m_strategies._pool_hit_count (pools [14 ],winning_main )
            hit_count_20 =_m_strategies._pool_hit_count (pools [20 ],winning_main )
            hit_rate_10 =round (hit_count_10 /6.0 ,4 )
            hit_rate_14 =round (hit_count_14 /6.0 ,4 )
            hit_rate_20 =round (hit_count_20 /6.0 ,4 )
            special_hit =1 if special_number ==winning_special else 0 

            pending_results .append (
            {
            "strategy":strategy ,
            "main_picks":main_picks ,
            "special_number":special_number ,
            "special_score":special_score ,
            "pools":pools ,
            "hit_count":hit_count ,
            "hit_rate":hit_rate ,
            "hit_count_10":hit_count_10 ,
            "hit_rate_10":hit_rate_10 ,
            "hit_count_14":hit_count_14 ,
            "hit_rate_14":hit_rate_14 ,
            "hit_count_20":hit_count_20 ,
            "hit_rate_20":hit_rate_20 ,
            "special_hit":special_hit ,
            }
            )

        if pending_results :
            now =_m_domain .utc_now ()
            run_ids :Dict [str ,int ]={
            strategy :existing_by_strategy [strategy ][0 ]
            for strategy in strategies_to_process 
            if strategy in existing_by_strategy 
            }
            update_rows :List [tuple ]=[]
            insert_rows :List [tuple ]=[]
            for item in pending_results :
                strategy =str (item ["strategy"])
                metrics =(
                item ["hit_count"],
                item ["hit_rate"],
                item ["hit_count_10"],
                item ["hit_rate_10"],
                item ["hit_count_14"],
                item ["hit_rate_14"],
                item ["hit_count_20"],
                item ["hit_rate_20"],
                item ["special_hit"],
                now ,
                now ,
                )
                if strategy in existing_by_strategy :
                    update_rows .append (metrics +(run_ids [strategy ],))
                else :
                    insert_rows .append ((issue_no ,strategy ,"REVIEWED")+metrics )

            existing_run_ids =[run_ids [str (item ["strategy"])]for item in pending_results if str (item ["strategy"])in existing_by_strategy ]
            if existing_run_ids :
                placeholders =",".join ("?"for _ in existing_run_ids )
                conn .execute (
                f"DELETE FROM prediction_picks WHERE run_id IN ({placeholders })",
                existing_run_ids ,
                )
                conn .execute (
                f"DELETE FROM prediction_pools WHERE run_id IN ({placeholders })",
                existing_run_ids ,
                )
            if insert_rows :
                conn .executemany (
                """
                    INSERT INTO prediction_runs(
                      issue_no, strategy, status, hit_count, hit_rate,
                      hit_count_10, hit_rate_10, hit_count_14, hit_rate_14, hit_count_20, hit_rate_20,
                      special_hit, created_at, reviewed_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                insert_rows ,
                )
                inserted_rows =conn .execute (
                "SELECT id, strategy FROM prediction_runs WHERE issue_no = ?",
                (issue_no ,),
                ).fetchall ()
                for row in inserted_rows :
                    run_ids .setdefault (str (row ["strategy"]),int (row ["id"]))

            pick_rows :List [tuple ]=[]
            pool_rows :List [tuple ]=[]
            for item in pending_results :
                run_id =run_ids [str (item ["strategy"])]
                pick_rows .extend (
                (run_id ,"MAIN",n ,rank ,score ,reason )
                for n ,rank ,score ,reason in item ["main_picks"]
                )
                pick_rows .append (
                (
                run_id ,
                "SPECIAL",
                item ["special_number"],
                1 ,
                item ["special_score"],
                _m_constants .SPECIAL_PICK_REASON ,
                )
                )
                for pool_size ,numbers in item ["pools"].items ():
                    pool_rows .append (
                    (run_id ,int (pool_size ),json .dumps (numbers ),now )
                    )
            if update_rows :
                conn .executemany (
                """
                    UPDATE prediction_runs
                    SET status='REVIEWED', hit_count=?, hit_rate=?,
                        hit_count_10=?, hit_rate_10=?,
                        hit_count_14=?, hit_rate_14=?,
                        hit_count_20=?, hit_rate_20=?,
                        special_hit=?, created_at=?, reviewed_at=?
                    WHERE id=?
                    """,
                update_rows ,
                )
            if pick_rows :
                conn .executemany (
                """
                    INSERT INTO prediction_picks(run_id, pick_type, number, rank, score, reason)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                pick_rows ,
                )
            if pool_rows :
                conn .executemany (
                """
                    INSERT INTO prediction_pools(run_id, pool_size, numbers_json, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                pool_rows ,
                )
            runs_processed +=len (pending_results )

        issues_processed +=1 
        if issues_processed %_m_constants.BACKTEST_COMMIT_EVERY ==0 :
            conn .maybe_commit ()
        if (
        issues_processed ==1 
        or issues_processed ==total_targets 
        or (progress_every >0 and issues_processed %progress_every ==0 )
        ):
            elapsed =max (time .time ()-started_at ,1e-9 )
            pct =(issues_processed /total_targets )*100.0 if total_targets >0 else 100.0 
            speed =issues_processed /elapsed 
            eta =((total_targets -issues_processed )/speed )if speed >0 else 0.0 
            print (
            f"[backtest] progress: {issues_processed }/{total_targets } ({pct :.1f}%), "
            f"runs={runs_processed }, elapsed={elapsed :.0f}s, eta={eta :.0f}s",
            flush =True ,
            )

    conn .maybe_commit ()
    return issues_processed ,runs_processed 


def review_issue (conn :DatabaseConnection ,issue_no :str )->int :
    draw =conn .execute ("SELECT numbers_json, special_number FROM draws WHERE issue_no = ?",(issue_no ,)).fetchone ()
    if not draw :
        return 0 
    winning =set (json .loads (draw ["numbers_json"]))
    winning_special =int (draw ["special_number"])
    runs =conn .execute (
    "SELECT id FROM prediction_runs WHERE issue_no = ? AND status = 'PENDING'",
    (issue_no ,),
    ).fetchall ()
    count =0 
    run_ids =[int (run ["id"])for run in runs ]
    picks_by_run =_m_queries .get_picks_for_runs (conn ,run_ids )
    pools_by_run =_m_queries .get_pools_for_runs (conn ,run_ids ,(10 ,14 ,20 ))
    for run in runs :
        run_id =run ["id"]
        main_picked ,special_number =picks_by_run .get (int (run_id ),([],None ))
        special_picked =[]if special_number is None else [special_number ]
        run_pools =pools_by_run .get (int (run_id ),{})
        pool10 =run_pools .get (10 )or main_picked 
        pool14 =run_pools .get (14 )or main_picked 
        pool20 =run_pools .get (20 )or main_picked 
        hit_count =len ([n for n in main_picked if n in winning ])
        hit_rate =round (hit_count /6.0 ,4 )
        hit_count_10 =_m_strategies ._pool_hit_count (pool10 ,winning )
        hit_count_14 =_m_strategies ._pool_hit_count (pool14 ,winning )
        hit_count_20 =_m_strategies ._pool_hit_count (pool20 ,winning )
        hit_rate_10 =round (hit_count_10 /6.0 ,4 )
        hit_rate_14 =round (hit_count_14 /6.0 ,4 )
        hit_rate_20 =round (hit_count_20 /6.0 ,4 )
        special_hit =1 if (special_picked and special_picked [0 ]==winning_special )else 0 
        conn .execute (
        """
            UPDATE prediction_runs
            SET status='REVIEWED', hit_count=?, hit_rate=?,
                hit_count_10=?, hit_rate_10=?,
                hit_count_14=?, hit_rate_14=?,
                hit_count_20=?, hit_rate_20=?,
                special_hit=?, reviewed_at=?
            WHERE id=?
            """,
        (
        hit_count ,
        hit_rate ,
        hit_count_10 ,
        hit_rate_10 ,
        hit_count_14 ,
        hit_rate_14 ,
        hit_count_20 ,
        hit_rate_20 ,
        special_hit ,
        _m_domain .utc_now (),
        run_id ,
        ),
        )
        count +=1 
    conn .maybe_commit ()
    return count 


def review_latest (conn :DatabaseConnection )->int :
    row =conn .execute ("SELECT issue_no FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1").fetchone ()
    if not row :
        return 0 
    return review_issue (conn ,row ["issue_no"])


def backfill_missing_special_picks (conn :DatabaseConnection )->int :
    runs =conn .execute (
    """
        SELECT id, issue_no, strategy
        FROM prediction_runs
        WHERE status='PENDING'
        """
    ).fetchall ()
    patched =0 
    history_cache :Dict [str ,Tuple [List [sqlite3 .Row ],List [List [int ]]]]={}
    mined_cache :Dict [str ,Dict [str ,float ]]={}
    for run in runs :
        run_id =int (run ["id"])
        issue_no =str (run ["issue_no"])
        existing_special =conn .execute (
        "SELECT 1 FROM prediction_picks WHERE run_id = ? AND pick_type = 'SPECIAL' LIMIT 1",
        (run_id ,),
        ).fetchone ()
        if existing_special :
            continue 

        if issue_no not in history_cache :
            rows =_m_queries.load_draw_rows_before_issue (conn ,issue_no )
            # Newest-first history, same contract as generate_predictions.
            history_cache [issue_no ]=(rows ,[json .loads (r ["numbers_json"])for r in reversed (rows [-200 :])])
        available_rows ,draws =history_cache [issue_no ]
        if len (draws )<20 :
            continue 

        mains =conn .execute (
        "SELECT number FROM prediction_picks WHERE run_id = ? AND (pick_type = 'MAIN' OR pick_type IS NULL)",
        (run_id ,),
        ).fetchall ()
        main_set ={int (r ["number"])for r in mains }
        strategy_name =str (run ["strategy"])
        _m_strategies.get_strategy_spec (strategy_name )# reject unknown strategies explicitly
        if issue_no not in mined_cache :
            mined_cache [issue_no ]=_m_strategies.mined_config_for_history (available_rows )
        cfg =mined_cache [issue_no ]

        feature_cache :Dict [int ,Dict [str ,Dict [int ,float ]]]={}
        if strategy_name ==_m_constants.ADAPTIVE_STRATEGY_ID :
            expert_maps ={
            expert :_m_strategies.generate_strategy (
            draws ,expert ,mined_config =cfg ,feature_cache =feature_cache 
            )[3 ]
            for expert in _m_constants.ADAPTIVE_EXPERT_IDS 
            }
            result =_m_strategies.generate_adaptive_strategy (conn ,issue_no ,expert_maps )
        elif strategy_name ==_m_constants.ADAPTIVE_ENSEMBLE_STRATEGY_ID :
            expert_maps ={
            expert :_m_strategies.generate_strategy (
            draws ,expert ,mined_config =cfg ,feature_cache =feature_cache 
            )[3 ]
            for expert in _m_constants.ADAPTIVE_EXPERT_IDS 
            }
            adaptive_map =_m_strategies.generate_adaptive_strategy (conn ,issue_no ,expert_maps )[3 ]
            result =_m_strategies.generate_strategy (
            draws ,
            strategy_name ,
            mined_config =cfg ,
            adaptive_score_map =adaptive_map ,
            feature_cache =feature_cache ,
            )
        else :
            result =_m_strategies.generate_strategy (draws ,strategy_name ,mined_config =cfg )
        _ ,special_number ,special_score ,_ =result 

        if special_number in main_set :
            for n in _m_constants.ALL_NUMBERS :
                if n not in main_set :
                    special_number =n 
                    break 

        cursor =conn .execute (
        """
            INSERT OR IGNORE INTO prediction_picks(run_id, pick_type, number, rank, score, reason)
            VALUES (?, 'SPECIAL', ?, 1, ?, '特别号补齐')
            """,
        (run_id ,special_number ,float (special_score )),
        )
        if cursor .rowcount >0 :
            patched +=1 

    if patched >0 :
        conn .maybe_commit ()
    return patched 


def refresh_after_sync (
conn :DatabaseConnection ,
remine :bool =False ,
with_backtest :bool =False ,
)->Tuple [Dict [str ,float ],int ,int ,int ,str ,int ]:
# One unit of work: mining config, review, optional backtest and the next
# prediction are committed together; any failure rolls the whole refresh
# back instead of leaving a half-updated prediction state.
    with conn .batch ():
        mined_cfg =_m_strategies.ensure_mined_pattern_config (conn ,force =remine )
        reviewed =review_latest (conn )
        bt_issues ,bt_runs =0 ,0 
        if with_backtest :
            bt_issues ,bt_runs =run_historical_backtest (conn ,rebuild =False )
        issue =generate_predictions (conn )
        patched =backfill_missing_special_picks (conn )
    return mined_cfg ,reviewed ,bt_issues ,bt_runs ,issue ,patched 


def _verify_review_fields (conn :DatabaseConnection )->List [str ]:
    """P2: recompute every REVIEWED hit field from picks/pools (no future data)."""
    draws ={
    str (row ["issue_no"]):(set (json .loads (row ["numbers_json"])),int (row ["special_number"]))
    for row in conn .execute ("SELECT issue_no, numbers_json, special_number FROM draws").fetchall ()
    }
    runs =conn .execute (
    """
        SELECT id, issue_no, strategy, hit_count, hit_rate,
               hit_count_10, hit_rate_10, hit_count_14, hit_rate_14,
               hit_count_20, hit_rate_20, special_hit
        FROM prediction_runs WHERE status = 'REVIEWED'
        """
    ).fetchall ()
    diffs :List [str ]=[]
    run_ids =[int (run ["id"])for run in runs ]
    picks_by_run =_m_queries .get_picks_for_runs (conn ,run_ids )
    pools_by_run =_m_queries .get_pools_for_runs (conn ,run_ids ,(10 ,14 ,20 ))
    for run in runs :
        draw =draws .get (str (run ["issue_no"]))
        if draw is None :
            diffs .append (f"run {run ['id']}: missing draw {run ['issue_no']}")
            continue 
        winning ,winning_special =draw 
        run_id =int (run ["id"])
        mains ,special =picks_by_run .get (run_id ,([],None ))
        run_pools =pools_by_run .get (run_id ,{})
        expected ={
        "hit_count":sum (1 for n in mains if n in winning ),
        "hit_rate":round (sum (1 for n in mains if n in winning )/6.0 ,4 ),
        "hit_count_10":_m_strategies ._pool_hit_count (run_pools .get (10 )or mains ,winning ),
        "hit_count_14":_m_strategies ._pool_hit_count (run_pools .get (14 )or mains ,winning ),
        "hit_count_20":_m_strategies ._pool_hit_count (run_pools .get (20 )or mains ,winning ),
        "special_hit":1 if (special is not None and int (special )==winning_special )else 0 ,
        }
        expected ["hit_rate_10"]=round (expected ["hit_count_10"]/6.0 ,4 )
        expected ["hit_rate_14"]=round (expected ["hit_count_14"]/6.0 ,4 )
        expected ["hit_rate_20"]=round (expected ["hit_count_20"]/6.0 ,4 )
        for field ,value in expected .items ():
            actual =run [field ]
            if actual is None or abs (float (actual )-float (value ))>1e-9 :
                diffs .append (f"run {run ['id']} ({run ['issue_no']}/{run ['strategy']}) {field }: {actual } != {value }")
    return diffs 


def _prediction_snapshot (conn :DatabaseConnection ,issue_no :str )->Dict [str ,Dict [str ,object ]]:
    rows =conn .execute (
    "SELECT id, strategy FROM prediction_runs WHERE issue_no = ? ORDER BY strategy",
    (issue_no ,),
    ).fetchall ()
    snapshot :Dict [str ,Dict [str ,object ]]={}
    if not rows :
        return snapshot 
    run_ids =[int (row ["id"])for row in rows ]
    placeholders =",".join ("?"for _ in run_ids )
    pick_rows =conn .execute (
    f"SELECT run_id, pick_type, number, rank, score FROM prediction_picks "
    f"WHERE run_id IN ({placeholders }) ORDER BY run_id ASC, rank ASC",
    run_ids ,
    ).fetchall ()
    picks_by_run :Dict [int ,List [Any ]]= {}
    for pick in pick_rows :
        picks_by_run .setdefault (int (pick ["run_id"]),[]).append (pick )
    pools_by_run =_m_queries .get_pools_for_runs (conn ,run_ids ,_m_diagnostics .POOL_SIZES )
    for row in rows :
        run_id =int (row ["id"])
        picks =picks_by_run .get (run_id ,[])
        main_picks =[
        (int (p ["number"]),int (p ["rank"]),round (float (p ["score"]),9 ))
        for p in picks if p ["pick_type"]in (None ,"MAIN")
        ]
        special_picks =[
        (int (p ["number"]),round (float (p ["score"]),9 ))
        for p in picks if p ["pick_type"]=="SPECIAL"
        ]
        snapshot [str (row ["strategy"])]={
        "main":main_picks ,
        "special":special_picks ,
        "pools":{
        size :pools_by_run .get (run_id ,{}).get (size ,[])
        for size in _m_diagnostics .POOL_SIZES 
        },
        }
    return snapshot 


def sync_latest_once (conn :DatabaseConnection ,args :argparse .Namespace )->bool :
    configured_urls =_m_sources.parse_url_list (args .third_party_url or [])
    third_party_urls =configured_urls if configured_urls else _m_constants.THIRD_PARTY_URLS_DEFAULT 
    if not _m_queries.has_any_draw (conn ):
        _m_queries.set_model_state (conn ,_m_constants.REFRESH_REQUIRED_KEY ,"1")
        conn .maybe_commit ()
        try :
            boot_records ,_ ,_ =_m_sources.fetch_online_records_with_multi_fallback (
            args .official_url ,
            third_party_urls ,
            third_party_max_pages =args .third_party_max_pages ,
            marksix6_url =args .marksix6_url ,
            lottery_hk_url =args .lottery_hk_url ,
            github_dataset_url =getattr (args ,"github_dataset_url",_m_constants.GITHUB_DATASET_API_DEFAULT ),
            prefer_full_history =True ,
            )
            sync_from_records (conn ,boot_records ,source ="online_bootstrap")
        except Exception as exc :
            conn .rollback ()
            print (f"[watch] empty database bootstrap failed: {exc }",flush =True )
            return False 

    try :
        records ,source_label ,source_url =_m_sources.fetch_latest_records_with_fallback (
        conn ,
        args .official_url ,
        third_party_urls ,
        third_party_max_pages =args .third_party_max_pages ,
        marksix6_url =args .marksix6_url ,
        require_continuity =args .require_continuity ,
        lottery_hk_url =args .lottery_hk_url ,
        github_dataset_url =getattr (args ,"github_dataset_url",_m_constants.GITHUB_DATASET_API_DEFAULT ),
        )
    except Exception as exc :
    # Direct-write DB semantics: roll back the failed transaction so the
    # committed data stays at the newest successfully written issue.
        conn .rollback ()
        print (f"[watch] sync failed: {type (exc ).__name__ }: {exc }",flush =True )
        return False 
    latest =_m_queries.get_latest_draw (conn )
    incoming_latest =max (records ,key =lambda record :_m_domain.issue_sort_key (record .issue_no )or -1 )
    if latest :
        latest_key =_m_domain.issue_sort_key (str (latest ["issue_no"]))
        incoming_key =_m_domain.issue_sort_key (incoming_latest .issue_no )
        if latest_key is not None and incoming_key is not None and incoming_key <=latest_key :
            if _m_queries.get_model_state (conn ,_m_constants.REFRESH_REQUIRED_KEY )=="1":
                mined_cfg ,reviewed ,bt_issues ,bt_runs ,issue ,patched =refresh_after_sync (
                conn ,
                remine =args .remine ,
                with_backtest =args .with_backtest ,
                )
                _m_queries.set_model_state (conn ,_m_constants.REFRESH_REQUIRED_KEY ,"0")
                _m_queries.record_sync_state (
                conn ,
                source_label ,
                source_url ,
                str (latest ["issue_no"]),
                )
                print (
                f"[watch] recovered pending refresh reviewed={reviewed } "
                f"next_prediction={issue } source={source_label }",
                flush =True ,
                )
                print (f"[watch] mined config: {json .dumps (mined_cfg ,ensure_ascii =False )}",flush =True )
                if bt_issues >0 :
                    print (f"[watch] backtest updated: issues={bt_issues }, strategy_runs={bt_runs }",flush =True )
                if patched >0 :
                    print (f"[watch] patched missing special picks: {patched }",flush =True )
                return True 
            _m_queries.record_sync_state (
            conn ,
            source_label ,
            source_url ,
            str (latest ["issue_no"]),
            checked_only =True ,
            )
            return False 

    _m_queries.set_model_state (conn ,_m_constants.REFRESH_REQUIRED_KEY ,"1")
    conn .maybe_commit ()
    total ,inserted ,updated =sync_from_records (conn ,records ,source =source_label )
    mined_cfg ,reviewed ,bt_issues ,bt_runs ,issue ,patched =refresh_after_sync (
    conn ,
    remine =args .remine ,
    with_backtest =args .with_backtest ,
    )
    latest =_m_queries.get_latest_draw (conn )
    _m_queries.set_model_state (conn ,_m_constants.REFRESH_REQUIRED_KEY ,"0")
    _m_queries.record_sync_state (
    conn ,
    source_label ,
    source_url ,
    str (latest ["issue_no"])if latest else "",
    )
    print (
    f"[watch] synced total={total } inserted={inserted } updated={updated } "
    f"reviewed={reviewed } next_prediction={issue } source={source_label }",
    flush =True ,
    )
    print (f"[watch] mined config: {json .dumps (mined_cfg ,ensure_ascii =False )}",flush =True )
    if bt_issues >0 :
        print (f"[watch] backtest updated: issues={bt_issues } strategy_runs={bt_runs }",flush =True )
    if patched >0 :
        print (f"[watch] patched missing special picks: {patched }",flush =True )
    return True 
