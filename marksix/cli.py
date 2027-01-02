"""marksix.cli — generated from the former marksix_local.py monolith."""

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

from marksix import diagnostics as _m_diagnostics

from marksix import domain as _m_domain

from marksix import queries as _m_queries

from marksix import services as _m_services

from marksix import sources as _m_sources

from marksix import strategies as _m_strategies


def cmd_audit_issues (args :argparse .Namespace )->None :
    if not database_exists (args .db ):
        raise FileNotFoundError (f"Parquet database not found: {args .db }")
    conn =_m_queries.connect_db (args .db )
    try :
        _m_queries.init_db (conn )
        report :Dict [str ,object ]=_m_services.audit_issue_continuity (conn )
        report ["sql_audit"]=audit_legacy_tables (conn ,strict =True ,limit =int (args .sql_limit ))
        if args .probe_sources :
            report ["source_probes"]=_m_sources.probe_data_sources ()
    finally :
        conn .close ()
    print (json .dumps (report ,ensure_ascii =False ,indent =2 ))
    anomalies =report .get ("anomalies")or []
    sql_issues =report .get ("sql_audit")or []
    if anomalies or sql_issues :
        raise RuntimeError (
        f"Issue audit failed: {len (anomalies )} continuity anomalies, "
        f"{len (sql_issues )} SQL audit issues"
        )


def cmd_freshness (args :argparse .Namespace )->None :
    if not database_exists (args .db ):
        raise FileNotFoundError (f"Parquet database not found: {args .db }")
    conn =_m_queries.connect_db (args .db )
    try :
        report =_m_queries.assess_freshness (conn )
        if not args .no_record :
            _m_queries.record_freshness_state (conn ,report )
    finally :
        conn .close ()
    print (json .dumps (report ,ensure_ascii =False ,indent =2 ))
    if args .strict and report ["status"]!="fresh":
        detail =",".join (str (r )for r in report ["reasons"])
        raise RuntimeError (f"Data freshness check failed: {report ['status']} ({detail })")


def print_recommendation_sheet (conn :DatabaseConnection ,limit :int =8 )->None :
    rows =_m_queries.get_pending_runs (conn ,limit =limit )
    print (f"\n6/10/14/20 推荐单（{_m_constants.SPECIAL_REFERENCE_NOTE }）:")
    if not rows :
        print ("  (空)")
        return 

    mining_diag =_m_strategies.mining_diagnostics (conn )
    adaptive_status =_m_strategies.adaptive_cold_start_report (conn )
    for r in rows :
        mains ,special =_m_queries.get_picks_for_run (conn ,int (r ["id"]))
        pool6 =[int (n )for n in mains ]
        pool10 =[int (n )for n in (_m_queries.get_pool_numbers_for_run (conn ,int (r ["id"]),10 )or pool6 )]
        pool14 =[int (n )for n in (_m_queries.get_pool_numbers_for_run (conn ,int (r ["id"]),14 )or pool6 )]
        pool20 =[int (n )for n in (_m_queries.get_pool_numbers_for_run (conn ,int (r ["id"]),20 )or pool6 )]
        strategy_name =_m_strategies.strategy_display_label (str (r ["strategy"]),mining_diag ,adaptive_status )
        special_text =_m_domain._fmt_num (special )if special is not None else "--"
        p6 =" ".join (_m_domain._fmt_num (n )for n in pool6 )
        p10 =" ".join (_m_domain._fmt_num (n )for n in pool10 )
        p14 =" ".join (_m_domain._fmt_num (n )for n in pool14 )
        p20 =" ".join (_m_domain._fmt_num (n )for n in pool20 )
        print (f"  [{_m_domain.display_issue (r ['issue_no'])}] {strategy_name }")
        print (f"    6号池 : {p6 } | 特别号: {special_text }")
        print (f"    10号池: {p10 } | 特别号: {special_text }")
        print (f"    14号池: {p14 } | 特别号: {special_text }")
        print (f"    20号池: {p20 } | 特别号: {special_text }")


def print_dashboard (conn :DatabaseConnection )->None :
    latest =_m_queries.get_latest_draw (conn )
    if latest :
        nums =" ".join (_m_domain._fmt_num (n )for n in json .loads (latest ["numbers_json"]))
        print (f"最新开奖: {_m_domain.display_issue (latest ['issue_no'])} {latest ['draw_date']} | 主号: {nums } | 特别号: {_m_domain._fmt_num (int (latest ['special_number']))}")
    else :
        print ("暂无开奖数据。")

    sync_state =_m_queries.get_sync_state (conn )
    if sync_state .get ("last_sync_at"):
        print (
        f"最近同步: {sync_state ['last_sync_at']} | 源: {sync_state .get ('last_sync_source','--')} "
        f"| 最新期: {_m_domain.display_issue (sync_state .get ('last_sync_issue','--'))}"
        )
    if sync_state .get ("last_check_at"):
        print (f"最近检查: {sync_state ['last_check_at']} | 源: {sync_state .get ('last_check_source','--')}")

    print_recommendation_sheet (conn ,limit =8 )

    diag =_m_strategies.mining_diagnostics (conn )
    adaptive_status =_m_strategies.adaptive_cold_start_report (conn )
    if not adaptive_status ["enabled"]:
        print (f"\n自适应状态: {adaptive_status ['note']}")
    print ("\n策略平均主号命中率（命中数/6）:")
    print (
    f"  随机基准: 命中率6={_m_diagnostics.RANDOM_MAIN_RATE *100 :.2f}% ({_m_diagnostics.RANDOM_MAIN_HITS :.4f} 个/期) "
    f"| 特别号={_m_diagnostics.RANDOM_SPECIAL_RATE *100 :.2f}% | N号池=N/49"
    )
    print (
    f"  精确基线: 平均命中={_m_diagnostics.RANDOM_MAIN_HITS :.4f} 池10/14/20="
    f"{_m_diagnostics.POOL_BASELINE_HITS [10 ]:.3f}/{_m_diagnostics.POOL_BASELINE_HITS [14 ]:.3f}/{_m_diagnostics.POOL_BASELINE_HITS [20 ]:.3f} "
    f"| P(X>=3)={_m_diagnostics.PRIZE3_BASELINE *100 :.3f}% | 特别号={_m_diagnostics.RANDOM_SPECIAL_RATE :.4f} "
    f"| Bonferroni 门槛({len (_m_constants.STRATEGY_IDS )} 策略)={_m_diagnostics.SIGNIFICANCE_Z_THRESHOLD :g}"
    )
    stats =_m_queries.get_review_stats (conn )
    if not stats :
        print ("  (暂无复盘)")
    for s in stats :
        strategy_name =_m_strategies.strategy_display_label (str (s ["strategy"]),diag ,adaptive_status )
        special_diag =_m_diagnostics.special_rate_diagnostics (int (s ["c"]),float (s ["special_rate"]or 0 ))
        print (
        f"  - {strategy_name }: 次数={s ['c']} 平均命中={s ['avg_hit']:.2f} "
        f"命中率6={s ['avg_rate']*100 :.2f}% 10={float (s ['avg_rate_10']or 0 )*100 :.2f}% "
        f"14={float (s ['avg_rate_14']or 0 )*100 :.2f}% 20={float (s ['avg_rate_20']or 0 )*100 :.2f}% "
        f"特别号命中率={s ['special_rate']*100 :.2f}% (偏差={special_diag ['deviation']*100 :+.2f}% "
        f"z={special_diag ['z']:+.2f}) 至少中1个={s ['hit1_rate']*100 :.2f}% 至少中2个={s ['hit2_rate']*100 :.2f}%"
        )
    print (f"\n相对随机基准的显著性检验 (Bonferroni 门槛 {_m_diagnostics.SIGNIFICANCE_Z_THRESHOLD :g}, 附 95% CI 与时段分层 z):")
    summary =_m_diagnostics.summary_stats (conn )
    summary_by_strategy ={str (item ["strategy"]):item for item in summary ["strategies"]}
    for sig in _m_diagnostics.strategy_significance (conn ):
        key =str (sig ["strategy"])
        label =_m_strategies.strategy_display_label (key ,diag ,adaptive_status )
        item =summary_by_strategy .get (key ,{})
        strata =" ".join (
        f"{period }={('n/a'if item .get ('period_z',{}).get (period )is None else format (float (item ['period_z'][period ]),'+.2f'))}"
        for _ ,_ ,period in _m_diagnostics.PERIOD_STRATA 
        )
        print (
        f"  - {label }: 命中={float (sig ['avg_hit']):.3f} "
        f"95%CI=[{float (item .get ('ci95_low',0 )):.3f}, {float (item .get ('ci95_high',0 )):.3f}] "
        f"超额={float (sig ['excess']):+.3f} z={float (sig ['z']):+.2f} {sig ['verdict']} | {strata }"
        )

    print (f"\n规律挖掘诊断 (walk-forward 选参验证, 需 z >= {_m_constants.MINED_SELECTION_Z :g}):")
    if not diag :
        print ("  暂无挖掘记录")
    else :
        print (
        f"  折数={diag .get ('folds',0 )} 候选={diag .get ('candidates','--')} "
        f"评估期数={diag .get ('eval_issues','--')} "
        f"| 选中命中率={float (diag .get ('final_rate',0 )or 0 )*100 :.2f}% "
        f"默认={float (diag .get ('baseline_rate',0 )or 0 )*100 :.2f}%"
        )
        print (
        f"  样本外平均增益={float (diag .get ('mean_oos_gain',0 )or 0 ):+.4f} "
        f"z={float (diag .get ('z',0 )or 0 ):+.2f} "
        f"折间稳定={diag .get ('stable','--')} 增益标准差={float (diag .get ('oos_gain_std',0 )or 0 ):.4f} "
        f"| {diag .get ('verdict','--')}"
        )

    ens_diag =_m_diagnostics.ensemble_integration_diagnostics (conn )
    print (f"\n组合策略集成增益诊断 (配对检验, 需 |z| >= {_m_diagnostics.SIGNIFICANCE_Z_THRESHOLD :g}):")
    if not ens_diag :
        print ("  暂无组合策略复盘数据")
    else :
        for d in ens_diag :
            print (
            f"  - {d ['label']}: 期数={d ['count']} 相对成员均值={float (d ['gain']):+.4f} "
            f"z={float (d ['z']):+.2f} {d ['verdict']}"
            )

    meta_diag =_m_diagnostics.meta_ensemble_diagnostics (conn )
    print (f"\n自适应元集成诊断 (配对检验, 需 |z| >= {_m_diagnostics.SIGNIFICANCE_Z_THRESHOLD :g}):")
    if not meta_diag :
        print ("  暂无元集成复盘数据")
    else :
        v3s =meta_diag ["v3_vs_v2"]
        ads =meta_diag ["adaptive_vs_base"]
        print (
        f"  - v3 vs v2 (第6专家增益): 期数={v3s ['n']} 增益={float (v3s ['gain']):+.4f} "
        f"z={float (v3s ['z']):+.2f} {meta_diag ['v3_verdict']}"
        )
        print (
        f"  - 自适应专家 vs 基础4专家均值: 期数={ads ['n']} 增益={float (ads ['gain']):+.4f} "
        f"z={float (ads ['z']):+.2f} {meta_diag ['adaptive_verdict']}"
        )

    coh_diag =_m_diagnostics.coherence_structure_diagnostics (conn )
    print ("\n一致性自适应结构诊断 (当期 picks 重建, 无前视):")
    if not coh_diag :
        print ("  暂无一致性自适应复盘数据")
    else :
        weights =coh_diag ["weights"]
        detail =" ".join (
        f"{_m_constants.STRATEGY_LABELS .get (s ,s )}={float (weights [s ]):.3f}"for s in _m_constants.ADAPTIVE_EXPERT_IDS 
        )
        print (f"  期数={coh_diag ['issues']} 方向={coh_diag ['direction']} (奖励从众) | 平均权重: {detail }")
        print (f"  结构检验(analyze_coherence.py): {coh_diag ['verdict']}")

    cold_diag =_m_diagnostics.cold_rebound_diagnostics (conn )
    print ("\n冷号回补假设诊断 (中奖号遗漏排名, 0=最冷/48=最热, 无前视):")
    if not cold_diag :
        print ("  暂无足够开奖数据")
    else :
        print (
        f"  期数={cold_diag ['issues']} 平均排名={float (cold_diag ['mean_rank']):.2f} "
        f"随机期望={cold_diag ['null_rank']:.1f} z={float (cold_diag ['z']):+.2f} "
        f"| {cold_diag ['verdict']}"
        )

    mom_diag =_m_diagnostics.momentum_diagnostics (conn )
    print ("\n近期动量假设诊断 (中奖号动量排名, 0=最热/48=最冷, 无前视):")
    if not mom_diag :
        print ("  暂无足够开奖数据")
    else :
        print (
        f"  期数={mom_diag ['issues']} 平均排名={float (mom_diag ['mean_rank']):.2f} "
        f"随机期望={mom_diag ['null_rank']:.1f} z={float (mom_diag ['z']):+.2f} "
        f"| {mom_diag ['verdict']}"
        )

    hot_diag =_m_diagnostics.hot_diagnostics (conn )
    print ("\n热号假设诊断 (中奖号窗口频率排名, 0=最热/48=最冷, 无前视):")
    if not hot_diag :
        print ("  暂无足够开奖数据")
    else :
        print (
        f"  期数={hot_diag ['issues']} 平均排名={float (hot_diag ['mean_rank']):.2f} "
        f"随机期望={hot_diag ['null_rank']:.1f} z={float (hot_diag ['z']):+.2f} "
        f"| {hot_diag ['verdict']}"
        )

    vote_diag =_m_diagnostics.vote_aggregation_diagnostics (conn )
    print (f"\n集成投票聚合诊断 (配对检验, 需 |z| >= {_m_diagnostics.SIGNIFICANCE_Z_THRESHOLD :g}):")
    if not vote_diag :
        print ("  暂无足够开奖数据")
    else :
        for d in vote_diag :
            print (
            f"  - {d ['label']}: 期数={d ['n']} 相对当前={float (d ['gain']):+.4f} "
            f"z={float (d ['z']):+.2f} {d ['verdict']}"
            )


def cmd_verify_predictions (args :argparse .Namespace )->None :
    """P2: verify reproducibility, review fields, constraint coverage and baselines."""
    if not database_exists (args .db ):
        raise FileNotFoundError (f"Parquet database not found: {args .db }")
    conn =_m_queries.connect_db (args .db )
    try :
        audit =audit_legacy_tables (conn ,limit =args .sql_limit )
        latest =_m_queries.get_latest_draw (conn )
        if not latest :
            raise RuntimeError ("No draws found in database")
        target_issue =args .issue or _m_domain.next_issue (str (latest ["issue_no"]),str (latest ["draw_date"]))

        # Reproduce live predictions on an isolated copy (never mutate the real DB).
        with tempfile .TemporaryDirectory (prefix ="marksix_verify_")as tmp_dir :
            copy_db =os .path .join (tmp_dir ,"parquet_data")
            shutil .copytree (args .db ,copy_db )
            copy_conn =_m_queries.connect_db (copy_db )
            try :
                reproduced_issue =_m_services.generate_predictions (copy_conn ,target_issue )
                real_snapshot =_m_services._prediction_snapshot (conn ,target_issue )
                copy_snapshot =_m_services._prediction_snapshot (copy_conn ,reproduced_issue )
            finally :
                copy_conn .close ()
        mismatches :List [str ]=[]
        if set (real_snapshot )!=set (copy_snapshot ):
            mismatches .append (
            f"strategy set drift: real={sorted (real_snapshot )} copy={sorted (copy_snapshot )}"
            )
        for strategy in sorted (set (real_snapshot )&set (copy_snapshot )):
            for field in ("main","special","pools"):
                if real_snapshot [strategy ][field ]!=copy_snapshot [strategy ][field ]:
                    mismatches .append (f"{target_issue }/{strategy } {field } mismatch")
        print (f"[verify] 可复现 {len (real_snapshot )-len (mismatches )}/{len (real_snapshot )} (期号 {target_issue })")

        review_diffs =_m_services._verify_review_fields (conn )
        print (f"[verify] 复盘差异 {len (review_diffs )}")
        for item in (mismatches +review_diffs )[:20 ]:
            print (f"  - {item }")
        for finding in audit :
            print (f"  - SQL 审计异常: {finding }")

        draws =[json .loads (r ["numbers_json"])for r in _m_queries._draws_ordered_asc (conn )]
        coverage =_m_diagnostics.constraint_coverage_stats (draws )
        print (
        f"[verify] 约束覆盖 {coverage ['covered']}/{coverage ['total']} "
        f"({coverage ['coverage_rate']*100 :.2f}%) | 奇偶违规={coverage ['parity_violations']} "
        f"分区违规={coverage ['zone_violations']} 和值违规={coverage ['sum_violations']}"
        )

        summary =_m_diagnostics.summary_stats (conn )
        base =summary ["baselines"]
        print (
        f"[verify] 基线对比表: 平均命中={base ['avg_hits']:.4f} "
        f"池10/14/20={base ['pool_hits'][10 ]:.3f}/{base ['pool_hits'][14 ]:.3f}/{base ['pool_hits'][20 ]:.3f} "
        f"P(X>=3)={base ['prize_3plus']*100 :.3f}% 特别号={base ['special_rate']:.4f} "
        f"Bonferroni(8策略)={base ['bonferroni_z']:g}"
        )
        for item in summary ["strategies"]:
            strata =" ".join (
            f"{period }={('n/a'if item ['period_z'][period ]is None else format (float (item ['period_z'][period ]),'+.2f'))}"
            for _ ,_ ,period in _m_diagnostics.PERIOD_STRATA 
            )
            print (
            f"  - {_m_strategies.strategy_display_label (item ['strategy'])}: n={item ['count']} "
            f"命中={item ['avg_hit']:.4f} 95%CI=[{item ['ci95_low']:.4f}, {item ['ci95_high']:.4f}] "
            f"z={item ['z']:+.2f} P(X>=3)={item ['prize_3plus_rate']*100 :.3f}% "
            f"特别号={item ['special_rate']*100 :.2f}% (z={item ['special_z']:+.2f}) | {strata }"
            )
        if mismatches or review_diffs or audit :
            raise SystemExit (1 )
    finally :
        conn .close ()


def cmd_check (args :argparse .Namespace )->None :
    if not database_exists (args .db ):
        raise FileNotFoundError (f"Parquet database not found: {args .db }")
    conn =_m_queries.connect_db (args .db )
    try :
        status =_m_queries.get_database_status (conn )
    finally :
        conn .close ()
    print (json .dumps (status ,ensure_ascii =False ,indent =2 ))
    if status ["integrity_check"]!=["ok"]:
        raise RuntimeError ("Database integrity check failed")
    if status ["foreign_key_check"]:
        raise RuntimeError ("Database foreign key check failed")
    if status ["schema_version"]!=_m_constants.SCHEMA_VERSION :
        raise RuntimeError (
        f"Database schema version {status ['schema_version']} is not current ({_m_constants.SCHEMA_VERSION })"
        )
    if status ["schema_object_issues"]:
        raise RuntimeError ("Database schema object validation failed")
    if status ["record_issues"]:
        raise RuntimeError ("Database record validation failed")


def cmd_maintain (args :argparse .Namespace )->None :
    conn =_m_queries.connect_db (args .db )
    try :
        _m_queries.init_db (conn )
        if args .vacuum :
        # Rewrite all Parquet files with ZSTD compression.
            conn .compact ()
        else :
            conn .maybe_commit ()
        status =_m_queries.get_database_status (conn )
    finally :
        conn .close ()
    print (json .dumps (status ,ensure_ascii =False ,indent =2 ))
    if (
    status ["integrity_check"]!=["ok"]
    or status ["foreign_key_check"]
    or status ["schema_object_issues"]
    or status ["record_issues"]
    ):
        raise RuntimeError ("Database maintenance completed with validation errors")


def cmd_bootstrap (args :argparse .Namespace )->None :
    conn =_m_queries.connect_db (args .db )
    try :
        _m_queries.init_db (conn )
        configured_urls =_m_sources.parse_url_list (args .third_party_url or [])
        third_party_urls =configured_urls if configured_urls else _m_constants.THIRD_PARTY_URLS_DEFAULT 
        if args .source =="official":
            records =_m_sources.fetch_official_records (args .official_url )
            total ,inserted ,updated =_m_services.sync_from_records (conn ,records ,source ="official_api")
        elif args .source =="third_party":
            if not third_party_urls :
                raise RuntimeError ("Missing --third-party-url")
            records =_m_sources.fetch_records_from_url (
            third_party_urls [0 ],
            "third-party source",
            third_party_max_pages =args .third_party_max_pages ,
            )
            total ,inserted ,updated =_m_services.sync_from_records (conn ,records ,source ="third_party_api_1")
        elif args .source =="marksix6":
            records =_m_sources.fetch_marksix6_records (args .marksix6_url )
            total ,inserted ,updated =_m_services.sync_from_records (conn ,records ,source ="marksix6_api")
        elif args .source =="github":
            records =_m_sources.fetch_github_dataset_records (args .github_dataset_url )
            total ,inserted ,updated =_m_services.sync_from_records (conn ,records ,source ="github_dataset_api")
        elif args .source =="auto":
            records ,source_label ,used_url =_m_sources.fetch_online_records_with_multi_fallback (
            args .official_url ,
            third_party_urls ,
            third_party_max_pages =args .third_party_max_pages ,
            marksix6_url =args .marksix6_url ,
            lottery_hk_url =args .lottery_hk_url ,
            github_dataset_url =getattr (args ,"github_dataset_url",_m_constants.GITHUB_DATASET_API_DEFAULT ),
            prefer_full_history =not _m_queries.has_any_draw (conn ),
            )
            total ,inserted ,updated =_m_services.sync_from_records (conn ,records ,source =source_label )
            print (f"Bootstrap source: {used_url }")
        else :
            raise ValueError (f"Unsupported bootstrap source: {args .source }")
        issue =_m_services.generate_predictions (conn )
        print (f"Bootstrap done. total={total }, inserted={inserted }, updated={updated }, next_prediction={_m_domain.display_issue (issue )}")
    finally :
        conn .close ()


def cmd_sync (args :argparse .Namespace )->None :
    conn =_m_queries.connect_db (args .db )
    try :
        _m_queries.init_db (conn )
        configured_urls =_m_sources.parse_url_list (args .third_party_url or [])
        third_party_urls =configured_urls if configured_urls else _m_constants.THIRD_PARTY_URLS_DEFAULT 
        used_source_url =""
        source_label =args .source 
        if args .source =="official":
            records =_m_sources.fetch_records_from_url (
            args .official_url ,
            "official source",
            third_party_max_pages =args .third_party_max_pages ,
            )
            if args .require_continuity :
                missing =_m_domain.missing_issues_since_latest (conn ,records )
                if missing :
                    raise RuntimeError (
                    f"Continuity check failed. Missing {len (missing )} issues, sample={','.join (missing [:10 ])}"
                    )
            total ,inserted ,updated =_m_services.sync_from_records (conn ,records ,source ="official_api")
            source_label ="official_api"
            used_source_url =args .official_url 
        elif args .source =="third_party":
            if not third_party_urls :
                raise RuntimeError ("Missing --third-party-url")
            records =_m_sources.fetch_records_from_url (
            third_party_urls [0 ],
            "third-party source",
            third_party_max_pages =args .third_party_max_pages ,
            )
            if args .require_continuity :
                missing =_m_domain.missing_issues_since_latest (conn ,records )
                if missing :
                    raise RuntimeError (
                    f"Continuity check failed. Missing {len (missing )} issues, sample={','.join (missing [:10 ])}"
                    )
            total ,inserted ,updated =_m_services.sync_from_records (conn ,records ,source ="third_party_api_1")
            source_label ="third_party_api_1"
            used_source_url =third_party_urls [0 ]
        elif args .source =="marksix6":
            records =_m_sources.fetch_marksix6_records (args .marksix6_url )
            if args .require_continuity :
                missing =_m_domain.missing_issues_since_latest (conn ,records )
                if missing :
                    raise RuntimeError (
                    f"Continuity check failed. Missing {len (missing )} issues, sample={','.join (missing [:10 ])}"
                    )
            total ,inserted ,updated =_m_services.sync_from_records (conn ,records ,source ="marksix6_api")
            source_label ="marksix6_api"
            used_source_url =args .marksix6_url 
        elif args .source =="github":
            records =_m_sources.fetch_github_dataset_records (args .github_dataset_url )
            if args .require_continuity :
                missing =_m_domain.missing_issues_since_latest (conn ,records )
                if missing :
                    raise RuntimeError (
                    f"Continuity check failed. Missing {len (missing )} issues, sample={','.join (missing [:10 ])}"
                    )
            total ,inserted ,updated =_m_services.sync_from_records (conn ,records ,source ="github_dataset_api")
            source_label ="github_dataset_api"
            used_source_url =args .github_dataset_url 
        elif args .source in ("auto","latest"):
            was_empty =not _m_queries.has_any_draw (conn )
            if args .source =="latest"and not was_empty :
                records ,source_label ,used_source_url =_m_sources.fetch_latest_records_with_fallback (
                conn ,
                args .official_url ,
                third_party_urls ,
                third_party_max_pages =args .third_party_max_pages ,
                marksix6_url =args .marksix6_url ,
                require_continuity =args .require_continuity ,
                lottery_hk_url =args .lottery_hk_url ,
                github_dataset_url =getattr (args ,"github_dataset_url",_m_constants.GITHUB_DATASET_API_DEFAULT ),
                )
            else :
                records ,source_label ,used_source_url =_m_sources.fetch_online_records_with_multi_fallback (
                args .official_url ,
                third_party_urls ,
                third_party_max_pages =args .third_party_max_pages ,
                marksix6_url =args .marksix6_url ,
                lottery_hk_url =args .lottery_hk_url ,
                )
            if args .require_continuity :
                missing =_m_domain.missing_issues_since_latest (conn ,records )
                if missing :
                    raise RuntimeError (
                    f"Continuity check failed. Missing {len (missing )} issues, sample={','.join (missing [:10 ])}"
                    )
            total ,inserted ,updated =_m_services.sync_from_records (conn ,records ,source =source_label )
        else :
            raise ValueError (f"Unsupported sync source: {args .source }")

        mined_cfg ,reviewed ,bt_issues ,bt_runs ,issue ,patched =_m_services.refresh_after_sync (
        conn ,
        remine =args .remine ,
        with_backtest =args .with_backtest ,
        )
        latest =_m_queries.get_latest_draw (conn )
        _m_queries.record_sync_state (
        conn ,
        source_label ,
        used_source_url ,
        str (latest ["issue_no"])if latest else "",
        )
        print (f"Sync done. total={total }, inserted={inserted }, updated={updated }, reviewed={reviewed }, next_prediction={_m_domain.display_issue (issue )}")
        print (f"Mined config: {json .dumps (mined_cfg ,ensure_ascii =False )}")
        if bt_issues >0 :
            print (f"Backtest updated. issues={bt_issues }, strategy_runs={bt_runs }")
        if used_source_url :
            print (f"Sync source: {used_source_url }")
        if patched >0 :
            print (f"Patched missing special picks: {patched }")
    finally :
        conn .close ()


def cmd_watch (args :argparse .Namespace )->None :
    if args .interval <=0 :
        raise ValueError ("--interval must be greater than 0")
    print (f"[watch] started interval={args .interval :g}s source=latest",flush =True )
    polls =0 
    while True :
    # Open a fresh connection for each poll: the storage layer reads an
    # immutable snapshot, so a long-lived connection would never see draws
    # committed by other writers (and would clobber them on its next write).
        conn =_m_queries.connect_db (args .db )
        try :
            _m_queries.init_db (conn )
            try :
                changed =_m_services.sync_latest_once (conn ,args )
                if not changed :
                    latest =_m_queries.get_latest_draw (conn )
                    latest_issue =str (latest ["issue_no"])if latest else "--"
                    print (f"[watch] no new draw latest={_m_domain.display_issue (latest_issue )}",flush =True )
            except Exception as exc :
                conn .rollback ()
                print (f"[watch] error: {exc }",flush =True )
                if args .once :
                    raise 
        finally :
            conn .close ()
        polls +=1 
        if args .once or (args .max_polls >0 and polls >=args .max_polls ):
            break 
        time .sleep (args .interval )
    print ("[watch] stopped",flush =True )


def cmd_predict (args :argparse .Namespace )->None :
    conn =_m_queries.connect_db (args .db )
    try :
        _m_queries.init_db (conn )
        issue =_m_services.generate_predictions (conn ,issue_no =args .issue )
        patched =_m_services.backfill_missing_special_picks (conn )
        print (f"Predictions generated for {_m_domain.display_issue (issue )}")
        if patched >0 :
            print (f"Patched missing special picks: {patched }")
    finally :
        conn .close ()


def cmd_review (args :argparse .Namespace )->None :
    conn =_m_queries.connect_db (args .db )
    try :
        _m_queries.init_db (conn )
        reviewed =_m_services.review_issue (conn ,args .issue )if args .issue else _m_services.review_latest (conn )
        print (f"Reviewed runs: {reviewed }")
    finally :
        conn .close ()


def cmd_show (args :argparse .Namespace )->None :
    conn =_m_queries.connect_db (args .db )
    try :
        version =int (conn .execute ("PRAGMA user_version").fetchone ()[0 ])
        if version !=_m_constants.SCHEMA_VERSION :
            _m_queries.init_db (conn )
        print_dashboard (conn )
        if getattr (args ,"mc",False ):
            _m_diagnostics.print_mc_diagnostics (
            _m_diagnostics.mc_null_diagnostics (
            conn ,
            runs =getattr (args ,"mc_runs",_m_diagnostics.MC_DEFAULT_RUNS ),
            seed =getattr (args ,"mc_seed",_m_diagnostics.MC_DEFAULT_SEED ),
            )
            )
        if getattr (args ,"bayes",False ):
            _m_diagnostics.print_bayes_uniformity_diagnostics (
            _m_diagnostics.bayes_uniformity_diagnostics (conn ,alpha =_m_diagnostics.BAYES_DEFAULT_PRIOR_ALPHA )
            )
            _m_diagnostics.print_bayes_strategy_shrinkage (
            _m_diagnostics.bayes_strategy_shrinkage (conn ,prior_sd =_m_diagnostics.BAYES_DEFAULT_PRIOR_SD )
            )
            _m_diagnostics.print_bayes_decision_diagnostics (
            _m_diagnostics.bayes_decision_diagnostics (
            conn ,
            jackpot =_m_diagnostics.DEFAULT_JACKPOT_HKD ,
            stake =_m_diagnostics.DEFAULT_TICKET_STAKE_HKD ,
            risk_aversion =_m_diagnostics.BAYES_DEFAULT_RISK_AVERSION ,
            )
            )
    finally :
        conn .close ()


def cmd_bayes (args :argparse .Namespace )->None :
    conn =_m_queries.connect_db (args .db )
    try :
        version =int (conn .execute ("PRAGMA user_version").fetchone ()[0 ])
        if version !=_m_constants.SCHEMA_VERSION :
            _m_queries.init_db (conn )
        only =getattr (args ,"only","all")
        if only in ("all","uniformity"):
            _m_diagnostics.print_bayes_uniformity_diagnostics (
            _m_diagnostics.bayes_uniformity_diagnostics (
            conn ,
            alpha =getattr (args ,"alpha",_m_diagnostics.BAYES_DEFAULT_PRIOR_ALPHA ),
            )
            )
        if only in ("all","shrinkage"):
            _m_diagnostics.print_bayes_strategy_shrinkage (
            _m_diagnostics.bayes_strategy_shrinkage (
            conn ,
            prior_sd =getattr (args ,"prior_sd",_m_diagnostics.BAYES_DEFAULT_PRIOR_SD ),
            )
            )
        if only in ("all","decision"):
            _m_diagnostics.print_bayes_decision_diagnostics (
            _m_diagnostics.bayes_decision_diagnostics (
            conn ,
            jackpot =getattr (args ,"jackpot",_m_diagnostics.DEFAULT_JACKPOT_HKD ),
            stake =getattr (args ,"stake",_m_diagnostics.DEFAULT_TICKET_STAKE_HKD ),
            risk_aversion =getattr (args ,"risk_aversion",_m_diagnostics.BAYES_DEFAULT_RISK_AVERSION ),
            strategy =getattr (args ,"strategy",None ),
            )
            )
    finally :
        conn .close ()


def cmd_mc (args :argparse .Namespace )->None :
    conn =_m_queries.connect_db (args .db )
    try :
        version =int (conn .execute ("PRAGMA user_version").fetchone ()[0 ])
        if version !=_m_constants.SCHEMA_VERSION :
            _m_queries.init_db (conn )
        runs =args .runs 
        seed =args .seed 
        only =getattr (args ,"only","all")
        if only in ("all","null"):
            _m_diagnostics.print_mc_diagnostics (_m_diagnostics.mc_null_diagnostics (conn ,runs =runs ,seed =seed ))
        if only in ("all","pools"):
            _m_diagnostics.print_mc_pool_diagnostics (_m_diagnostics.mc_pool_diagnostics (conn ,runs =runs ,seed =seed ))
        if only in ("all","bankroll"):
            _m_diagnostics.print_mc_bankroll_diagnostics (
            _m_diagnostics.mc_bankroll_diagnostics (
            conn ,
            runs =runs ,
            seed =seed ,
            season_draws =getattr (args ,"season_draws",_m_diagnostics.DEFAULT_SEASON_DRAWS ),
            jackpot =getattr (args ,"jackpot",_m_diagnostics.DEFAULT_JACKPOT_HKD ),
            stake =getattr (args ,"stake",_m_diagnostics.DEFAULT_TICKET_STAKE_HKD ),
            strategy =getattr (args ,"strategy",None ),
            )
            )
    finally :
        conn .close ()


def cmd_backtest (args :argparse .Namespace )->None :
    conn =_m_queries.connect_db (args .db )
    try :
        _m_queries.init_db (conn )
        if args .remine :
        # Backtest mines each 50-issue bucket itself; --remine only clears
        # the persistent cache so the next live ensure recomputes it.
            _m_queries.set_model_state (conn ,_m_constants.MINED_CONFIG_KEY ,"")
            conn .maybe_commit ()
        issues ,runs =_m_services.run_historical_backtest (
        conn ,
        min_history =args .min_history ,
        rebuild =args .rebuild ,
        progress_every =args .progress_every ,
        )
        print (f"Backtest done. issues={issues }, strategy_runs={runs }, rebuild={args .rebuild }")
    except Exception :
        conn .rollback ()
        raise 
    finally :
        conn .close ()


def cmd_mine (args :argparse .Namespace )->None :
    conn =_m_queries.connect_db (args .db )
    try :
        _m_queries.init_db (conn )
        cfg =_m_strategies.ensure_mined_pattern_config (conn ,force =True )
        print (f"Mine done. config={json .dumps (cfg ,ensure_ascii =False )}")
    finally :
        conn .close ()


def build_parser ()->argparse .ArgumentParser :
    p =argparse .ArgumentParser (description ="Local Mark Six predictor (Python + Parquet/DuckDB)")
    p .add_argument ("--db",default =_m_constants.DB_PATH_DEFAULT ,help =f"Parquet data directory (default: {_m_constants.DB_PATH_DEFAULT })")
    p .add_argument ("--update",action ="store_true",help ="Quick sync (same as sync)")
    p .add_argument ("--updata",action ="store_true",help =argparse .SUPPRESS )
    p .add_argument (
    "--source",
    choices =["official","third_party","marksix6","github","latest","auto"],
    default ="auto",
    help ="Data source mode: latest=Marksix6/official first with continuity-aware history fallback; github=full public dataset",
    )
    p .add_argument ("--remine",action ="store_true",help ="Re-mine pattern config before sync/backtest")
    p .add_argument ("--with-backtest",action ="store_true",help ="Run incremental backtest after sync")
    p .add_argument ("--official-url",default =_m_constants.OFFICIAL_URL_DEFAULT ,help ="Official result JSON URL")
    p .add_argument ("--marksix6-url",default =_m_constants.MARKSIX6_URL_DEFAULT ,help ="Marksix6 latest result JSON URL")
    p .add_argument ("--lottery-hk-url",default =_m_constants.LOTTERY_HK_URL_DEFAULT ,help ="Lottery.hk results URL")
    p .add_argument ("--github-dataset-url",default =_m_constants.GITHUB_DATASET_API_DEFAULT ,help =f"GitHub Contents API URL for the public draw dataset (default: {_m_constants.GITHUB_DATASET_API_DEFAULT }); empty string disables it")
    p .add_argument (
    "--third-party-url",
    action ="append",
    default =[],
    help ="Third-party API URL (JSON/CSV). Can be repeated or comma-separated. If omitted, built-in defaults are used.",
    )
    p .add_argument (
    "--third-party-max-pages",
    type =int ,
    default =_m_constants.THIRD_PARTY_MAX_PAGES_DEFAULT ,
    help ="Max pages for HTML-style third-party sources (e.g. Lottolyzer).",
    )
    p .add_argument ("--require-continuity",action ="store_true",default =True ,help ="Fail update when issue sequence has gaps")
    p .add_argument ("--no-require-continuity",dest ="require_continuity",action ="store_false",help ="Allow gaps")
    sub =p .add_subparsers (dest ="command",required =False )

    p_boot =sub .add_parser ("bootstrap",help ="Import online history into Parquet and generate next issue predictions")
    p_boot .add_argument (
    "--source",
    choices =["official","third_party","marksix6","github","auto"],
    default ="auto",
    help ="Data source mode (github imports the full public history dataset)",
    )
    p_boot .add_argument ("--official-url",default =_m_constants.OFFICIAL_URL_DEFAULT ,help ="Official result JSON URL")
    p_boot .add_argument ("--marksix6-url",default =_m_constants.MARKSIX6_URL_DEFAULT ,help ="Marksix6 latest result JSON URL")
    p_boot .add_argument ("--lottery-hk-url",default =_m_constants.LOTTERY_HK_URL_DEFAULT ,help ="Lottery.hk results URL")
    p_boot .add_argument ("--github-dataset-url",default =_m_constants.GITHUB_DATASET_API_DEFAULT ,help ="GitHub dataset API URL; empty string disables it")
    p_boot .add_argument (
    "--third-party-url",
    action ="append",
    default =[],
    help ="Third-party API URL (JSON/CSV). Can be repeated or comma-separated. If omitted, built-in defaults are used.",
    )
    p_boot .add_argument (
    "--third-party-max-pages",
    type =int ,
    default =_m_constants.THIRD_PARTY_MAX_PAGES_DEFAULT ,
    help ="Max pages for HTML-style third-party sources (e.g. Lottolyzer).",
    )
    p_boot .set_defaults (func =cmd_bootstrap )

    p_sync =sub .add_parser ("sync",help ="Sync draws into Parquet, review latest, generate next prediction")
    p_sync .add_argument (
    "--source",
    choices =["official","third_party","marksix6","github","latest","auto"],
    default ="auto",
    help ="Data source mode (github imports the full public history dataset)",
    )
    p_sync .add_argument ("--official-url",default =_m_constants.OFFICIAL_URL_DEFAULT ,help ="Official result JSON URL")
    p_sync .add_argument ("--marksix6-url",default =_m_constants.MARKSIX6_URL_DEFAULT ,help ="Marksix6 latest result JSON URL")
    p_sync .add_argument ("--lottery-hk-url",default =_m_constants.LOTTERY_HK_URL_DEFAULT ,help ="Lottery.hk results URL")
    p_sync .add_argument ("--github-dataset-url",default =_m_constants.GITHUB_DATASET_API_DEFAULT ,help ="GitHub dataset API URL; empty string disables it")
    p_sync .add_argument (
    "--third-party-url",
    action ="append",
    default =[],
    help ="Third-party API URL (JSON/CSV). Can be repeated or comma-separated. If omitted, built-in defaults are used.",
    )
    p_sync .add_argument (
    "--third-party-max-pages",
    type =int ,
    default =_m_constants.THIRD_PARTY_MAX_PAGES_DEFAULT ,
    help ="Max pages for HTML-style third-party sources (e.g. Lottolyzer).",
    )
    p_sync .add_argument ("--require-continuity",action ="store_true",default =True ,help ="Fail update when issue sequence has gaps")
    p_sync .add_argument ("--no-require-continuity",dest ="require_continuity",action ="store_false",help ="Allow gaps")
    p_sync .add_argument ("--with-backtest",action ="store_true",help ="Run incremental backtest after sync")
    p_sync .set_defaults (func =cmd_sync )

    p_watch =sub .add_parser ("watch",help ="Poll latest online data and keep predictions fresh")
    p_watch .add_argument ("--interval",type =float ,default =300 ,help ="Seconds between checks (default: 300)")
    p_watch .add_argument ("--once",action ="store_true",help ="Run one check and exit")
    p_watch .add_argument ("--max-polls",type =int ,default =0 ,help ="Stop after N checks (0 = unlimited)")
    p_watch .add_argument ("--official-url",default =_m_constants.OFFICIAL_URL_DEFAULT ,help ="Official result JSON URL")
    p_watch .add_argument ("--marksix6-url",default =_m_constants.MARKSIX6_URL_DEFAULT ,help ="Marksix6 latest result JSON URL")
    p_watch .add_argument ("--lottery-hk-url",default =_m_constants.LOTTERY_HK_URL_DEFAULT ,help ="Lottery.hk results URL")
    p_watch .add_argument ("--github-dataset-url",default =_m_constants.GITHUB_DATASET_API_DEFAULT ,help ="GitHub dataset API URL; empty string disables it")
    p_watch .add_argument (
    "--third-party-url",
    action ="append",
    default =[],
    help ="Third-party API URL (JSON/CSV). Can be repeated or comma-separated.",
    )
    p_watch .add_argument (
    "--third-party-max-pages",
    type =int ,
    default =_m_constants.THIRD_PARTY_MAX_PAGES_DEFAULT ,
    help ="Max pages for HTML-style third-party sources.",
    )
    p_watch .add_argument ("--require-continuity",action ="store_true",default =True ,help ="Fail updates with issue gaps")
    p_watch .add_argument ("--no-require-continuity",dest ="require_continuity",action ="store_false",help ="Allow gaps")
    p_watch .add_argument ("--with-backtest",action ="store_true",help ="Run incremental backtest when new draws arrive")
    p_watch .add_argument ("--remine",action ="store_true",help ="Re-mine pattern config when new draws arrive")
    p_watch .set_defaults (func =cmd_watch )

    p_predict =sub .add_parser ("predict",help ="Generate predictions for next or specified issue")
    p_predict .add_argument ("--issue",help ="Target issue, e.g. 26/023")
    p_predict .set_defaults (func =cmd_predict )

    p_review =sub .add_parser ("review",help ="Review pending runs for latest or specified issue")
    p_review .add_argument ("--issue",help ="Issue to review, e.g. 26/022")
    p_review .set_defaults (func =cmd_review )

    p_show =sub .add_parser ("show",help ="Show local dashboard summary")
    p_show .add_argument ("--mc",action ="store_true",help ="Also run exact-null Monte Carlo diagnostics")
    p_show .add_argument ("--mc-runs",type =int ,default =_m_diagnostics.MC_DEFAULT_RUNS ,help =f"MC replicates when --mc is set (default: {_m_diagnostics.MC_DEFAULT_RUNS })")
    p_show .add_argument ("--mc-seed",type =int ,default =_m_diagnostics.MC_DEFAULT_SEED ,help =f"MC RNG seed when --mc is set (default: {_m_diagnostics.MC_DEFAULT_SEED })")
    p_show .add_argument ("--bayes",action ="store_true",help ="Also run Bayesian diagnostics")
    p_show .set_defaults (func =cmd_show )

    p_mc =sub .add_parser ("mc",help ="Monte Carlo diagnostics: exact null, candidate pools and bankroll variance")
    p_mc .add_argument ("--runs",type =int ,default =_m_diagnostics.MC_DEFAULT_RUNS ,help =f"Number of MC replicates (default: {_m_diagnostics.MC_DEFAULT_RUNS }, minimum 100)")
    p_mc .add_argument ("--seed",type =int ,default =_m_diagnostics.MC_DEFAULT_SEED ,help =f"RNG seed for reproducibility (default: {_m_diagnostics.MC_DEFAULT_SEED })")
    p_mc .add_argument ("--only",choices =["all","null","pools","bankroll"],default ="all",help ="Which diagnostic block to run (default: all)")
    p_mc .add_argument ("--season-draws",type =int ,default =_m_diagnostics.DEFAULT_SEASON_DRAWS ,help =f"Draws per simulated bankroll season (default: {_m_diagnostics.DEFAULT_SEASON_DRAWS })")
    p_mc .add_argument ("--jackpot",type =float ,default =_m_diagnostics.DEFAULT_JACKPOT_HKD ,help =f"Illustrative 1st prize HKD without rollover (default: {_m_diagnostics.DEFAULT_JACKPOT_HKD :g})")
    p_mc .add_argument ("--stake",type =float ,default =_m_diagnostics.DEFAULT_TICKET_STAKE_HKD ,help =f"Stake per straight ticket HKD (default: {_m_diagnostics.DEFAULT_TICKET_STAKE_HKD :g})")
    p_mc .add_argument ("--strategy",help ="Replay a specific strategy's actual 6+1 picks in the bankroll comparison")
    p_mc .set_defaults (func =cmd_mc )

    p_bayes =sub .add_parser ("bayes",help ="Bayesian diagnostics: uniformity, shrinkage and expected utility")
    p_bayes .add_argument ("--only",choices =["all","uniformity","shrinkage","decision"],default ="all",help ="Which diagnostic block to run (default: all)")
    p_bayes .add_argument ("--alpha",type =float ,default =_m_diagnostics.BAYES_DEFAULT_PRIOR_ALPHA ,help =f"Dirichlet prior concentration per number (default: {_m_diagnostics.BAYES_DEFAULT_PRIOR_ALPHA :g})")
    p_bayes .add_argument ("--prior-sd",type =float ,default =_m_diagnostics.BAYES_DEFAULT_PRIOR_SD ,help =f"Prior SD of excess main hits per draw (default: {_m_diagnostics.BAYES_DEFAULT_PRIOR_SD :g})")
    p_bayes .add_argument ("--jackpot",type =float ,default =_m_diagnostics.DEFAULT_JACKPOT_HKD ,help =f"Illustrative 1st prize HKD without rollover (default: {_m_diagnostics.DEFAULT_JACKPOT_HKD :g})")
    p_bayes .add_argument ("--stake",type =float ,default =_m_diagnostics.DEFAULT_TICKET_STAKE_HKD ,help =f"Stake per straight ticket HKD (default: {_m_diagnostics.DEFAULT_TICKET_STAKE_HKD :g})")
    p_bayes .add_argument ("--risk-aversion",type =float ,default =_m_diagnostics.BAYES_DEFAULT_RISK_AVERSION ,help =f"CARA risk aversion gamma per HKD (default: {_m_diagnostics.BAYES_DEFAULT_RISK_AVERSION :g})")
    p_bayes .add_argument ("--strategy",help ="Replay a specific strategy's actual 6+1 picks in the decision summary")
    p_bayes .set_defaults (func =cmd_bayes )

    p_backtest =sub .add_parser ("backtest",help ="Run historical backtest for all draw issues")
    p_backtest .add_argument ("--min-history",type =int ,default =20 ,help ="Min history window before first backtest issue")
    p_backtest .add_argument ("--rebuild",action ="store_true",help ="Rebuild reviewed backtest runs from scratch")
    p_backtest .add_argument ("--remine",action ="store_true",help ="Re-mine pattern config before backtest")
    p_backtest .add_argument (
    "--progress-every",
    type =int ,
    default =50 ,
    help ="Print backtest progress every N processed issues (0 to disable)",
    )
    p_backtest .set_defaults (func =cmd_backtest )

    p_mine =sub .add_parser ("mine",help ="Mine best pattern parameters from history")
    p_mine .set_defaults (func =cmd_mine )

    p_freshness =sub .add_parser ("freshness",help ="Report data freshness (newest draw age and sync/check liveness)")
    p_freshness .add_argument ("--strict",action ="store_true",help ="Exit non-zero when data is stale or unknown")
    p_freshness .add_argument ("--no-record",action ="store_true",help ="Do not persist the verdict to model_state")
    p_freshness .set_defaults (func =cmd_freshness )

    p_audit =sub .add_parser (
    "audit-issues",
    help ="Audit issue continuity: format, ordering, gaps, duplicates, cross-field consistency",
    )
    p_audit .add_argument ("--sql-limit",type =int ,default =20 ,help ="Max rows per SQL audit check (default: 20)")
    p_audit .add_argument (
    "--probe-sources",
    action ="store_true",
    help ="Also health-check all configured remote sources (network access)",
    )
    p_audit .set_defaults (func =cmd_audit_issues )

    p_verify =sub .add_parser (
    "verify-predictions",
    help ="Verify prediction reproducibility, review fields, constraint coverage and baselines",
    )
    p_verify .add_argument ("--issue",help ="Target issue to reproduce (default: next issue)")
    p_verify .add_argument ("--sql-limit",type =int ,default =20 ,help ="Max rows per SQL audit check (default: 20)")
    p_verify .set_defaults (func =cmd_verify_predictions )

    p_check =sub .add_parser ("check",help ="Check Parquet integrity and strict record invariants")
    p_check .set_defaults (func =cmd_check )

    p_maintain =sub .add_parser ("maintain",help ="Validate the store and optionally rewrite Parquet files")
    p_maintain .add_argument ("--vacuum",action ="store_true",help ="Rewrite all Parquet files with ZSTD compression")
    p_maintain .set_defaults (func =cmd_maintain )

    return p 


def main ()->None :
    parser =build_parser ()
    args =parser .parse_args ()
    if args .update or args .updata :
        cmd_sync (args )
        return 
    if not args .command :
        parser .error ("Please provide a subcommand, or use --update.")
    args .func (args )
