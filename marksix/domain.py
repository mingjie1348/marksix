"""marksix.domain — generated from the former marksix_local.py monolith."""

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


def _freshness_due_dates (draw_dt :datetime ,max_draw_age_days :float )->Tuple [datetime ,str ]:
    """Return (overdue deadline, expected next draw date) for the latest draw.

    The deadline never fires earlier than the legacy fixed
    ``max_draw_age_days`` floor, and is extended across the year-end season
    break.
    """
    floor_due =draw_dt +timedelta (days =max (float (max_draw_age_days ),0.0 ))
    if (draw_dt .month ,draw_dt .day )>=_m_constants.FRESHNESS_YEAR_END_START :
        season_due =datetime (
        draw_dt .year +1 ,
        _m_constants.FRESHNESS_NEW_SEASON_DUE_MONTH ,
        _m_constants.FRESHNESS_NEW_SEASON_DUE_DAY ,
        tzinfo =draw_dt .tzinfo ,
        )
        season_due_limit =season_due +timedelta (days =_m_constants.FRESHNESS_CALENDAR_GRACE_DAYS )
        return max (floor_due ,season_due_limit ),season_due .date ().isoformat ()
    gap =_m_constants.FRESHNESS_MODAL_NEXT_GAP_DAYS .get (draw_dt .weekday (),3 )
    next_expected =draw_dt +timedelta (days =gap )
    return max (floor_due ,next_expected +timedelta (days =_m_constants.FRESHNESS_CALENDAR_GRACE_DAYS )),next_expected .date ().isoformat ()


@dataclass 
class DrawRecord :
    issue_no :str 
    draw_date :str 
    numbers :List [int ]
    special_number :int 


def utc_now ()->str :
    return datetime .now (timezone .utc ).isoformat ()


def validate_draw_record (record :DrawRecord )->None :
    if parse_issue (record .issue_no )is None :
        raise ValueError (f"Invalid issue number: {record .issue_no }")
    try :
        datetime .strptime (record .draw_date ,"%Y-%m-%d")
    except ValueError as exc :
        raise ValueError (f"Invalid draw date for {record .issue_no }: {record .draw_date }")from exc 
    if len (record .numbers )!=6 or len (set (record .numbers ))!=6 :
        raise ValueError (f"{record .issue_no } must contain 6 unique main numbers")
    if any (
    not isinstance (n ,int )or isinstance (n ,bool )or not (1 <=n <=49 )
    for n in record .numbers 
    ):
        raise ValueError (f"{record .issue_no } contains a main number outside 1-49")
    if (
    not isinstance (record .special_number ,int )
    or isinstance (record .special_number ,bool )
    or not (1 <=record .special_number <=49 )
    ):
        raise ValueError (f"{record .issue_no } has an invalid special number")
    if record .special_number in record .numbers :
        raise ValueError (f"{record .issue_no } special number duplicates a main number")


def _parse_date (date_text :str )->Optional [str ]:
    text =date_text .strip ()
    if not text :
        return None 
    for fmt in ("%Y-%m-%d","%d/%m/%Y","%Y/%m/%d"):
        try :
            return datetime .strptime (text ,fmt ).strftime ("%Y-%m-%d")
        except ValueError :
            pass 
    try :
        return datetime .fromisoformat (text ).strftime ("%Y-%m-%d")
    except ValueError :
        return None 


def parse_issue (issue_no :str )->Optional [Tuple [str ,int ,int ]]:
    parts =issue_no .split ("/")
    if len (parts )!=2 :
        return None 
    year_s ,seq_s =parts 
    if not (year_s .isdigit ()and seq_s .isdigit ()):
        return None 
    if len (year_s )not in (2 ,4 )or len (seq_s )!=3 :
        return None 
    seq =int (seq_s )
    if not (1 <=seq <=366 ):
        return None 
    return year_s ,seq ,len (seq_s )


def issue_sort_key (issue_no :str )->Optional [int ]:
    parsed =parse_issue (issue_no )
    if not parsed :
        return None 
    year_s ,seq ,_ =parsed 
    return int (year_s )*1000 +seq 


def build_issue (year_s :str ,seq :int ,width :int )->str :
    return f"{year_s }/{str (seq ).zfill (width )}"


def next_issue (issue_no :str ,draw_date :Optional [str ]=None )->str :
    parsed =parse_issue (issue_no )
    if not parsed :
        return issue_no 
    year ,seq ,width =parsed 
    normalized_date =_parse_date (draw_date or "")
    if normalized_date :
        date_value =datetime .strptime (normalized_date ,"%Y-%m-%d")
        if date_value .month ==12 and date_value .day >=_m_constants.YEAR_END_ROLLOVER_DAY :
            next_year =str (int (year )+1 ).zfill (len (year ))
            return build_issue (next_year ,1 ,width )
    return build_issue (year ,seq +1 ,width )


def missing_issues_between (previous_issue :str ,current_issue :str )->List [str ]:
    previous =parse_issue (previous_issue )
    current =parse_issue (current_issue )
    if not previous or not current :
        return []
    previous_year ,previous_seq ,_ =previous 
    current_year ,current_seq ,current_width =current 
    if (int (current_year ),current_seq )<=(int (previous_year ),previous_seq ):
        return []

    if int (current_year )==int (previous_year ):
        return [
        build_issue (current_year ,seq ,current_width )
        for seq in range (previous_seq +1 ,current_seq )
        ]
    if int (current_year )==int (previous_year )+1 :
        return [build_issue (current_year ,seq ,current_width )for seq in range (1 ,current_seq )]

    missing =[
    build_issue (str (year ).zfill (len (previous_year )),1 ,3 )
    for year in range (int (previous_year )+1 ,int (current_year ))
    ]
    missing .extend (
    build_issue (current_year ,seq ,current_width )
    for seq in range (1 ,current_seq )
    )
    return missing 


def missing_issues_since_latest (conn :DatabaseConnection ,incoming :List [DrawRecord ])->List [str ]:
    latest_row =conn .execute ("SELECT issue_no FROM draws ORDER BY draw_date DESC, issue_no DESC LIMIT 1").fetchone ()
    if not latest_row :
        return []

    latest_issue =str (latest_row ["issue_no"])
    latest_key =issue_sort_key (latest_issue )
    if latest_key is None :
        return []

    future_records =[
    record 
    for record in incoming 
    if (issue_sort_key (record .issue_no )or -1 )>latest_key 
    ]
    future_records .sort (key =lambda record :issue_sort_key (record .issue_no )or -1 )
    missing :List [str ]=[]
    previous_issue =latest_issue 
    for record in future_records :
        missing .extend (missing_issues_between (previous_issue ,record .issue_no ))
        previous_issue =record .issue_no 
    return missing 


def _fmt_num (n :int )->str :
    return str (n ).zfill (2 )


def display_issue (issue_no :object )->str :
    """Return an issue number with a four-digit year for user-facing output."""
    if not issue_no :
        return ""
    value =str (issue_no )
    head ,sep ,tail =value .partition ("/")
    if sep and head .isdigit ()and len (head )<=2 :
        year =int (head )
        return f"{2000 +year if year <100 else year :04d}{sep }{tail }"
    return value 
