#!/usr/bin/env python3
"""Render the live web_app HTML into a static GitHub Pages bundle.

Presentation-only artifact: reads the Parquet directory through ``marksix_db``
(DuckDB ``read_parquet``) and rewrites same-origin links to local filenames.
No CSV fallbacks or static-mode branches are added to the application itself.
"""

from __future__ import annotations

import argparse
import re
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import web_app as w  # noqa: E402

HISTORY_SORTS = ("rate", "number")
_NAV_REPLACEMENTS = (
    ('href="/"', 'href="index.html"'),
    ('href="/review"', 'href="review.html"'),
    ('href="/history"', 'href="history.html"'),
    ('href="/assessment"', 'href="assessment.html"'),
)
_HISTORY_LINK = re.compile(r"href='/history\?page=(\d+)&sort=(rate|number)'")
_ISSUE_FORM = re.compile(r"<form method='get' action='(/issue|/review)' class='picker'>")


def _slug(issue_no: str) -> str:
    return "".join(ch if ch.isalnum() else "-" for ch in issue_no)


def _rewrite(page: str) -> str:
    for old, new in _NAV_REPLACEMENTS:
        page = page.replace(old, new)
    page = _HISTORY_LINK.sub(
        lambda m: f"href='history-{m.group(2)}-{m.group(1)}.html'", page
    )

    def _form_sub(m: re.Match[str]) -> str:
        prefix = "issue" if m.group(1) == "/issue" else "review"
        js = (
            "event.preventDefault();"
            "const v=this.querySelector('select').value;"
            f"location.href='{prefix}-'+v.replace(/[^0-9A-Za-z]/g,'-')+'.html';"
        )
        return f"<form method='get' action='' class='picker' onsubmit=\"{js}\">"

    return _ISSUE_FORM.sub(_form_sub, page)


def export_pages(db_path: str, out_dir: Path, *, issue_limit: int = w.ISSUE_PICKER_LIMIT) -> int:
    """Write a self-contained static bundle and return the HTML file count."""
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    count = 0

    def write(name: str, content: str) -> None:
        nonlocal count
        (out_dir / name).write_text(_rewrite(content), encoding="utf-8")
        count += 1

    with closing(w.connect_db(db_path)) as conn:
        issues = w.get_draw_issues_desc(conn, limit=issue_limit)
        total = int(conn.execute("SELECT COUNT(*) FROM draws").fetchone()[0])
        write("index.html", w.render_home(db_path, _conn=conn))
        write("review.html", w.render_review(db_path, _conn=conn))
        write("assessment.html", w.render_assessment())
        total_pages = max(1, (total + 49) // 50)
        for sort in HISTORY_SORTS:
            for page in range(1, total_pages + 1):
                name = (
                    "history.html"
                    if page == 1 and sort == "rate"
                    else f"history-{sort}-{page}.html"
                )
                write(
                    name,
                    w.render_history(db_path, page=page, sort_mode=sort, _conn=conn),
                )

        for issue in issues:
            slug = _slug(issue)
            write(f"issue-{slug}.html", w.render_home(db_path, issue_no=issue, _conn=conn))
            write(f"review-{slug}.html", w.render_issue_review(db_path, issue, _conn=conn))
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description="Export static Pages bundle from Parquet")
    parser.add_argument("--db", default=w.DB_PATH_DEFAULT, help="Parquet data directory")
    parser.add_argument("--out", required=True, help="Output directory")
    parser.add_argument("--issue-limit", type=int, default=w.ISSUE_PICKER_LIMIT)
    args = parser.parse_args()
    if not w.database_exists(args.db):
        raise SystemExit(f"Parquet data directory not found: {args.db}")
    count = export_pages(args.db, Path(args.out), issue_limit=args.issue_limit)
    print(f"Static Pages exported: {count} HTML files -> {args.out}")


if __name__ == "__main__":
    main()
