"""marksix.sources — generated from the former marksix_local.py monolith."""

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

from marksix import domain as _m_domain


def _pick (row :Dict [str ,str ],keys :Sequence [str ])->str :
    for k in keys :
        if k in row and str (row [k ]).strip ():
            return str (row [k ]).strip ()
    return ""


def _parse_numbers (value :str )->List [int ]:
    out :List [int ]=[]
    for token in value .replace ("，",",").split (","):
        token =token .strip ()
        if not token :
            continue 
        try :
            n =int (token )
        except ValueError :
            continue 
        if 1 <=n <=49 :
            out .append (n )
    return out 


def parse_draw_csv_text (csv_text :str )->List [_m_domain.DrawRecord ]:
    records :List [_m_domain.DrawRecord ]=[]
    reader =csv .DictReader (io .StringIO (csv_text ))
    for raw in reader :
        row ={k .strip ():(v or "").strip ()for k ,v in raw .items ()if k }
        issue_no =_pick (row ,["期号","期數","issueNo","issue_no"])
        draw_date =_m_domain._parse_date (_pick (row ,["日期","date","drawDate","draw_date"]))
        special =_pick (row ,["特别号码","特別號碼","special","specialNumber","no7","n7"])

        numbers =_parse_numbers (_pick (row ,["中奖号码","中獎號碼","numbers","result"]))
        if len (numbers )!=6 :
            split_keys =[
            ["中奖号码 1","中獎號碼 1","1"],
            ["中奖号码 2","中獎號碼 2","2"],
            ["中奖号码 3","中獎號碼 3","3"],
            ["中奖号码 4","中獎號碼 4","4"],
            ["中奖号码 5","中獎號碼 5","5"],
            ["中奖号码 6","中獎號碼 6","6"],
            ]
            split_nums :List [int ]=[]
            ok =True 
            for key_group in split_keys :
                value =_pick (row ,list (key_group ))
                if not value :
                    ok =False 
                    break 
                try :
                    n =int (value )
                except ValueError :
                    ok =False 
                    break 
                if not (1 <=n <=49 ):
                    ok =False 
                    break 
                split_nums .append (n )
            if ok :
                numbers =split_nums 

        try :
            special_n =int (special )
        except ValueError :
            continue 

        if not issue_no or not draw_date :
            continue 
        if (
        len (numbers )!=6 
        or len (set (numbers ))!=6 
        or not (1 <=special_n <=49 )
        or special_n in numbers 
        or _m_domain.parse_issue (issue_no )is None 
        ):
            continue 

        records .append (
        _m_domain.DrawRecord (
        issue_no =issue_no ,
        draw_date =draw_date ,
        numbers =numbers ,
        special_number =special_n ,
        )
        )

    records .sort (key =lambda r :(r .draw_date ,r .issue_no ))
    dedup :Dict [str ,_m_domain.DrawRecord ]={}
    for r in records :
        dedup [r .issue_no ]=r 
    return sorted (dedup .values (),key =lambda r :(r .draw_date ,r .issue_no ))


def _to_int (value :object )->Optional [int ]:
    try :
        n =int (str (value ).strip ())
    except (ValueError ,TypeError ):
        return None 
    return n if 1 <=n <=49 else None 


def _extract_issue_no (row :Dict [str ,object ])->str :
    for key in ("issueNo","drawNo","draw","issue","period","id"):
        text =str (row .get (key ,"")).strip ()
        if text and "/"in text :
            return text 
    return ""


def _extract_draw_date (row :Dict [str ,object ])->Optional [str ]:
    for key in ("date","drawDate","draw_date","drawdate","dt"):
        value =row .get (key )
        if value is None :
            continue 
        d =_m_domain._parse_date (str (value ))
        if d :
            return d 
    return None 


def _extract_main_numbers (row :Dict [str ,object ])->List [int ]:
    split =[]
    for key in ("n1","n2","n3","n4","n5","n6","no1","no2","no3","no4","no5","no6"):
        if key in row :
            n =_to_int (row .get (key ))
            if n is not None :
                split .append (n )
    if len (split )>=6 :
        return split [:6 ]

    for key in ("numbers","nos","no","result","main"):
        nums =_parse_numbers (str (row .get (key ,"")))
        if len (nums )>=6 :
            return nums [:6 ]
    return []


def _extract_special_number (row :Dict [str ,object ])->Optional [int ]:
    for key in ("specialNumber","special","sno","sn","bonus","extra","n7","no7"):
        n =_to_int (row .get (key ))
        if n is not None :
            return n 
    for key in ("result","no","numbers"):
        nums =_parse_numbers (str (row .get (key ,"")))
        if len (nums )>=7 :
            n =nums [6 ]
            return n if 1 <=n <=49 else None 
    return None 


def parse_official_json (payload :object )->List [_m_domain.DrawRecord ]:
    rows :List [Dict [str ,object ]]=[]
    if isinstance (payload ,list ):
        rows =[r for r in payload if isinstance (r ,dict )]
    elif isinstance (payload ,dict ):
        for key in ("data","results","rows","items","draws","list"):
            item =payload .get (key )
            if isinstance (item ,list ):
                rows =[r for r in item if isinstance (r ,dict )]
                break 

    out :List [_m_domain.DrawRecord ]=[]
    for row in rows :
        issue_no =_extract_issue_no (row )
        draw_date =_extract_draw_date (row )
        numbers =_extract_main_numbers (row )
        special =_extract_special_number (row )
        if not issue_no or not draw_date or len (numbers )!=6 or special is None :
            continue 
        record =_m_domain.DrawRecord (issue_no =issue_no ,draw_date =draw_date ,numbers =numbers ,special_number =special )
        try :
            _m_domain.validate_draw_record (record )
        except ValueError :
            continue 
        out .append (record )

    dedup :Dict [str ,_m_domain.DrawRecord ]={}
    for r in out :
        dedup [r .issue_no ]=r 
    return sorted (dedup .values (),key =lambda r :(r .draw_date ,r .issue_no ))


def fetch_official_records (official_url :str )->List [_m_domain.DrawRecord ]:
    req =Request (
    official_url ,
    headers ={
    "User-Agent":"Mozilla/5.0 (compatible; marksix-local/1.0)",
    "Accept":"application/json,text/plain,*/*",
    },
    )
    with urlopen (req ,timeout =15 )as resp :
        raw =resp .read ().decode ("utf-8-sig")
    payload =json .loads (raw )
    records =parse_official_json (payload )
    if not records :
        raise RuntimeError ("Official source parsed 0 records. Please check official URL format.")
    return records 


def parse_marksix6_json (payload :object )->List [_m_domain.DrawRecord ]:
    if not isinstance (payload ,dict ):
        raise RuntimeError ("Marksix6 source must return a JSON object.")
    raw_issue =payload .get ("expect")or payload .get ("issueNo")or payload .get ("issue")or payload .get ("drawNo")
    issue_no =str (raw_issue or "").strip ()
    if re .fullmatch (r"\d{7}",issue_no ):
        issue_no =f"{issue_no [2 :4 ]}/{issue_no [4 :]}"
    draw_date =_m_domain._parse_date (
    str (payload .get ("openTime")or payload .get ("drawDate")or payload .get ("date")or "")
    )

    raw_numbers =payload .get ("numbers")
    if isinstance (raw_numbers ,list ):
        values =[n for n in (_to_int (value )for value in raw_numbers )if n is not None ]
    else :
        values =_parse_numbers (str (payload .get ("openCode")or ""))
    if not issue_no or not draw_date or len (values )<7 :
        raise RuntimeError ("Marksix6 source parsed incomplete record.")

    record =_m_domain.DrawRecord (
    issue_no =issue_no ,
    draw_date =draw_date ,
    numbers =values [:6 ],
    special_number =values [6 ],
    )
    _m_domain.validate_draw_record (record )
    return [record ]


def fetch_marksix6_records (marksix6_url :str )->List [_m_domain.DrawRecord ]:
    req =Request (
    marksix6_url ,
    headers ={
    "User-Agent":"Mozilla/5.0 (compatible; marksix-local/1.0)",
    "Accept":"application/json,text/plain,*/*",
    },
    )
    with urlopen (req ,timeout =15 )as resp :
        raw =resp .read ().decode ("utf-8-sig")
    records =parse_marksix6_json (json .loads (raw ))
    if not records :
        raise RuntimeError ("Marksix6 source parsed 0 records.")
    return records 


def parse_github_dataset_csv (csv_text :str )->List [_m_domain.DrawRecord ]:
    """Parse the marksixdata hkjc.csv dataset (issue,date,n1..n6,special,...).

    The dataset uses a 7-digit issue number (e.g. 2026133). Convert it to the
    project's ``YY/NNN`` form so it shares parse_issue/issue_sort_key semantics.
    """
    records :List [_m_domain.DrawRecord ]=[]
    reader =csv .DictReader (io .StringIO (csv_text ))
    for raw in reader :
        row ={k .strip ():(v or "").strip ()for k ,v in raw .items ()if k }
        raw_issue =_pick (row ,["issue","issue_no","issueNo","期号","期數"])
        draw_date =_m_domain._parse_date (_pick (row ,["date","draw_date","drawDate","日期"]))

        nums :List [int ]=[]
        for key in ("n1","n2","n3","n4","n5","n6"):
            n =_to_int (row .get (key ))
            if n is None :
                nums =[]
                break 
            nums .append (n )
        special_n =_to_int (_pick (row ,["special","special_number","特别号码","特別號碼"]))

        issue_no =raw_issue 
        if re .fullmatch (r"\d{7}",issue_no ):
            issue_no =f"{issue_no [2 :4 ]}/{issue_no [4 :]}"

        if not issue_no or not draw_date or special_n is None :
            continue 
        if len (nums )!=6 or len (set (nums ))!=6 or special_n in nums :
            continue 
        record =_m_domain.DrawRecord (
        issue_no =issue_no ,
        draw_date =draw_date ,
        numbers =nums ,
        special_number =special_n ,
        )
        try :
            _m_domain.validate_draw_record (record )
        except ValueError :
            continue 
        records .append (record )

    dedup :Dict [str ,_m_domain.DrawRecord ]={}
    for record in records :
        dedup [record .issue_no ]=record 
    return sorted (dedup .values (),key =lambda r :(r .draw_date ,r .issue_no ))


def fetch_github_dataset_records (api_url :str )->List [_m_domain.DrawRecord ]:
    """Fetch a public draw dataset through the GitHub Contents API.

    ``api.github.com`` stays reachable from mainland China when the live result
    sites are TLS-blocked. The API returns file content as base64.
    """
    headers ={
    "User-Agent":"Mozilla/5.0 (compatible; marksix-local/1.0)",
    "Accept":"application/vnd.github+json,application/json",
    }
    # Anonymous api.github.com requests are limited to 60/hour per IP, and CI
    # runners share addresses, so the fallback used to fail with HTTP 403.
    # GITHUB_TOKEN (provided by Actions) raises that ceiling to 5000/hour.
    token =os .environ .get ("GITHUB_TOKEN")or os .environ .get ("GH_TOKEN")or ""
    if token :
        headers ["Authorization"]="Bearer "+token 
    req =Request (api_url ,headers =headers )
    with urlopen (req ,timeout =25 )as resp :
        payload =json .loads (resp .read ().decode ("utf-8-sig"))
    if not isinstance (payload ,dict )or "content"not in payload :
        raise RuntimeError ("GitHub dataset response has no content field.")
    encoding =str (payload .get ("encoding")or "base64").lower ()
    if encoding !="base64":
        raise RuntimeError (f"Unsupported GitHub dataset encoding: {encoding }")
    content ="".join (str (payload ["content"]).split ())
    try :
        csv_text =base64 .b64decode (content ).decode ("utf-8-sig")
    except Exception as exc :
        raise RuntimeError (f"Failed to decode GitHub dataset content: {exc }")from exc 
    records =parse_github_dataset_csv (csv_text )
    if not records :
        raise RuntimeError ("GitHub dataset parsed 0 records.")
    return records 


def fetch_records_from_url (url :str ,source_label :str ,third_party_max_pages :int =_m_constants.THIRD_PARTY_MAX_PAGES_DEFAULT )->List [_m_domain.DrawRecord ]:
    if "lottolyzer.com/history/hong-kong/mark-six"in url :
        records =fetch_lottolyzer_records (url ,max_pages =third_party_max_pages )
        if records :
            return records 

    req =Request (
    url ,
    headers ={
    "User-Agent":"Mozilla/5.0 (compatible; marksix-local/1.0)",
    "Accept":"application/json,text/plain,text/csv,*/*",
    },
    )
    with urlopen (req ,timeout =20 )as resp :
        raw =resp .read ().decode ("utf-8-sig")

    stripped =raw .lstrip ()
    if stripped .startswith ("{")or stripped .startswith ("["):
        payload =json .loads (raw )
        records =parse_official_json (payload )
        if records :
            return records 

    records =parse_draw_csv_text (raw )
    if records :
        return records 

    raise RuntimeError (f"{source_label } parsed 0 records.")


def parse_lottolyzer_html (raw_html :str )->List [_m_domain.DrawRecord ]:
    text =re .sub (r"<[^>]+>"," ",raw_html )
    text =text .replace ("&nbsp;"," ")
    text =re .sub (r"\s+"," ",text )

    pattern =re .compile (
    r"(?P<issue>\d{2}/\d{3})\s+"
    r"(?P<date>\d{4}-\d{2}-\d{2})\s+"
    r"(?P<numbers>\d{1,2}(?:,\d{1,2}){5})\s+"
    r"(?P<extra>\d{1,2})\b"
    )

    out :List [_m_domain.DrawRecord ]=[]
    for m in pattern .finditer (text ):
        issue_no =m .group ("issue").strip ()
        draw_date =_m_domain._parse_date (m .group ("date").strip ())
        numbers =_parse_numbers (m .group ("numbers").strip ())
        extra =_to_int (m .group ("extra").strip ())
        if not draw_date or len (numbers )!=6 or extra is None :
            continue 
        record =_m_domain.DrawRecord (issue_no =issue_no ,draw_date =draw_date ,numbers =numbers ,special_number =extra )
        try :
            _m_domain.validate_draw_record (record )
        except ValueError :
            continue 
        out .append (record )

    dedup :Dict [str ,_m_domain.DrawRecord ]={}
    for r in out :
        dedup [r .issue_no ]=r 
    return sorted (dedup .values (),key =lambda r :(r .draw_date ,r .issue_no ))


def parse_lottery_hk_html (raw_html :str )->List [_m_domain.DrawRecord ]:
    pattern =re .compile (
    r"<td>\s*(?P<issue>\d{2}/\d{3})\s*</td>\s*"
    r"<td>\s*<span class=[\"']date[\"']>(?P<date>\d{2}/\d{2}/\d{4})</span>\s*</td>\s*"
    r"<td>\s*<ul class=[\"']balls[\"']>(?P<balls>.*?)</ul>\s*</td>",
    re .IGNORECASE |re .DOTALL ,
    )
    records :List [_m_domain.DrawRecord ]=[]
    for match in pattern .finditer (raw_html ):
        values =[int (value )for value in re .findall (r"<li[^>]*>\s*(\d{1,2})\s*</li>",match .group ("balls"))]
        if len (values )!=7 :
            continue 
        record =_m_domain.DrawRecord (
        issue_no =match .group ("issue"),
        draw_date =_m_domain._parse_date (match .group ("date"))or "",
        numbers =values [:6 ],
        special_number =values [6 ],
        )
        try :
            _m_domain.validate_draw_record (record )
        except ValueError :
            continue 
        records .append (record )

    dedup :Dict [str ,_m_domain.DrawRecord ]={}
    for record in records :
        dedup [record .issue_no ]=record 
    return sorted (dedup .values (),key =lambda record :(record .draw_date ,record .issue_no ))


def fetch_lottery_hk_records (lottery_hk_url :str )->List [_m_domain.DrawRecord ]:
    req =Request (
    lottery_hk_url ,
    headers ={
    "User-Agent":"Mozilla/5.0 (compatible; marksix-local/1.0)",
    "Accept":"text/html,*/*",
    },
    )
    with urlopen (req ,timeout =20 )as resp :
        raw_html =resp .read ().decode ("utf-8-sig")
    records =parse_lottery_hk_html (raw_html )
    if not records :
        raise RuntimeError ("Lottery.hk source parsed 0 records.")
    return records 


def _lottolyzer_total_pages (raw_html :str )->int :
    text =re .sub (r"<[^>]+>"," ",raw_html )
    text =re .sub (r"\s+"," ",text )
    candidates =re .findall (r"\b\d+\s*/\s*(\d+)\b",text )
    if not candidates :
        return 1 
    nums =[int (x )for x in candidates if x .isdigit ()]
    nums =[n for n in nums if 1 <=n <=300 ]
    return max (nums )if nums else 1 


def _lottolyzer_page_url (base_url :str ,page_no :int )->str :
    if re .search (r"/page/\d+/",base_url ):
        return re .sub (r"/page/\d+/",f"/page/{page_no }/",base_url )
    if base_url .endswith ("/"):
        return f"{base_url }page/{page_no }/"
    return f"{base_url }/page/{page_no }/"


def fetch_lottolyzer_records (base_url :str ,max_pages :int =20 )->List [_m_domain.DrawRecord ]:
    req =Request (
    base_url ,
    headers ={
    "User-Agent":"Mozilla/5.0 (compatible; marksix-local/1.0)",
    "Accept":"text/html,*/*",
    },
    )
    with urlopen (req ,timeout =20 )as resp :
        first_html =resp .read ().decode ("utf-8-sig")

    total_pages =_lottolyzer_total_pages (first_html )
    pages_to_fetch =max (1 ,min (total_pages ,max_pages ))
    all_records =parse_lottolyzer_html (first_html )

    for page_no in range (2 ,pages_to_fetch +1 ):
        page_url =_lottolyzer_page_url (base_url ,page_no )
        try :
            req2 =Request (
            page_url ,
            headers ={
            "User-Agent":"Mozilla/5.0 (compatible; marksix-local/1.0)",
            "Accept":"text/html,*/*",
            },
            )
            with urlopen (req2 ,timeout =20 )as resp2 :
                html =resp2 .read ().decode ("utf-8-sig")
            all_records .extend (parse_lottolyzer_html (html ))
        except Exception :
            break 

    dedup :Dict [str ,_m_domain.DrawRecord ]={}
    for r in all_records :
        dedup [r .issue_no ]=r 
    return sorted (dedup .values (),key =lambda r :(r .draw_date ,r .issue_no ))


def fetch_online_records_with_fallback (official_url :str ,third_party_url :str )->Tuple [List [_m_domain.DrawRecord ],str ]:
    errors :List [str ]=[]
    if official_url .strip ():
        try :
            return fetch_records_from_url (official_url ,"official source"),"official_api"
        except Exception as exc :
            errors .append (f"official failed: {exc }")

    if third_party_url .strip ():
        try :
            return fetch_records_from_url (third_party_url ,"third-party source"),"third_party_api"
        except Exception as exc :
            errors .append (f"third-party failed: {exc }")

    raise RuntimeError (" | ".join (errors )if errors else "No online source configured.")


def parse_url_list (values :Sequence [str ])->List [str ]:
    out :List [str ]=[]
    for value in values :
        for part in value .split (","):
            url =part .strip ()
            if url :
                out .append (url )
    dedup :List [str ]=[]
    seen =set ()
    for u in out :
        if u not in seen :
            dedup .append (u )
            seen .add (u )
    return dedup 


def fetch_online_records_with_multi_fallback (
official_url :str ,
third_party_urls :Sequence [str ],
third_party_max_pages :int =_m_constants.THIRD_PARTY_MAX_PAGES_DEFAULT ,
marksix6_url :str =_m_constants.MARKSIX6_URL_DEFAULT ,
lottery_hk_url :str =_m_constants.LOTTERY_HK_URL_DEFAULT ,
github_dataset_url :str =_m_constants.GITHUB_DATASET_API_DEFAULT ,
prefer_full_history :bool =False ,
)->Tuple [List [_m_domain.DrawRecord ],str ,str ]:
    errors :List [str ]=[]

    def github_fallback ()->Tuple [List [_m_domain.DrawRecord ],str ,str ]:
        if not github_dataset_url .strip ():
            raise RuntimeError ("github dataset disabled")
        records =fetch_github_dataset_records (github_dataset_url )
        if not records :
            raise RuntimeError ("github dataset parsed 0 records")
        return records ,"github_dataset_api",github_dataset_url 

        # Empty-database bootstrap wants the widest history available. Current-year
        # sources (lottery.hk 137 rows) would silently cap history, so try the
        # public full-history dataset first unless the caller opts out.
    if prefer_full_history :
        try :
            return github_fallback ()
        except Exception as exc :
            errors .append (f"github dataset failed: {exc }")

    if official_url .strip ():
        try :
            records =fetch_records_from_url (official_url ,"official source",third_party_max_pages =third_party_max_pages )
            return records ,"official_api",official_url 
        except Exception as exc :
            errors .append (f"official failed: {exc }")

    if lottery_hk_url .strip ():
        try :
            return fetch_lottery_hk_records (lottery_hk_url ),"lottery_hk_api",lottery_hk_url 
        except Exception as exc :
            errors .append (f"lottery.hk failed: {exc }")

    for idx ,url in enumerate (third_party_urls ):
        try :
            records =fetch_records_from_url (
            url ,
            f"third-party source #{idx +1 }",
            third_party_max_pages =third_party_max_pages ,
            )
            return records ,f"third_party_api_{idx +1 }",url 
        except Exception as exc :
            errors .append (f"third_party[{idx +1 }] failed: {exc }")

    if marksix6_url .strip ():
        try :
            records =fetch_marksix6_records (marksix6_url )
            return records ,"marksix6_api",marksix6_url 
        except Exception as exc :
            errors .append (f"marksix6 failed: {exc }")

    if not prefer_full_history :
        try :
            return github_fallback ()
        except Exception as exc :
            errors .append (f"github dataset failed: {exc }")

    raise RuntimeError (" | ".join (errors )if errors else "No online source configured.")


def _max_issue_key (records :List [_m_domain.DrawRecord ])->int :
    return max ((_m_domain.issue_sort_key (record .issue_no )or -1 )for record in records )


def fetch_latest_records_with_fallback (
conn :DatabaseConnection ,
official_url :str ,
third_party_urls :Sequence [str ],
third_party_max_pages :int =_m_constants.THIRD_PARTY_MAX_PAGES_DEFAULT ,
marksix6_url :str =_m_constants.MARKSIX6_URL_DEFAULT ,
require_continuity :bool =True ,
lottery_hk_url :str =_m_constants.LOTTERY_HK_URL_DEFAULT ,
github_dataset_url :str =_m_constants.GITHUB_DATASET_API_DEFAULT ,
)->Tuple [List [_m_domain.DrawRecord ],str ,str ]:
    errors :List [str ]=[]
    recent_sources :List [Tuple [List [_m_domain.DrawRecord ],str ,str ]]=[]
    if marksix6_url .strip ():
        try :
            records =fetch_marksix6_records (marksix6_url )
            if records :
                recent_sources .append ((records ,"marksix6_api",marksix6_url ))
        except Exception as exc :
            errors .append (f"marksix6 failed: {exc }")
    if official_url .strip ():
        try :
            records =fetch_records_from_url (
            official_url ,
            "official source",
            third_party_max_pages =third_party_max_pages ,
            )
            if records :
                recent_sources .append ((records ,"official_api",official_url ))
        except Exception as exc :
            errors .append (f"official failed: {exc }")

    target_key =max ((_max_issue_key (records )for records ,_ ,_ in recent_sources ),default =None )

    def acceptable (records :List [_m_domain.DrawRecord ])->bool :
        if target_key is not None and _max_issue_key (records )<target_key :
            return False 
        return not require_continuity or not _m_domain.missing_issues_since_latest (conn ,records )

    for records ,source_label ,source_url in recent_sources :
        if acceptable (records ):
            return records ,source_label ,source_url 

    if not require_continuity and recent_sources :
        return max (recent_sources ,key =lambda item :_max_issue_key (item [0 ]))

    if lottery_hk_url .strip ():
        try :
            records =fetch_lottery_hk_records (lottery_hk_url )
            if acceptable (records ):
                return records ,"lottery_hk_api",lottery_hk_url 
            errors .append ("lottery.hk is older or has continuity gaps")
        except Exception as exc :
            errors .append (f"lottery.hk failed: {exc }")

    for idx ,url in enumerate (third_party_urls ):
        try :
            records =fetch_records_from_url (
            url ,
            f"third-party source #{idx +1 }",
            third_party_max_pages =third_party_max_pages ,
            )
            if acceptable (records ):
                return records ,f"third_party_api_{idx +1 }",url 
            errors .append (f"third_party[{idx +1 }] is older or has continuity gaps")
        except Exception as exc :
            errors .append (f"third_party[{idx +1 }] failed: {exc }")

    if github_dataset_url .strip ():
        try :
            records =fetch_github_dataset_records (github_dataset_url )
            if acceptable (records ):
                return records ,"github_dataset_api",github_dataset_url 
            errors .append ("github dataset is older or has continuity gaps")
        except Exception as exc :
            errors .append (f"github dataset failed: {exc }")

    for records ,source_label ,_ in recent_sources :
        missing =_m_domain.missing_issues_since_latest (conn ,records )
        if missing :
            errors .append (f"{source_label } missing sample={','.join (missing [:10 ])}")
    raise RuntimeError (" | ".join (errors )if errors else "No online source configured.")


def probe_data_sources (
*,
official_url :str =_m_constants.OFFICIAL_URL_DEFAULT ,
third_party_urls :Sequence [str ]=_m_constants.THIRD_PARTY_URLS_DEFAULT ,
third_party_max_pages :int =_m_constants.THIRD_PARTY_MAX_PAGES_DEFAULT ,
marksix6_url :str =_m_constants.MARKSIX6_URL_DEFAULT ,
lottery_hk_url :str =_m_constants.LOTTERY_HK_URL_DEFAULT ,
github_dataset_url :str =_m_constants.GITHUB_DATASET_API_DEFAULT ,
)->List [Dict [str ,object ]]:
    """Health-check every configured remote source (availability + coverage).

    Network-facing helper for ``audit-issues --probe-sources`` and external
    monitoring; never raises, failed sources are reported with their error.
    """
    probes :List [Dict [str ,object ]]=[]

    def probe (name :str ,url :str ,fetch )->None :
        entry :Dict [str ,object ]={"source":name ,"url":url }
        try :
            records =fetch ()
            entry .update (
            {
            "status":"ok",
            "count":len (records ),
            "first":records [0 ].issue_no if records else "",
            "first_draw_date":records [0 ].draw_date if records else "",
            "last":records [-1 ].issue_no if records else "",
            "last_draw_date":records [-1 ].draw_date if records else "",
            }
            )
        except Exception as exc :# noqa: BLE001 - probing must not raise
            entry .update ({"status":"error","error":f"{type (exc ).__name__ }: {exc }"})
        probes .append (entry )

    if github_dataset_url .strip ():
        probe (
        "github_dataset_api",
        github_dataset_url ,
        lambda :fetch_github_dataset_records (github_dataset_url ),
        )
    if lottery_hk_url .strip ():
        probe ("lottery_hk_api",lottery_hk_url ,lambda :fetch_lottery_hk_records (lottery_hk_url ))
    if marksix6_url .strip ():
        probe ("marksix6_api",marksix6_url ,lambda :fetch_marksix6_records (marksix6_url ))
    if official_url .strip ():
        probe (
        "official_api",
        official_url ,
        lambda :fetch_records_from_url (
        official_url ,"official source",third_party_max_pages =third_party_max_pages 
        ),
        )
    for idx ,url in enumerate (third_party_urls ):
        if url .strip ():
            probe (
            f"third_party_api_{idx +1 }",
            url ,
            lambda url =url ,idx =idx :fetch_records_from_url (
            url ,f"third-party source #{idx +1 }",third_party_max_pages =third_party_max_pages 
            ),
            )
    return probes 
