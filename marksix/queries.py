"""marksix.queries — generated from the former marksix_local.py monolith."""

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

from marksix import domain as _m_domain


def connect_db (db_path :str =_m_constants.DB_PATH_DEFAULT )->DuckDBDatabase :
    """Open (or create) the Parquet directory through DuckDB read_parquet."""
    return DuckDBDatabase (db_path )


def init_db (conn :DuckDBDatabase )->None :
    """Ensure the Parquet store has the required tables."""
    if not isinstance (conn ,DuckDBDatabase ):
        raise TypeError ("init_db requires a DuckDBDatabase connection")


def _table_exists (conn :DuckDBDatabase ,table :str )->bool :
    return (
    conn .execute (
    "SELECT 1 FROM information_schema.tables "
    "WHERE table_schema = 'main' AND table_name = ?",
    (table ,),
    ).fetchone ()
    is not None 
    )


def _column_exists (conn :DuckDBDatabase ,table :str ,column :str )->bool :
    return (
    conn .execute (
    "SELECT 1 FROM information_schema.columns "
    "WHERE table_schema = 'main' AND table_name = ? AND column_name = ?",
    (table ,column ),
    ).fetchone ()
    is not None 
    )


def validate_database_records (
conn :DuckDBDatabase ,limit :int =20 ,allow_incomplete_legacy :bool =False 
)->List [str ]:
    """Validate row invariants with DuckDB SQL; strict mode checks completeness."""
    return audit_legacy_tables (
    conn ,strict =not allow_incomplete_legacy ,limit =limit 
    )


def validate_schema_objects (conn :DuckDBDatabase )->List [str ]:
    required_tables =(
    "draws",
    "prediction_runs",
    "prediction_picks",
    "prediction_pools",
    "model_state",
    )
    issues =[
    f"schema object missing: table {table }"
    for table in required_tables 
    if not _table_exists (conn ,table )
    ]
    return issues 


def get_database_status (conn :DuckDBDatabase )->Dict [str ,object ]:
    tables =("draws","prediction_runs","prediction_picks","prediction_pools","model_state")
    counts ={
    table :int (conn .execute (f"SELECT COUNT(*) FROM {table }").fetchone ()[0 ])
    if _table_exists (conn ,table )
    else 0 
    for table in tables 
    }
    issues =validate_database_records (conn )
    return {
    "schema_version":int (conn .execute ("PRAGMA user_version").fetchone ()[0 ]),
    "counts":counts ,
    "integrity_check":["ok"]if not issues else list (issues [:5 ]),
    "foreign_key_check":[],
    "schema_object_issues":validate_schema_objects (conn ),
    "record_issues":issues ,
    "page_count":0 ,
    "freelist_count":0 ,
    "journal_mode":str (conn .execute ("PRAGMA journal_mode").fetchone ()[0 ]),
    "storage":"parquet",
    "database":conn .db_info ,
    }


def get_model_state (conn :DatabaseConnection ,key :str )->Optional [str ]:
    row =conn .execute ("SELECT value FROM model_state WHERE key = ?",(key ,)).fetchone ()
    return str (row ["value"])if row else None 


def set_model_state (conn :DatabaseConnection ,key :str ,value :str )->None :
    now =_m_domain.utc_now ()
    conn .execute (
    """
        INSERT INTO model_state(key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
    (key ,value ,now ),
    )


def record_sync_state (
conn :DatabaseConnection ,
source :str ,
source_url :str ,
latest_issue :str ,
checked_only :bool =False ,
)->None :
    prefix ="last_check"if checked_only else "last_sync"
    set_model_state (conn ,f"{prefix }_at",_m_domain.utc_now ())
    set_model_state (conn ,f"{prefix }_source",source )
    set_model_state (conn ,f"{prefix }_url",source_url )
    set_model_state (conn ,f"{prefix }_issue",latest_issue )
    conn .maybe_commit ()


def get_sync_state (conn :DatabaseConnection )->Dict [str ,str ]:
    keys =[
    "last_sync_at",
    "last_sync_source",
    "last_sync_url",
    "last_sync_issue",
    "last_check_at",
    "last_check_source",
    "last_check_url",
    "last_check_issue",
    ]
    return {key :value for key in keys if (value :=get_model_state (conn ,key ))is not None }


def _parse_state_time (value :object )->Optional [datetime ]:
    """Parse an ISO-8601 state timestamp into an aware UTC datetime."""
    text =str (value or "").strip ()
    if not text :
        return None 
    try :
        parsed =datetime .fromisoformat (text )
    except ValueError :
        return None 
    if parsed .tzinfo is None :
        parsed =parsed .replace (tzinfo =timezone .utc )
    return parsed .astimezone (timezone .utc )


def assess_freshness (
conn :DatabaseConnection ,
*,
now :Optional [datetime ]=None ,
max_draw_age_days :float =_m_constants.FRESHNESS_MAX_DRAW_AGE_DAYS ,
max_check_age_seconds :float =_m_constants.FRESHNESS_MAX_CHECK_AGE_SECONDS ,
)->Dict [str ,object ]:
    """Evaluate whether local draws and the sync loop are still fresh.

    Pure read: never mutates the database, so every page render and monitor
    tick sees the real current state. Two independent signals are checked:
      * newest draw past its calendar-based deadline (modal next-draw gap by
        weekday + grace, extended to Jan 2 + grace across the year-end season break;
        never earlier than ``max_draw_age_days``) -> data is behind;
      * last sync/check older than ``max_check_age_seconds`` -> the automatic
        freshness loop is no longer running.
    """
    reference =now or datetime .now (timezone .utc )
    if reference .tzinfo is None :
        reference =reference .replace (tzinfo =timezone .utc )
    reference =reference .astimezone (timezone .utc )
    state =get_sync_state (conn )
    latest =get_latest_draw (conn )
    reasons :List [str ]=[]
    status ="fresh"

    latest_issue =str (latest ["issue_no"])if latest else ""
    latest_draw_date =str (latest ["draw_date"])if latest else ""
    draw_dt :Optional [datetime ]=None 
    draw_age_days :Optional [float ]=None 
    expected_next_draw_date =""
    overdue_due_date =""
    if latest_draw_date :
        normalized =_m_domain._parse_date (latest_draw_date )
        if normalized :
            draw_dt =datetime .strptime (normalized ,"%Y-%m-%d").replace (tzinfo =timezone .utc )
    if latest is None :
        status ="unknown"
        reasons .append ("no_draws")
    elif draw_dt is None :
        status ="unknown"
        reasons .append ("invalid_draw_date")
    else :
        draw_age_days =max (0.0 ,(reference -draw_dt ).total_seconds ()/86400.0 )
        due_dt ,expected_next_draw_date =_m_domain._freshness_due_dates (draw_dt ,max_draw_age_days )
        overdue_due_date =due_dt .date ().isoformat ()
        if reference >due_dt :
            status ="stale"
            reasons .append ("draw_overdue")

    checked_at =""
    check_age_seconds :Optional [float ]=None 
    candidates =[state .get (k )for k in ("last_sync_at","last_check_at")]
    usable =[
    (str (text ),dt )
    for text in candidates 
    if str (text or "").strip ()
    if (dt :=_parse_state_time (text ))is not None 
    ]
    if usable :
        checked_at ,checked_dt =max (usable ,key =lambda item :item [1 ])
        check_age_seconds =max (0.0 ,(reference -checked_dt ).total_seconds ())
        if check_age_seconds >max_check_age_seconds :
            status ="stale"
            reasons .append ("check_overdue")
    else :
        if status !="unknown":
            status ="stale"
        reasons .append ("no_check_signal")

    return {
    "status":status ,
    "reasons":reasons ,
    "latest_issue":latest_issue ,
    "latest_draw_date":latest_draw_date ,
    "draw_age_days":draw_age_days ,
    "expected_next_draw_date":expected_next_draw_date ,
    "overdue_due_date":overdue_due_date ,
    "checked_at":checked_at ,
    "check_age_seconds":check_age_seconds ,
    "sync_at":str (state .get ("last_sync_at")or ""),
    "next_issue":_m_domain.next_issue (latest_issue ,latest_draw_date )if latest_issue else "",
    "max_draw_age_days":max_draw_age_days ,
    "max_check_age_seconds":max_check_age_seconds ,
    }


def record_freshness_state (conn :DatabaseConnection ,report :Dict [str ,object ])->None :
    """Persist the latest freshness verdict for external monitors and logs."""
    reasons =report .get ("reasons")or []
    values =(
    str (report .get ("status")or "unknown"),
    _m_domain.utc_now (),
    ",".join (str (r )for r in reasons ),
    str (report .get ("latest_issue")or ""),
    )
    for key ,value in zip (_m_constants.FRESHNESS_STATE_KEYS ,values ):
        set_model_state (conn ,key ,value )
    conn .maybe_commit ()


def get_freshness_state (conn :DatabaseConnection )->Dict [str ,str ]:
    return {
    key :value 
    for key in _m_constants.FRESHNESS_STATE_KEYS 
    if (value :=get_model_state (conn ,key ))is not None 
    }


def has_any_draw (conn :DatabaseConnection )->bool :
    row =conn .execute ("SELECT 1 FROM draws LIMIT 1").fetchone ()
    return row is not None 


def load_recent_draws (conn :DatabaseConnection ,limit :int =120 )->List [List [int ]]:
    rows =conn .execute (
    "SELECT numbers_json FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT ?",
    (limit ,),
    ).fetchall ()
    return [json .loads (r ["numbers_json"])for r in rows ]


def get_pool_numbers_for_run (conn :DatabaseConnection ,run_id :int ,pool_size :int =6 )->List [int ]:
    row =conn .execute (
    "SELECT numbers_json FROM prediction_pools WHERE run_id = ? AND pool_size = ?",
    (run_id ,int (pool_size )),
    ).fetchone ()
    if not row :
        return []
    try :
        nums =json .loads (row ["numbers_json"])
    except Exception :
        return []
    return [int (n )for n in nums if isinstance (n ,(int ,float ))or str (n ).isdigit ()]


def load_draw_rows_before_issue (conn :DatabaseConnection ,issue_no :str )->List [sqlite3 .Row ]:
    target_key =_m_domain.issue_sort_key (issue_no )
    if target_key is None :
        raise ValueError (f"Invalid issue number: {issue_no }")
    return [
    row 
    for row in _draws_ordered_asc (conn )
    if (_m_domain.issue_sort_key (str (row ["issue_no"]))or -1 )<target_key 
    ]


def _draws_ordered_asc (conn :DatabaseConnection )->List [sqlite3 .Row ]:
    return conn .execute (
    "SELECT issue_no, draw_date, numbers_json, special_number FROM draws ORDER BY draw_date ASC, issue_no ASC"
    ).fetchall ()


def get_latest_draw (conn :DatabaseConnection )->Optional [sqlite3 .Row ]:
    return conn .execute (
    "SELECT issue_no, draw_date, numbers_json, special_number FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1"
    ).fetchone ()


def get_pending_runs (conn :DatabaseConnection ,limit :int =12 )->List [sqlite3 .Row ]:
    return conn .execute (
    "SELECT id, issue_no, strategy, created_at FROM prediction_runs WHERE status='PENDING' ORDER BY created_at DESC LIMIT ?",
    (limit ,),
    ).fetchall ()


def get_review_stats (conn :DatabaseConnection )->List [sqlite3 .Row ]:
    return conn .execute (
    """
        SELECT
          strategy,
          COUNT(*) AS c,
          AVG(hit_count) AS avg_hit,
          AVG(hit_rate) AS avg_rate,
          AVG(hit_count_10) AS avg_hit_10,
          AVG(hit_rate_10) AS avg_rate_10,
          AVG(hit_count_14) AS avg_hit_14,
          AVG(hit_rate_14) AS avg_rate_14,
          AVG(hit_count_20) AS avg_hit_20,
          AVG(hit_rate_20) AS avg_rate_20,
          AVG(COALESCE(special_hit, 0)) AS special_rate,
          AVG(CASE WHEN hit_count >= 1 THEN 1.0 ELSE 0.0 END) AS hit1_rate,
          AVG(CASE WHEN hit_count >= 2 THEN 1.0 ELSE 0.0 END) AS hit2_rate
        FROM prediction_runs
        WHERE status='REVIEWED'
        GROUP BY strategy
        ORDER BY avg_rate DESC, strategy ASC
        """
    ).fetchall ()


def get_recent_reviews (conn :DatabaseConnection ,limit :int =20 )->List [sqlite3 .Row ]:
    return conn .execute (
    """
        SELECT issue_no, strategy, hit_count, hit_rate, COALESCE(special_hit, 0) AS special_hit, reviewed_at
        FROM prediction_runs
        WHERE status='REVIEWED'
        ORDER BY reviewed_at DESC
        LIMIT ?
        """,
    (limit ,),
    ).fetchall ()


def get_draw_issues_desc (conn :DatabaseConnection ,limit :int =300 )->List [str ]:
    rows =conn .execute (
    "SELECT issue_no FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT ?",
    (limit ,),
    ).fetchall ()
    return [str (r ["issue_no"])for r in rows ]


def get_reviewed_runs_for_issue (conn :DatabaseConnection ,issue_no :str )->List [sqlite3 .Row ]:
    return conn .execute (
    """
        SELECT
          id, issue_no, strategy,
          hit_count, hit_rate,
          hit_count_10, hit_rate_10,
          hit_count_14, hit_rate_14,
          hit_count_20, hit_rate_20,
          COALESCE(special_hit, 0) AS special_hit
        FROM prediction_runs
        WHERE issue_no = ? AND status = 'REVIEWED'
        ORDER BY strategy ASC
        """,
    (issue_no ,),
    ).fetchall ()


def get_picks_for_runs (
conn :DatabaseConnection ,
run_ids :Sequence [int ],
)->Dict [int ,Tuple [List [int ],Optional [int ]]]:
    """Batched variant of :func:`get_picks_for_run` keyed by run id."""
    ids =[int (rid )for rid in run_ids ]
    mains :Dict [int ,List [int ]]={rid :[]for rid in ids }
    specials :Dict [int ,Optional [int ]]={rid :None for rid in ids }
    chunk_size =400 
    for start in range (0 ,len (ids ),chunk_size ):
        chunk =ids [start :start +chunk_size ]
        placeholders =",".join ("?"for _ in chunk )
        rows =conn .execute (
        f"SELECT run_id, pick_type, number FROM prediction_picks "
        f"WHERE run_id IN ({placeholders }) ORDER BY run_id ASC, rank ASC",
        chunk ,
        ).fetchall ()
        for row in rows :
            run_id =int (row ["run_id"])
            pick_type =row ["pick_type"]
            number =int (row ["number"])
            if pick_type in (None ,"MAIN"):
                mains [run_id ].append (number )
            elif pick_type =="SPECIAL"and specials .get (run_id )is None :
                specials [run_id ]=number 
    return {rid :(mains [rid ],specials [rid ])for rid in ids }


def get_pools_for_runs (
conn :DatabaseConnection ,
run_ids :Sequence [int ],
pool_sizes :Sequence [int ]=(6 ,10 ,14 ,20 ),
)->Dict [int ,Dict [int ,List [int ]]]:
    """Batched pool lookup: ``{run_id: {pool_size: numbers}}``."""
    ids =[int (rid )for rid in run_ids ]
    out :Dict [int ,Dict [int ,List [int ]]]={rid :{}for rid in ids }
    if not ids :
        return out 
    sizes =sorted ({int (size )for size in pool_sizes })
    size_placeholders =",".join ("?"for _ in sizes )
    chunk_size =400 
    for start in range (0 ,len (ids ),chunk_size ):
        chunk =ids [start :start +chunk_size ]
        placeholders =",".join ("?"for _ in chunk )
        rows =conn .execute (
        f"SELECT run_id, pool_size, numbers_json FROM prediction_pools "
        f"WHERE run_id IN ({placeholders }) AND pool_size IN ({size_placeholders })",
        chunk +sizes ,
        ).fetchall ()
        for row in rows :
            run_id =int (row ["run_id"])
            try :
                nums =json .loads (row ["numbers_json"])
            except Exception :
                continue 
            out [run_id ][int (row ["pool_size"])]=[
            int (n )for n in nums if isinstance (n ,(int ,float ))or str (n ).isdigit ()
            ]
    return out 


def get_picks_for_run (conn :DatabaseConnection ,run_id :int )->Tuple [List [int ],Optional [int ]]:
    picks =conn .execute (
    "SELECT pick_type, number FROM prediction_picks WHERE run_id = ? ORDER BY rank ASC",
    (run_id ,),
    ).fetchall ()
    mains =[p ["number"]for p in picks if p ["pick_type"]in (None ,"MAIN")]
    specials =[p ["number"]for p in picks if p ["pick_type"]=="SPECIAL"]
    return mains ,(specials [0 ]if specials else None )
