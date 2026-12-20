from __future__ import annotations

import base64
import io
import json
import math
import sqlite3
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

import marksix_local as marksix
import web_app


class MarkSixLocalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "test.db")
        self.conn = marksix.connect_db(self.db_path)
        marksix.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.temp_dir.cleanup()

    def add_draws(self, start: int, count: int, high_numbers: bool = False) -> None:
        records = []
        for seq in range(start, start + count):
            if high_numbers:
                numbers = [40, 41, 42, 43, 44, 45]
                special = 46
            else:
                numbers = [((seq * 3 + index * 7) % 49) + 1 for index in range(6)]
                special = (numbers[0] % 49) + 1
                while special in numbers:
                    special = special % 49 + 1
            records.append(
                marksix.DrawRecord(
                    issue_no=f"26/{seq:03d}",
                    draw_date=(date(2026, 1, 1) + timedelta(days=seq - 1)).isoformat(),
                    numbers=numbers,
                    special_number=special,
                )
            )
        marksix.sync_from_records(self.conn, records, source="test")

    def make_draw(self, issue_no: str, draw_date: str, seed: int = 1) -> marksix.DrawRecord:
        numbers = [((seed * 3 + index * 7) % 49) + 1 for index in range(6)]
        special = (numbers[0] % 49) + 1
        while special in numbers:
            special = special % 49 + 1
        return marksix.DrawRecord(
            issue_no=issue_no,
            draw_date=draw_date,
            numbers=numbers,
            special_number=special,
        )

    def prediction_snapshot(self, issue_no: str) -> dict[str, tuple[str, tuple[int, ...]]]:
        rows = self.conn.execute(
            "SELECT id, strategy, status FROM prediction_runs WHERE issue_no = ? ORDER BY strategy",
            (issue_no,),
        ).fetchall()
        snapshot = {}
        for row in rows:
            picks = self.conn.execute(
                "SELECT number FROM prediction_picks WHERE run_id = ? ORDER BY number",
                (row["id"],),
            ).fetchall()
            snapshot[row["strategy"]] = (row["status"], tuple(pick["number"] for pick in picks))
        return snapshot

    def create_legacy_database(
        self, filename: str = "legacy.db", with_incomplete_run: bool = False
    ) -> str:
        path = str(Path(self.temp_dir.name) / filename)
        legacy = sqlite3.connect(path)
        legacy.executescript(
            """
            CREATE TABLE draws (
                issue_no TEXT PRIMARY KEY,
                draw_date TEXT NOT NULL,
                numbers_json TEXT NOT NULL,
                special_number INTEGER NOT NULL,
                source TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE prediction_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                issue_no TEXT NOT NULL,
                strategy TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                hit_count INTEGER,
                hit_rate REAL,
                created_at TEXT NOT NULL,
                reviewed_at TEXT,
                UNIQUE(issue_no, strategy)
            );
            CREATE TABLE prediction_picks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                number INTEGER NOT NULL,
                rank INTEGER NOT NULL,
                score REAL NOT NULL,
                reason TEXT NOT NULL,
                UNIQUE(run_id, number),
                FOREIGN KEY(run_id) REFERENCES prediction_runs(id) ON DELETE CASCADE
            );
            CREATE TABLE prediction_pools (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                pool_size INTEGER NOT NULL,
                numbers_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(run_id, pool_size),
                FOREIGN KEY(run_id) REFERENCES prediction_runs(id) ON DELETE CASCADE
            );
            CREATE TABLE model_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        now = marksix.utc_now()
        legacy.execute(
            """
            INSERT INTO draws(issue_no, draw_date, numbers_json, special_number, created_at, updated_at)
            VALUES ('26/001', '2026-01-01', '[1,2,3,4,5,6]', 7, ?, ?)
            """,
            (now, now),
        )
        if with_incomplete_run:
            cursor = legacy.execute(
                """
                INSERT INTO prediction_runs(
                    issue_no, strategy, status, hit_count, hit_rate, created_at, reviewed_at
                ) VALUES ('26/002', 'legacy', 'REVIEWED', 2, ?, ?, ?)
                """,
                (2 / 6, now, now),
            )
            legacy.executemany(
                """
                INSERT INTO prediction_picks(run_id, number, rank, score, reason)
                VALUES (?, ?, ?, 0.0, 'legacy')
                """,
                [(cursor.lastrowid, number, rank) for rank, number in enumerate(range(1, 7), 1)],
            )
        legacy.commit()
        legacy.close()
        return path

    def test_next_issue_uses_draw_date_for_year_rollover(self) -> None:
        self.assertEqual(marksix.next_issue("26/022", "2026-03-01"), "26/023")
        self.assertEqual(marksix.next_issue("26/149", "2026-12-27"), "26/150")
        self.assertEqual(marksix.next_issue("26/149", "2026-12-28"), "27/001")
        self.assertEqual(marksix.next_issue("26/149", "2026-12-31"), "27/001")
        self.assertEqual(marksix.next_issue("26/149"), "26/150")

    def test_missing_issues_between_handles_year_boundaries(self) -> None:
        cases = [
            ("26/024", "26/026", ["26/025"]),
            ("25/149", "26/001", []),
            ("25/149", "26/002", ["26/001"]),
            ("24/149", "26/002", ["25/001", "26/001"]),
            ("26/002", "26/001", []),
        ]
        for previous, current, expected in cases:
            with self.subTest(previous=previous, current=current):
                self.assertEqual(marksix.missing_issues_between(previous, current), expected)

    def test_missing_issues_since_latest_accepts_year_rollover(self) -> None:
        previous = marksix.DrawRecord(
            issue_no="25/149",
            draw_date="2025-12-28",
            numbers=[1, 2, 3, 4, 5, 6],
            special_number=7,
        )
        marksix.sync_from_records(self.conn, [previous], source="test")
        incoming = [
            marksix.DrawRecord(
                issue_no="26/001",
                draw_date="2026-01-01",
                numbers=[8, 9, 10, 11, 12, 13],
                special_number=14,
            )
        ]
        self.assertEqual(marksix.missing_issues_since_latest(self.conn, incoming), [])

    def test_missing_issues_since_latest_detects_new_year_gap(self) -> None:
        previous = marksix.DrawRecord(
            issue_no="25/149",
            draw_date="2025-12-28",
            numbers=[1, 2, 3, 4, 5, 6],
            special_number=7,
        )
        marksix.sync_from_records(self.conn, [previous], source="test")
        incoming = [
            marksix.DrawRecord(
                issue_no="26/002",
                draw_date="2026-01-03",
                numbers=[8, 9, 10, 11, 12, 13],
                special_number=14,
            )
        ]
        self.assertEqual(marksix.missing_issues_since_latest(self.conn, incoming), ["26/001"])

    def test_generate_predictions_uses_date_aware_next_issue(self) -> None:
        self.add_draws(1, 25)
        self.conn.execute(
            "UPDATE draws SET draw_date = ? WHERE issue_no = ?",
            ("2026-12-28", "26/025"),
        )
        self.conn.commit()

        target_issue = marksix.generate_predictions(self.conn)

        self.assertEqual(target_issue, "27/001")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM prediction_runs WHERE issue_no = ?", (target_issue,)
            ).fetchone()[0],
            len(marksix.STRATEGY_IDS),
        )

    def test_parse_csv_rejects_invalid_rows(self) -> None:
        csv_text = """期數,日期,中獎號碼 1,中獎號碼 2,中獎號碼 3,中獎號碼 4,中獎號碼 5,中獎號碼 6,特別號碼
26/001,2026-01-01,1,2,3,4,5,6,7
26/002,2026-01-02,1,2,3,4,5,5,6
26/003,2026-01-03,1,2,3,4,5,6,6
"""
        records = marksix.parse_draw_csv_text(csv_text)
        self.assertEqual([record.issue_no for record in records], ["26/001"])

    def test_sync_rejects_invalid_record(self) -> None:
        invalid = marksix.DrawRecord(
            issue_no="26/001",
            draw_date="2026-01-01",
            numbers=[1, 2, 3, 4, 5, 5],
            special_number=6,
        )
        with self.assertRaises(ValueError):
            marksix.sync_from_records(self.conn, [invalid], source="test")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM draws").fetchone()[0], 0)

    def test_parse_marksix6_payload(self) -> None:
        payload = {
            "expect": "2026036",
            "openTime": "2026-04-04 20:30:00",
            "openCode": "20,28,32,35,40,45,43",
        }
        records = marksix.parse_marksix6_json(payload)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].issue_no, "26/036")
        self.assertEqual(records[0].numbers, [20, 28, 32, 35, 40, 45])
        self.assertEqual(records[0].special_number, 43)

    def test_parse_github_dataset_csv(self) -> None:
        csv_text = (
            "issue,date,n1,n2,n3,n4,n5,n6,special,z1,z2\n"
            "2026132,2026-12-12,46,45,12,26,5,23,13,鼠,牛\n"
            "2026133,2026-12-17,44,9,42,37,46,35,43,猪,狗\n"
            "2026133,2026-12-17,44,9,42,37,46,35,43,猪,狗\n"
        )
        records = marksix.parse_github_dataset_csv(csv_text)
        self.assertEqual(len(records), 2)
        self.assertEqual([r.issue_no for r in records], ["26/132", "26/133"])
        self.assertEqual(records[-1].draw_date, "2026-12-17")
        self.assertEqual(records[-1].numbers, [44, 9, 42, 37, 46, 35])
        self.assertEqual(records[-1].special_number, 43)

    def test_parse_github_dataset_csv_rejects_invalid_rows(self) -> None:
        csv_text = (
            "issue,date,n1,n2,n3,n4,n5,n6,special\n"
            "2026133,2026-12-17,44,9,42,37,46,35,9\n"
            "2026134,2026-12-19,1,2,3,4,5,6\n"
            "2026135,not-a-date,1,2,3,4,5,6,7\n"
        )
        records = marksix.parse_github_dataset_csv(csv_text)
        self.assertEqual(records, [])

    def test_fetch_github_dataset_records_decodes_base64(self) -> None:
        csv_text = "issue,date,n1,n2,n3,n4,n5,n6,special\n2026133,2026-12-17,44,9,42,37,46,35,43\n"
        payload = {
            "content": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
            "encoding": "base64",
        }
        with patch.object(marksix, "urlopen") as fake_urlopen:
            resp = fake_urlopen.return_value.__enter__.return_value
            resp.read.return_value = json.dumps(payload).encode("utf-8")
            records = marksix.fetch_github_dataset_records("https://api.github.test/dataset")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].issue_no, "26/133")
        self.assertEqual(records[0].special_number, 43)

    def test_latest_source_uses_github_dataset_when_others_fail(self) -> None:
        self.add_draws(1, 25)
        github_records = [
            self.make_draw("26/026", "2026-01-26", seed=26),
            self.make_draw("26/027", "2026-01-27", seed=27),
        ]
        with patch.object(marksix, "fetch_marksix6_records", side_effect=RuntimeError("blocked")):
            with patch.object(marksix, "fetch_records_from_url", side_effect=RuntimeError("blocked")):
                with patch.object(marksix, "fetch_lottery_hk_records", side_effect=RuntimeError("blocked")):
                    with patch.object(
                        marksix, "fetch_github_dataset_records", return_value=github_records
                    ) as github:
                        records, source, url = marksix.fetch_latest_records_with_fallback(
                            self.conn,
                            "official-url",
                            [],
                            marksix6_url="marksix6-url",
                            lottery_hk_url="lottery-hk-url",
                            github_dataset_url="github-url",
                        )
        github.assert_called_once_with("github-url")
        self.assertEqual(source, "github_dataset_api")
        self.assertEqual(url, "github-url")
        self.assertEqual([r.issue_no for r in records], ["26/026", "26/027"])

    def test_github_dataset_can_be_disabled(self) -> None:
        self.add_draws(1, 25)
        with patch.object(marksix, "fetch_marksix6_records", side_effect=RuntimeError("blocked")):
            with patch.object(marksix, "fetch_records_from_url", side_effect=RuntimeError("blocked")):
                with patch.object(marksix, "fetch_lottery_hk_records", side_effect=RuntimeError("blocked")):
                    with patch.object(marksix, "fetch_github_dataset_records") as github:
                        with self.assertRaises(RuntimeError):
                            marksix.fetch_latest_records_with_fallback(
                                self.conn,
                                "official-url",
                                [],
                                marksix6_url="marksix6-url",
                                lottery_hk_url="lottery-hk-url",
                                github_dataset_url="",
                            )
        github.assert_not_called()

    def test_parse_lottery_hk_html(self) -> None:
        html = """
        <table><tr>
          <td>26/125</td>
          <td><span class="date">28/11/2026</span></td>
          <td><ul class="balls">
            <li class="-green">17</li><li class="-red">18</li><li class="-red">22</li>
            <li class="-red">23</li><li class="-red">35</li><li class="-red">40</li>
            <li class="-red -plus">13</li>
          </ul></td>
        </tr></table>
        """
        records = marksix.parse_lottery_hk_html(html)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].issue_no, "26/125")
        self.assertEqual(records[0].draw_date, "2026-11-28")
        self.assertEqual(records[0].numbers, [17, 18, 22, 23, 35, 40])
        self.assertEqual(records[0].special_number, 13)

    def test_latest_source_uses_lottery_hk_for_continuity(self) -> None:
        self.add_draws(1, 25)
        gapped = self.make_draw("26/027", "2026-01-27", seed=27)
        history = [
            self.make_draw("26/026", "2026-01-26", seed=26),
            gapped,
        ]

        with patch.object(marksix, "fetch_marksix6_records", return_value=[gapped]):
            with patch.object(marksix, "fetch_records_from_url", return_value=[gapped]):
                with patch.object(marksix, "fetch_lottery_hk_records", return_value=history):
                    records, source, url = marksix.fetch_latest_records_with_fallback(
                        self.conn,
                        "official-url",
                        [],
                        marksix6_url="marksix6-url",
                        lottery_hk_url="lottery-hk-url",
                    )

        self.assertEqual(source, "lottery_hk_api")
        self.assertEqual(url, "lottery-hk-url")
        self.assertEqual([record.issue_no for record in records], ["26/026", "26/027"])

    def test_latest_source_uses_official_when_marksix6_has_gap(self) -> None:
        self.add_draws(1, 25)
        gapped = self.make_draw("26/027", "2026-01-27", seed=27)
        official = [
            self.make_draw("26/026", "2026-01-26", seed=26),
            gapped,
        ]

        with patch.object(marksix, "fetch_marksix6_records", return_value=[gapped]):
            with patch.object(marksix, "fetch_records_from_url", return_value=official):
                records, source, url = marksix.fetch_latest_records_with_fallback(
                    self.conn,
                    "official-url",
                    [],
                    marksix6_url="marksix6-url",
                )

        self.assertEqual(source, "official_api")
        self.assertEqual(url, "official-url")
        self.assertEqual([record.issue_no for record in records], ["26/026", "26/027"])

    def test_latest_source_falls_back_to_history_for_continuity(self) -> None:
        self.add_draws(1, 25)
        gapped = self.make_draw("26/027", "2026-01-27", seed=27)
        history = [
            self.make_draw("26/026", "2026-01-26", seed=26),
            gapped,
        ]

        def fake_fetch(url: str, source_label: str, third_party_max_pages: int = 0):
            return [gapped] if url == "official-url" else history

        with patch.object(marksix, "fetch_marksix6_records", return_value=[gapped]):
            with patch.object(marksix, "fetch_records_from_url", side_effect=fake_fetch):
                records, source, url = marksix.fetch_latest_records_with_fallback(
                    self.conn,
                    "official-url",
                    ["history-url"],
                    marksix6_url="marksix6-url",
                    lottery_hk_url="",
                )

        self.assertEqual(source, "third_party_api_1")
        self.assertEqual(url, "history-url")
        self.assertEqual([record.issue_no for record in records], ["26/026", "26/027"])

    def test_sync_latest_once_skips_when_no_new_draw(self) -> None:
        self.add_draws(1, 25)
        latest = self.make_draw("26/025", "2026-01-25", seed=25)
        args = SimpleNamespace(
            csv="unused.csv",
            third_party_url=[],
            third_party_max_pages=1,
            official_url="official-url",
            marksix6_url="marksix6-url",
            lottery_hk_url="lottery-hk-url",
            require_continuity=True,
            remine=False,
            with_backtest=False,
        )

        with patch.object(
            marksix,
            "fetch_latest_records_with_fallback",
            return_value=([latest], "marksix6_api", "marksix6-url"),
        ):
            with patch.object(marksix, "refresh_after_sync") as refresh:
                changed = marksix.sync_latest_once(self.conn, args)

        self.assertFalse(changed)
        refresh.assert_not_called()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prediction_runs").fetchone()[0], 0)
        state = marksix.get_sync_state(self.conn)
        self.assertIn("last_check_at", state)
        self.assertNotIn("last_sync_at", state)

    def test_sync_latest_once_processes_new_draw(self) -> None:
        self.add_draws(1, 25)
        latest = self.make_draw("26/026", "2026-01-26", seed=26)
        args = SimpleNamespace(
            csv="unused.csv",
            third_party_url=[],
            third_party_max_pages=1,
            official_url="official-url",
            marksix6_url="marksix6-url",
            lottery_hk_url="lottery-hk-url",
            require_continuity=True,
            remine=False,
            with_backtest=False,
        )

        with patch.object(
            marksix,
            "fetch_latest_records_with_fallback",
            return_value=([latest], "marksix6_api", "marksix6-url"),
        ):
            changed = marksix.sync_latest_once(self.conn, args)

        self.assertTrue(changed)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM draws").fetchone()[0], 26)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM prediction_runs WHERE issue_no = '26/027' AND status = 'PENDING'"
            ).fetchone()[0],
            len(marksix.STRATEGY_IDS),
        )
        self.assertEqual(marksix.get_sync_state(self.conn)["last_sync_issue"], "26/026")

    def test_sync_latest_once_retries_refresh_after_post_commit_failure(self) -> None:
        self.add_draws(1, 25)
        latest = self.make_draw("26/026", "2026-01-26", seed=26)
        args = SimpleNamespace(
            csv="unused.csv",
            third_party_url=[],
            third_party_max_pages=1,
            official_url="official-url",
            marksix6_url="marksix6-url",
            lottery_hk_url="lottery-hk-url",
            require_continuity=True,
            remine=False,
            with_backtest=False,
        )

        with patch.object(
            marksix,
            "fetch_latest_records_with_fallback",
            return_value=([latest], "marksix6_api", "marksix6-url"),
        ):
            with patch.object(
                marksix,
                "refresh_after_sync",
                side_effect=[RuntimeError("boom"), ({}, 0, 0, 0, "26/027", 0)],
            ) as refresh:
                with self.assertRaises(RuntimeError):
                    marksix.sync_latest_once(self.conn, args)
                self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM draws").fetchone()[0], 26)
                self.assertEqual(marksix.get_model_state(self.conn, marksix.REFRESH_REQUIRED_KEY), "1")
                self.assertTrue(marksix.sync_latest_once(self.conn, args))

        self.assertEqual(refresh.call_count, 2)
        self.assertEqual(marksix.get_model_state(self.conn, marksix.REFRESH_REQUIRED_KEY), "0")
        self.assertEqual(marksix.get_sync_state(self.conn)["last_sync_issue"], "26/026")

    def test_home_render_shows_freshness_state(self) -> None:
        self.add_draws(1, 25)
        marksix.record_sync_state(self.conn, "marksix6_api", "marksix6-url", "26/025")
        marksix.record_sync_state(
            self.conn,
            "official_api",
            "official-url",
            "26/025",
            checked_only=True,
        )

        html = web_app.render_home(self.db_path)

        self.assertIn("最近同步", html)
        self.assertIn("最近检查", html)
        self.assertIn("marksix6_api", html)

    def test_parser_supports_latest_and_watch(self) -> None:
        parser = marksix.build_parser()
        sync_args = parser.parse_args(["sync", "--source", "latest"])
        watch_args = parser.parse_args(["watch", "--once", "--with-backtest"])
        update_args = parser.parse_args(["--update", "--with-backtest"])

        self.assertEqual(sync_args.source, "latest")
        self.assertTrue(watch_args.once)
        self.assertTrue(watch_args.with_backtest)
        self.assertTrue(update_args.with_backtest)

    def test_sqlite_foreign_keys_and_wal_are_enabled(self) -> None:
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                """
                INSERT INTO prediction_picks(run_id, pick_type, number, rank, score, reason)
                VALUES (999, 'MAIN', 1, 1, 0.0, 'orphan')
                """
            )

    def test_historical_prediction_uses_only_prior_draws(self) -> None:
        self.add_draws(1, 30)
        target_issue = "26/025"
        marksix.generate_predictions(self.conn, target_issue)
        before = self.prediction_snapshot(target_issue)

        self.add_draws(31, 20, high_numbers=True)
        self.conn.execute("DELETE FROM prediction_runs WHERE issue_no = ?", (target_issue,))
        self.conn.commit()
        marksix.generate_predictions(self.conn, target_issue)
        after = self.prediction_snapshot(target_issue)

        self.assertEqual(before, after)

    def test_reviewed_predictions_are_not_overwritten(self) -> None:
        self.add_draws(1, 25)
        target_issue = "26/021"
        marksix.generate_predictions(self.conn, target_issue)
        marksix.review_issue(self.conn, target_issue)
        before = self.prediction_snapshot(target_issue)

        marksix.generate_predictions(self.conn, target_issue)
        after = self.prediction_snapshot(target_issue)

        self.assertEqual(before, after)
        self.assertTrue(all(status == "REVIEWED" for status, _ in after.values()))

    def test_rebuild_failure_preserves_previous_results(self) -> None:
        self.add_draws(1, 25)
        now = marksix.utc_now()
        cursor = self.conn.execute(
            """
            INSERT INTO prediction_runs(
                issue_no, strategy, status, hit_count, hit_rate,
                hit_count_10, hit_rate_10, hit_count_14, hit_rate_14,
                hit_count_20, hit_rate_20, special_hit, created_at, reviewed_at
            )
            VALUES ('26/021', 'sentinel', 'REVIEWED', 1, ?, 1, ?, 1, ?, 1, ?, 0, ?, ?)
            """,
            (round(1 / 6, 4), round(1 / 6, 4), round(1 / 6, 4), round(1 / 6, 4), now, now),
        )
        self.conn.executemany(
            """
            INSERT INTO prediction_picks(run_id, pick_type, number, rank, score, reason)
            VALUES (?, ?, ?, ?, 0.0, 'sentinel')
            """,
            [(cursor.lastrowid, "MAIN", number, rank) for rank, number in enumerate(range(1, 7), 1)]
            + [(cursor.lastrowid, "SPECIAL", 7, 1)],
        )
        self.conn.commit()

        with patch.object(marksix, "generate_strategy", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                marksix.run_historical_backtest(
                    self.conn,
                    min_history=20,
                    rebuild=True,
                    progress_every=0,
                )
        self.conn.rollback()

        row = self.conn.execute(
            "SELECT status FROM prediction_runs WHERE issue_no = '26/021' AND strategy = 'sentinel'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "REVIEWED")

    def test_home_render_does_not_generate_predictions(self) -> None:
        self.add_draws(1, 25)
        html = web_app.render_home(self.db_path)
        self.assertIn("香港六合彩本地看板", html)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prediction_runs").fetchone()[0], 0)

    def test_page_motion_is_progressive_enhancement(self) -> None:
        self.add_draws(1, 25)
        html = web_app.render_home(self.db_path)
        self.assertIn("motion-ready", html)
        self.assertIn("prefers-reduced-motion", html)
        self.assertIn("data-count=", html)
        self.assertIn("ms-rise-in", html)
        # Static export keeps motion script and relative links.
        out = Path(self.temp_dir.name) / "motion_site"
        web_app.export_static_site(self.db_path, str(out))
        index = (out / "index.html").read_text(encoding="utf-8")
        self.assertIn("motion-ready", index)
        self.assertNotIn('href="/"', index)

    def test_page_metadata_and_skip_link(self) -> None:
        self.add_draws(1, 25)
        html = web_app.render_home(self.db_path)
        self.assertIn('<meta name="description"', html)
        self.assertIn('<meta name="theme-color"', html)
        self.assertIn('<meta property="og:title"', html)
        self.assertIn('rel="icon" href="data:image/svg+xml', html)
        self.assertIn('class="skip-link" href="#main-content"', html)
        self.assertIn('<main id="main-content">', html)
        self.assertIn('aria-label="主导航"', html)

    def test_assessment_report_nav_and_links(self) -> None:
        # All dashboard pages link to the assessment report, placed after history.
        home = web_app.render_home(self.db_path)
        self.assertIn("评估报告", home)
        self.assertIn('href="/assessment"', home)
        review = web_app.render_review(self.db_path)
        self.assertIn('href="/assessment"', review)

        # Report page itself is self-contained with a full site nav and no
        # leftover placeholders in either mode.
        for mode in (False, True):
            report = web_app.render_assessment(static_mode=mode)
            self.assertIn("引入外部特征的可行性评估", report)
            for label in ("预测看板", "复盘总览", "历史开奖", "评估报告"):
                self.assertIn(label, report)
            for ph in ("__HOME_HREF__", "__REVIEW_HREF__", "__HISTORY_HREF__", "__ASSESSMENT_HREF__"):
                self.assertNotIn(ph, report)
        static_report = web_app.render_assessment(static_mode=True)
        self.assertIn('href="assessment.html"', static_report)
        self.assertIn('href="history.html"', static_report)
        live_report = web_app.render_assessment()
        self.assertIn('href="/assessment"', live_report)
        self.assertIn('href="/history"', live_report)

    def test_home_picker_targets_issue_route(self) -> None:
        self.add_draws(1, 25)
        html = web_app.render_home(self.db_path)
        self.assertIn("action='/issue'", html)
        self.assertNotIn("action='/'", html)

    def test_routes_home_always_newest_and_issue_allows_specific(self) -> None:
        self.add_draws(1, 25)

        class QuietHandler(web_app.Handler):
            db_path = self.db_path
            auto_sync_enabled = False

            def log_message(self, _format: str, *_args: object) -> None:
                pass

        def fetch(path: str) -> str:
            server = web_app.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urlopen(f"http://127.0.0.1:{server.server_port}{path}", timeout=2) as response:
                    return response.read().decode("utf-8")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        # Home ignores a stale ?issue= parameter and always renders newest (26/025).
        home = fetch("/?issue=26%2F003")
        self.assertIn("最新开奖期号</div><div class='kpi-value count-up'>2026/025", home)
        # Dedicated /issue route still opens a specific historical issue.
        specific = fetch("/issue?issue=26%2F003")
        self.assertIn("开奖期号 · 2026/003", specific)

    def test_assessment_route_serves_report(self) -> None:
        class QuietHandler(web_app.Handler):
            db_path = self.db_path
            auto_sync_enabled = False

            def log_message(self, _format: str, *_args: object) -> None:
                pass

        server = web_app.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{server.server_port}/assessment", timeout=2) as response:
                body = response.read().decode("utf-8")
                self.assertEqual(response.status, 200)
                self.assertIn("引入外部特征的可行性评估", body)
                self.assertIn('href="/assessment"', body)
                self.assertNotIn("__HOME_HREF__", body)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_health_endpoint_reports_database_status(self) -> None:
        class QuietHandler(web_app.Handler):
            db_path = self.db_path

            def log_message(self, _format: str, *_args: object) -> None:
                pass

        server = web_app.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{server.server_port}/healthz", timeout=2) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read()), {"status": "ok"})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        missing_path = str(Path(self.temp_dir.name) / "missing.db")
        QuietHandler.db_path = missing_path
        server = web_app.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with self.assertRaises(HTTPError) as raised:
                urlopen(f"http://127.0.0.1:{server.server_port}/healthz", timeout=2)
            self.assertEqual(raised.exception.code, 503)
            self.assertFalse(Path(missing_path).exists())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def _reset_auto_sync(self) -> None:
        with web_app.AUTO_SYNC._lock:
            web_app.AUTO_SYNC._last_attempt = None
            web_app.AUTO_SYNC._last_success = 0.0
            web_app.AUTO_SYNC._last_error = ""

    def test_auto_sync_first_attempt_is_not_throttled_on_fresh_process(self) -> None:
        # CI runners can have a small time.monotonic() right after boot; an
        # unset attempt must not look like "recently tried" and block sync.
        self.add_draws(1, 25)
        self._reset_auto_sync()
        self.assertIsNone(web_app.AUTO_SYNC.snapshot()["last_attempt"])
        calls = []
        with patch.object(web_app, "sync_latest_once", side_effect=lambda conn, args: calls.append(1)):
            with patch.object(web_app.time, "monotonic", return_value=10.0):
                web_app.AUTO_SYNC.maybe_sync(
                    self.db_path, web_app.build_sync_args(self.db_path), 300.0
                )
        self.assertEqual(len(calls), 1)

    def test_auto_sync_runs_on_visit_and_is_throttled(self) -> None:
        self.add_draws(1, 25)
        self._reset_auto_sync()
        calls = []

        def fake_sync(conn, args):
            calls.append(args.db)

        with patch.object(web_app, "sync_latest_once", side_effect=fake_sync):
            web_app.AUTO_SYNC.maybe_sync(
                self.db_path, web_app.build_sync_args(self.db_path), 300.0
            )
            web_app.AUTO_SYNC.maybe_sync(
                self.db_path, web_app.build_sync_args(self.db_path), 300.0
            )

        self.assertEqual(len(calls), 1)
        self.assertGreater(web_app.AUTO_SYNC.snapshot()["last_success"], 0)

    def test_auto_sync_failure_does_not_raise(self) -> None:
        self.add_draws(1, 25)
        self._reset_auto_sync()

        with patch.object(
            web_app, "sync_latest_once", side_effect=RuntimeError("network down")
        ):
            web_app.AUTO_SYNC.maybe_sync(
                self.db_path, web_app.build_sync_args(self.db_path), 300.0
            )

        self.assertIn("network down", web_app.AUTO_SYNC.snapshot()["last_error"])
        self.assertEqual(web_app.AUTO_SYNC.snapshot()["last_success"], 0)

    def test_visit_skips_sync_when_disabled(self) -> None:
        self.add_draws(1, 25)
        self._reset_auto_sync()
        calls = []

        class QuietHandler(web_app.Handler):
            db_path = self.db_path
            auto_sync_enabled = False

            def log_message(self, _format: str, *_args: object) -> None:
                pass

        with patch.object(
            web_app, "sync_latest_once", side_effect=lambda conn, args: calls.append(1)
        ):
            server = web_app.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urlopen(f"http://127.0.0.1:{server.server_port}/", timeout=2) as response:
                    self.assertEqual(response.status, 200)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertEqual(calls, [])

    def test_html_response_has_no_store_headers(self) -> None:
        self.add_draws(1, 25)
        self._reset_auto_sync()

        class QuietHandler(web_app.Handler):
            db_path = self.db_path
            auto_sync_enabled = False

            def log_message(self, _format: str, *_args: object) -> None:
                pass

        server = web_app.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{server.server_port}/", timeout=2) as response:
                self.assertEqual(response.status, 200)
                self.assertIn("no-store", response.headers.get("Cache-Control", ""))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_build_sync_args_uses_defaults(self) -> None:
        args = web_app.build_sync_args(self.db_path)
        self.assertEqual(args.db, self.db_path)
        self.assertEqual(args.csv, marksix.CSV_PATH_DEFAULT)
        self.assertTrue(args.require_continuity)
        self.assertFalse(args.with_backtest)
        self.assertFalse(args.remine)

    def test_history_page_renders_stats_and_pagination(self) -> None:
        self.add_draws(1, 55)
        html = web_app.render_history(self.db_path, page=2, sort_mode="number")
        self.assertIn("历史开奖数据", html)
        self.assertIn("特别号码出现统计", html)
        self.assertIn("2026/005", html)
        self.assertIn("共 55 期", html)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM draws").fetchone()[0], 55)

    def test_static_export_uses_relative_links_and_responsive_layout(self) -> None:
        self.add_draws(1, 55)
        marksix.run_historical_backtest(
            self.conn,
            min_history=30,
            rebuild=True,
            progress_every=0,
        )
        marksix.generate_predictions(self.conn)
        output = Path(self.temp_dir.name) / "site"

        count = web_app.export_static_site(self.db_path, str(output))

        self.assertGreater(count, 0)
        for name in (
            "index.html",
            "review.html",
            "history.html",
            "assessment.html",
            "history-number-2.html",
            "issue-26-055.html",
            "review-26-055.html",
            ".nojekyll",
        ):
            self.assertTrue((output / name).is_file(), name)

        index = (output / "index.html").read_text(encoding="utf-8")
        review = (output / "review.html").read_text(encoding="utf-8")
        history = (output / "history.html").read_text(encoding="utf-8")
        self.assertIn('href="index.html"', index)
        self.assertIn("location.href='issue-'", index)
        self.assertNotIn('href="/"', index)
        self.assertIn(".table-wrap", review)
        self.assertIn("location.href='review-'", review)
        self.assertIn("history-number-1.html", history)
        self.assertIn("history-rate-2.html", history)
        self.assertNotIn("/history?page=", history)
        self.assertIn("@media (max-width: 768px)", index)
        assessment = (output / "assessment.html").read_text(encoding="utf-8")
        self.assertIn("引入外部特征的可行性评估", assessment)
        self.assertIn('href="assessment.html"', assessment)
        self.assertIn("评估报告", index)
        self.assertNotIn("__HOME_HREF__", assessment)

    def test_backtest_creates_all_candidate_pool_sizes(self) -> None:
        self.add_draws(1, 22)
        issues, runs = marksix.run_historical_backtest(
            self.conn,
            min_history=20,
            rebuild=True,
            progress_every=0,
        )
        self.assertEqual((issues, runs), (2, 2 * len(marksix.STRATEGY_IDS)))
        pool_sizes = self.conn.execute(
            "SELECT DISTINCT pool_size FROM prediction_pools ORDER BY pool_size"
        ).fetchall()
        self.assertEqual([row["pool_size"] for row in pool_sizes], [6, 10, 14, 20])

    def test_adaptive_strategy_has_valid_pools_and_special(self) -> None:
        self.add_draws(1, 25)
        marksix.generate_predictions(self.conn, "26/021")

        row = self.conn.execute(
            "SELECT id FROM prediction_runs WHERE issue_no = ? AND strategy = ?",
            ("26/021", marksix.ADAPTIVE_STRATEGY_ID),
        ).fetchone()
        self.assertIsNotNone(row)
        run_id = int(row["id"])
        picks = self.conn.execute(
            "SELECT pick_type, number FROM prediction_picks WHERE run_id = ?",
            (run_id,),
        ).fetchall()
        main = {pick["number"] for pick in picks if pick["pick_type"] == "MAIN"}
        special = {pick["number"] for pick in picks if pick["pick_type"] == "SPECIAL"}
        self.assertEqual(len(main), 6)
        self.assertEqual(len(special), 1)
        self.assertTrue(main.isdisjoint(special))

        pools = {
            size: set(marksix.get_pool_numbers_for_run(self.conn, run_id, size))
            for size in (6, 10, 14, 20)
        }
        self.assertTrue(pools[6] <= pools[10] <= pools[14] <= pools[20])
        self.assertEqual([len(pools[size]) for size in (6, 10, 14, 20)], [6, 10, 14, 20])

    def test_adaptive_ensemble_uses_adaptive_expert_score_map(self) -> None:
        self.add_draws(1, 25)
        draws = [
            json.loads(row["numbers_json"])
            for row in self.conn.execute("SELECT numbers_json FROM draws ORDER BY draw_date")
        ]
        adaptive_score_map = {number: float(number) for number in marksix.ALL_NUMBERS}
        with patch.object(
            marksix, "_rank_vote_score", wraps=marksix._rank_vote_score
        ) as vote:
            picks, special_number, _, _ = marksix.generate_strategy(
                draws,
                marksix.ADAPTIVE_ENSEMBLE_STRATEGY_ID,
                adaptive_score_map=adaptive_score_map,
            )
        self.assertEqual(len(vote.call_args.args[0]), 6)
        self.assertIs(vote.call_args.args[0][-1], adaptive_score_map)
        self.assertEqual(len(picks), 6)
        self.assertNotIn(special_number, {number for number, _, _, _ in picks})

    def test_adaptive_ensemble_prediction_has_valid_pools_and_special(self) -> None:
        self.add_draws(1, 25)
        marksix.generate_predictions(self.conn, "26/021")
        row = self.conn.execute(
            "SELECT id FROM prediction_runs WHERE issue_no = ? AND strategy = ?",
            ("26/021", marksix.ADAPTIVE_ENSEMBLE_STRATEGY_ID),
        ).fetchone()
        self.assertIsNotNone(row)
        run_id = int(row["id"])
        picks = self.conn.execute(
            "SELECT pick_type, number FROM prediction_picks WHERE run_id = ?",
            (run_id,),
        ).fetchall()
        main = {pick["number"] for pick in picks if pick["pick_type"] == "MAIN"}
        special = {pick["number"] for pick in picks if pick["pick_type"] == "SPECIAL"}
        self.assertEqual(len(main), 6)
        self.assertEqual(len(special), 1)
        self.assertTrue(main.isdisjoint(special))
        pools = {
            size: set(marksix.get_pool_numbers_for_run(self.conn, run_id, size))
            for size in (6, 10, 14, 20)
        }
        self.assertTrue(pools[6] <= pools[10] <= pools[14] <= pools[20])
        self.assertEqual([len(pools[size]) for size in (6, 10, 14, 20)], [6, 10, 14, 20])

    def test_incremental_backtest_adds_adaptive_ensemble_without_rebuilding_experts(self) -> None:
        self.add_draws(1, 22)
        marksix.run_historical_backtest(
            self.conn,
            min_history=20,
            rebuild=True,
            progress_every=0,
        )
        self.conn.execute(
            "DELETE FROM prediction_runs WHERE strategy = ?",
            (marksix.ADAPTIVE_ENSEMBLE_STRATEGY_ID,),
        )
        self.conn.commit()
        issues, runs = marksix.run_historical_backtest(
            self.conn,
            min_history=20,
            rebuild=False,
            progress_every=0,
        )
        self.assertEqual((issues, runs), (2, 2))
        count = self.conn.execute(
            "SELECT COUNT(*) FROM prediction_runs WHERE strategy = ?",
            (marksix.ADAPTIVE_ENSEMBLE_STRATEGY_ID,),
        ).fetchone()[0]
        self.assertEqual(count, 2)

    def test_adaptive_weights_are_bounded_and_ignore_current_outcome(self) -> None:
        self.add_draws(1, 30)
        marksix.run_historical_backtest(
            self.conn,
            min_history=20,
            rebuild=True,
            progress_every=0,
        )
        target_issue = "26/026"
        before = marksix._adaptive_performance_weights(self.conn, target_issue, "main")

        rank_maps = {
            strategy: {number: ((number + index) % 49) / 48.0 for number in marksix.ALL_NUMBERS}
            for index, strategy in enumerate(marksix.ADAPTIVE_EXPERT_IDS)
        }
        coherence = marksix._adaptive_coherence_weights(rank_maps)
        combined = marksix._combine_adaptive_weights(before, coherence)
        self.assertAlmostEqual(sum(combined.values()), 1.0)
        self.assertTrue(all(weight >= marksix.ADAPTIVE_WEIGHT_FLOOR for weight in combined.values()))

        extreme_performance = {strategy: 0.01 for strategy in marksix.ADAPTIVE_EXPERT_IDS}
        extreme_performance[marksix.ADAPTIVE_EXPERT_IDS[0]] = 0.97
        extreme = marksix._combine_adaptive_weights(extreme_performance, coherence)
        self.assertAlmostEqual(sum(extreme.values()), 1.0)
        self.assertTrue(all(weight >= marksix.ADAPTIVE_WEIGHT_FLOOR for weight in extreme.values()))

        self.conn.execute(
            """
            UPDATE prediction_runs
            SET hit_count = 6, hit_rate = 1.0, special_hit = 1
            WHERE issue_no = ? AND strategy = ?
            """,
            (target_issue, "hot_v1"),
        )
        self.conn.commit()
        after = marksix._adaptive_performance_weights(self.conn, target_issue, "main")
        self.assertEqual(before, after)

    def test_incremental_backtest_only_adds_missing_strategy(self) -> None:
        self.add_draws(1, 22)
        marksix.run_historical_backtest(
            self.conn,
            min_history=20,
            rebuild=True,
            progress_every=0,
        )
        self.conn.execute(
            "DELETE FROM prediction_runs WHERE strategy = ?",
            (marksix.ADAPTIVE_STRATEGY_ID,),
        )
        self.conn.commit()

        issues, runs = marksix.run_historical_backtest(
            self.conn,
            min_history=20,
            rebuild=False,
            progress_every=0,
        )
        self.assertEqual((issues, runs), (2, 2))

    def test_mined_config_cache_tracks_latest_issue(self) -> None:
        self.add_draws(1, 25)
        first_cfg = dict(marksix._default_mined_config(), window=40.0)
        second_cfg = dict(marksix._default_mined_config(), window=60.0)
        with patch.object(
            marksix,
            "mined_config_for_history",
            side_effect=[first_cfg, second_cfg],
        ) as build:
            self.assertEqual(marksix.ensure_mined_pattern_config(self.conn), first_cfg)
            self.assertEqual(marksix.ensure_mined_pattern_config(self.conn), first_cfg)
            self.add_draws(26, 1)
            self.assertEqual(marksix.ensure_mined_pattern_config(self.conn), second_cfg)
        self.assertEqual(build.call_count, 2)

    def test_mined_config_history_uses_fifty_issue_bucket(self) -> None:
        self.add_draws(1, 160)
        rows = marksix._draws_ordered_asc(self.conn)
        expected = dict(marksix._default_mined_config(), window=120.0)
        with patch.object(marksix, "mine_pattern_result", return_value=(expected, {})) as mine:
            self.assertEqual(marksix.mined_config_for_history(rows), expected)
        mine.assert_called_once()
        self.assertEqual(len(mine.call_args.args[0]), 150)

    def test_duckdb_mining_matches_python_reference(self) -> None:
        self.add_draws(1, 130)
        rows = marksix._draws_ordered_asc(self.conn)
        candidates = marksix._candidate_mined_configs()[:12]
        duckdb_scores = marksix._duckdb_candidate_scores(rows, candidates, 20, 100)
        python_scores = marksix._python_candidate_scores(rows, candidates, 20, 100)
        self.assertEqual(len(duckdb_scores), len(candidates))
        for duck, py in zip(duckdb_scores, python_scores):
            self.assertAlmostEqual(duck, py, places=12)

    def test_mined_config_falls_back_without_duckdb(self) -> None:
        self.add_draws(1, 130)
        rows = marksix._draws_ordered_asc(self.conn)
        candidates = marksix._candidate_mined_configs()
        fallback_scores = [0.25] * len(candidates)
        with (
            patch.object(marksix, "_duckdb_candidate_scores", side_effect=ImportError("no duckdb")),
            patch.object(
                marksix, "_python_candidate_scores", return_value=fallback_scores
            ) as fallback,
        ):
            cfg = marksix.mine_pattern_config_from_rows(rows)
        fallback.assert_called_once()
        # Flat fallback scores give no out-of-sample gain: the gate must keep
        # the default config instead of adopting an arbitrary noise champion.
        self.assertEqual(cfg, marksix._default_mined_config())

    def test_default_config_is_selectable_and_special_bonus_removed(self) -> None:
        candidates = marksix._candidate_mined_configs()
        default = marksix._default_mined_config()
        self.assertEqual(candidates[-1], default)
        self.assertEqual(float(default["special_bonus"]), 0.0)
        self.assertTrue(all(float(c["special_bonus"]) == 0.0 for c in candidates))
        self.assertGreater(len(candidates), 100)

    def test_fold_scores_match_single_fold_and_python_reference(self) -> None:
        self.add_draws(1, 130)
        rows = marksix._draws_ordered_asc(self.conn)
        candidates = marksix._candidate_mined_configs()[:12]
        matrix_duck = marksix._duckdb_candidate_scores(rows, candidates, 20, 100, folds=3)
        matrix_py = marksix._python_candidate_scores(rows, candidates, 20, 100, folds=3)
        single = marksix._duckdb_candidate_scores(rows, candidates, 20, 100)
        self.assertEqual(len(matrix_duck), len(candidates))
        for duck, py, flat in zip(matrix_duck, matrix_py, single):
            self.assertEqual(len(duck), 3)
            for d, p in zip(duck, py):
                self.assertAlmostEqual(d, p, places=12)
            # Fold averages stay near the single overall average.
            self.assertAlmostEqual(sum(duck) / 3, flat, delta=0.02)

    def test_walk_forward_gate_rejects_noise_and_accepts_real_gain(self) -> None:
        candidates = marksix._candidate_mined_configs()
        base = len(candidates) - 1
        scores = [[0.12] * 3 for _ in candidates]
        scores[0] = [0.14, 0.11, 0.11]  # wins on fold 0, collapses afterwards
        cfg, diag = marksix._select_mined_config(candidates, scores, 3, base)
        self.assertEqual(cfg, marksix._default_mined_config())
        self.assertFalse(diag["adopted"])
        self.assertLess(float(diag["mean_oos_gain"]), 0)
        self.assertIn("回退默认配置", str(diag["verdict"]))
        self.assertIn("oos_gains", diag)

        scores[7] = [0.15, 0.16, 0.17]  # consistent out-of-sample gain
        cfg2, diag2 = marksix._select_mined_config(candidates, scores, 3, base)
        self.assertTrue(diag2["adopted"])
        self.assertEqual(cfg2, candidates[7])
        self.assertGreater(float(diag2["z"]), marksix.MINED_SELECTION_Z)

    def test_mining_diagnostics_are_cached_and_printed(self) -> None:
        self.add_draws(1, 160)
        cfg = marksix.ensure_mined_pattern_config(self.conn)
        diag = marksix.mining_diagnostics(self.conn)
        self.assertEqual(cfg, marksix._default_mined_config())
        self.assertIn("adopted", diag)
        self.assertIn("verdict", diag)
        self.assertIn("folds", diag)
        output = io.StringIO()
        with redirect_stdout(output):
            marksix.print_dashboard(self.conn)
        self.assertIn("规律挖掘诊断", output.getvalue())

    def test_review_page_shows_mining_diagnostics(self) -> None:
        self.add_draws(1, 160)
        html = web_app.render_review(self.db_path)
        self.assertIn("规律挖掘诊断", html)
        self.assertIn("walk-forward 选参验证", html)
        self.assertIn("暂无挖掘记录", html)
        marksix.ensure_mined_pattern_config(self.conn)
        html2 = web_app.render_review(self.db_path)
        self.assertIn("无样本外证据，回退默认配置", html2)
        self.assertIn("回退默认配置", html2)

    def _add_reviewed_run(self, issue: str, strategy: str, hits: int) -> None:
        now = marksix.utc_now()
        rate = hits / 6.0
        self.conn.execute(
            """
            INSERT INTO prediction_runs(
                issue_no, strategy, status, hit_count, hit_rate,
                hit_count_10, hit_rate_10, hit_count_14, hit_rate_14,
                hit_count_20, hit_rate_20, special_hit, created_at, reviewed_at
            )
            VALUES (?, ?, 'REVIEWED', ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (issue, strategy, hits, rate, hits, rate, hits, rate, hits, rate, now, now),
        )

    def test_ensemble_integration_diagnostics_paired_gain(self) -> None:
        self.add_draws(1, 10)
        strategies = list(marksix.ENSEMBLE_MEMBER_IDS) + [
            "ensemble_v2", "ensemble_v3", "coherence_adaptive_v3",
        ]
        # 10 issues: members hit 2 each; ensemble_v2 always hits 3 (constant +1 gain).
        for seq in range(1, 11):
            for strategy in strategies:
                hits = 3 if strategy == "ensemble_v2" else 2
                self._add_reviewed_run(f"26/{seq:03d}", strategy, hits)
        self.conn.commit()
        diag = {str(d["strategy"]): d for d in marksix.ensemble_integration_diagnostics(self.conn)}
        self.assertIn("ensemble_v2", diag)
        self.assertAlmostEqual(float(diag["ensemble_v2"]["gain"]), 1.0 / 6.0, places=6)
        self.assertGreater(float(diag["ensemble_v2"]["z"]), marksix.SIGNIFICANCE_Z_THRESHOLD)
        self.assertEqual(diag["ensemble_v2"]["verdict"], "集成增益显著")
        # ensemble_v3 equals member mean -> zero gain, no verdict
        self.assertAlmostEqual(float(diag["ensemble_v3"]["gain"]), 0.0, places=6)
        self.assertEqual(diag["ensemble_v3"]["verdict"], "与成员均值无异")

    def test_ensemble_integration_diagnostics_requires_all_members(self) -> None:
        self.add_draws(1, 1)
        # Only one member present: cannot form a paired comparison -> no rows.
        self._add_reviewed_run("26/001", "hot_v1", 3)
        self._add_reviewed_run("26/001", "ensemble_v2", 4)
        self.conn.commit()
        self.assertEqual(marksix.ensemble_integration_diagnostics(self.conn), [])

    def test_ensemble_diagnostics_in_cli_and_review_page(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            marksix.print_dashboard(self.conn)
        self.assertIn("组合策略集成增益诊断", output.getvalue())
        html = web_app.render_review(self.db_path)
        self.assertIn("组合策略集成增益诊断", html)
        self.assertIn("配对检验", html)
        self.assertIn("暂无组合策略复盘数据", html)

    def test_meta_ensemble_diagnostics_empty(self) -> None:
        self.assertEqual(marksix.meta_ensemble_diagnostics(self.conn), {})

    def test_meta_ensemble_diagnostics_paired_gain(self) -> None:
        strategies = ["ensemble_v2", "ensemble_v3", "coherence_adaptive_v3"] + list(marksix.ADAPTIVE_EXPERT_IDS)
        # 30 issues: v3 always hits one more than v2 (constant +1 gain).
        for seq in range(1, 31):
            issue = f"26/{seq:03d}"
            for strategy in strategies:
                hits = 3 if strategy == "ensemble_v3" else 2
                self._add_reviewed_run(issue, strategy, hits)
        self.conn.commit()
        diag = marksix.meta_ensemble_diagnostics(self.conn)
        self.assertIn("v3_vs_v2", diag)
        self.assertAlmostEqual(float(diag["v3_vs_v2"]["gain"]), 1.0 / 6.0, places=6)
        self.assertGreater(float(diag["v3_vs_v2"]["z"]), marksix.SIGNIFICANCE_Z_THRESHOLD)
        self.assertEqual(diag["v3_verdict"], "增益显著")
        # adaptive expert equals base mean -> zero gain
        self.assertAlmostEqual(float(diag["adaptive_vs_base"]["gain"]), 0.0, places=6)
        self.assertEqual(diag["adaptive_verdict"], "与参照无异")

    def test_meta_diagnostics_in_cli_and_review_page(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            marksix.print_dashboard(self.conn)
        self.assertIn("自适应元集成诊断", output.getvalue())
        html = web_app.render_review(self.db_path)
        self.assertIn("自适应元集成诊断", html)
        self.assertIn("analyze_meta.py", html)

    def _add_reviewed_run_with_picks(self, issue: str, strategy: str, hits: int) -> int:
        now = marksix.utc_now()
        rate = hits / 6.0
        cursor = self.conn.execute(
            """
            INSERT INTO prediction_runs(
                issue_no, strategy, status, hit_count, hit_rate,
                hit_count_10, hit_rate_10, hit_count_14, hit_rate_14,
                hit_count_20, hit_rate_20, special_hit, created_at, reviewed_at
            )
            VALUES (?, ?, 'REVIEWED', ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (issue, strategy, hits, rate, hits, rate, hits, rate, hits, rate, now, now),
        )
        self.conn.executemany(
            "INSERT INTO prediction_picks(run_id, pick_type, number, rank, score, reason) "
            "VALUES (?, 'MAIN', ?, ?, 0.0, 'test')",
            [(cursor.lastrowid, number, rank) for rank, number in enumerate(range(1, 7), 1)],
        )
        return cursor.lastrowid

    def test_coherence_structure_diagnostics(self) -> None:
        self.add_draws(1, 2)
        for issue in ("26/001", "26/002"):
            for strategy in marksix.ADAPTIVE_EXPERT_IDS:
                self._add_reviewed_run_with_picks(issue, strategy, 2)
        self.conn.commit()
        diag = marksix.coherence_structure_diagnostics(self.conn)
        self.assertEqual(diag["issues"], 2)
        self.assertEqual(diag["direction"], "conformist")
        self.assertIn("维持当前结构", diag["verdict"])
        self.assertEqual(set(diag["weights"]), set(marksix.ADAPTIVE_EXPERT_IDS))
        self.assertAlmostEqual(sum(diag["weights"].values()), 1.0, places=6)
        self.assertIn(diag["top_strategy"], marksix.ADAPTIVE_EXPERT_IDS)

    def test_coherence_structure_diagnostics_empty(self) -> None:
        self.assertEqual(marksix.coherence_structure_diagnostics(self.conn), {})

    def test_coherence_diagnostics_in_cli_and_review_page(self) -> None:
        self.add_draws(1, 1)
        for strategy in marksix.ADAPTIVE_EXPERT_IDS:
            self._add_reviewed_run_with_picks("26/001", strategy, 2)
        self.conn.commit()
        output = io.StringIO()
        with redirect_stdout(output):
            marksix.print_dashboard(self.conn)
        self.assertIn("一致性自适应结构诊断", output.getvalue())
        self.assertIn("奖励从众", output.getvalue())
        html = web_app.render_review(self.db_path)
        self.assertIn("一致性自适应结构诊断", html)
        self.assertIn("奖励从众", html)

    def test_cold_rebound_diagnostics_empty(self) -> None:
        self.assertEqual(marksix.cold_rebound_diagnostics(self.conn), {})

    def test_cold_rebound_diagnostics_random(self) -> None:
        self.add_draws(1, 200)
        diag = marksix.cold_rebound_diagnostics(self.conn)
        self.assertGreater(diag["issues"], 0)
        self.assertEqual(diag["null_rank"], 24.0)
        self.assertIn("verdict", diag)
        self.assertLess(abs(float(diag["z"])), marksix.SIGNIFICANCE_Z_THRESHOLD)

    def test_cold_diagnostics_in_cli_and_review_page(self) -> None:
        self.add_draws(1, 120)
        output = io.StringIO()
        with redirect_stdout(output):
            marksix.print_dashboard(self.conn)
        self.assertIn("冷号回补假设诊断", output.getvalue())
        html = web_app.render_review(self.db_path)
        self.assertIn("冷号回补假设诊断", html)
        self.assertIn("analyze_cold.py", html)

    def test_momentum_diagnostics_empty(self) -> None:
        self.assertEqual(marksix.momentum_diagnostics(self.conn), {})

    def test_momentum_diagnostics_random(self) -> None:
        self.add_draws(1, 200)
        diag = marksix.momentum_diagnostics(self.conn)
        self.assertGreater(diag["issues"], 0)
        self.assertEqual(diag["null_rank"], 24.0)
        self.assertIn("verdict", diag)
        self.assertLess(abs(float(diag["z"])), marksix.SIGNIFICANCE_Z_THRESHOLD)

    def test_momentum_diagnostics_in_cli_and_review_page(self) -> None:
        self.add_draws(1, 120)
        output = io.StringIO()
        with redirect_stdout(output):
            marksix.print_dashboard(self.conn)
        self.assertIn("近期动量假设诊断", output.getvalue())
        html = web_app.render_review(self.db_path)
        self.assertIn("近期动量假设诊断", html)
        self.assertIn("analyze_momentum.py", html)

    def test_hot_diagnostics_empty(self) -> None:
        self.assertEqual(marksix.hot_diagnostics(self.conn), {})

    def test_hot_diagnostics_random(self) -> None:
        self.add_draws(1, 200)
        diag = marksix.hot_diagnostics(self.conn)
        self.assertGreater(diag["issues"], 0)
        self.assertEqual(diag["null_rank"], 24.0)
        # Synthetic draws have a deterministic periodic pattern, so |z| here is
        # not expected to be small — assert structural validity and that the
        # verdict is consistent with the sign/magnitude of z instead.
        z = float(diag["z"])
        self.assertTrue(math.isfinite(z))
        if z <= -marksix.SIGNIFICANCE_Z_THRESHOLD:
            self.assertEqual(diag["verdict"], "热号信号显著")
        elif z >= marksix.SIGNIFICANCE_Z_THRESHOLD:
            self.assertEqual(diag["verdict"], "中奖号反而偏冷")
        elif abs(z) >= 2.0:
            self.assertEqual(diag["verdict"], "边缘（可能是噪声）")
        else:
            self.assertEqual(diag["verdict"], "热度与随机无异")

    def test_hot_diagnostics_in_cli_and_review_page(self) -> None:
        self.add_draws(1, 120)
        output = io.StringIO()
        with redirect_stdout(output):
            marksix.print_dashboard(self.conn)
        self.assertIn("热号假设诊断", output.getvalue())
        html = web_app.render_review(self.db_path)
        self.assertIn("热号假设诊断", html)
        self.assertIn("analyze_hot.py", html)

    def test_vote_aggregation_diagnostics_empty(self) -> None:
        self.assertEqual(marksix.vote_aggregation_diagnostics(self.conn), [])

    def test_vote_aggregation_diagnostics_variants(self) -> None:
        self.add_draws(1, 200)
        diag = marksix.vote_aggregation_diagnostics(self.conn, limit=100)
        self.assertEqual(len(diag), 5)
        rules = {str(d["rule"]) for d in diag}
        self.assertEqual(rules, {"top10", "top15", "top20", "reciprocal", "mean_score"})
        for d in diag:
            self.assertGreater(int(d["n"]), 0)
            self.assertIn("verdict", d)
            self.assertLess(abs(float(d["z"])), 1e9)

    def test_vote_score_by_rule_borda_is_live_rule(self) -> None:
        scores_a = {n: float(n) for n in marksix.ALL_NUMBERS}
        scores_b = {n: float(49 - n) for n in marksix.ALL_NUMBERS}
        live = marksix._rank_vote_score([scores_a, scores_b])
        helper = marksix._vote_score_by_rule([scores_a, scores_b], "borda_full")
        for n in marksix.ALL_NUMBERS:
            self.assertAlmostEqual(live[n], helper[n], places=9)

    def test_vote_diagnostics_in_cli_and_review_page(self) -> None:
        self.add_draws(1, 120)
        output = io.StringIO()
        with redirect_stdout(output):
            marksix.print_dashboard(self.conn)
        self.assertIn("集成投票聚合诊断", output.getvalue())
        html = web_app.render_review(self.db_path)
        self.assertIn("集成投票聚合诊断", html)
        self.assertIn("analyze_vote.py", html)

    def test_schema_version_and_storage_indexes(self) -> None:
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], marksix.SCHEMA_VERSION)
        indexes = {
            row[0]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'idx_%'"
            )
        }
        self.assertTrue(
            {
                "idx_prediction_runs_strategy_status_issue",
                "idx_prediction_picks_run_type_rank",
                "idx_prediction_picks_one_special",
                "idx_prediction_pools_size_run",
            }.issubset(indexes)
        )
        self.assertEqual(marksix.validate_database_records(self.conn), [])

    def test_schema_object_validation_reports_missing_trigger_and_index(self) -> None:
        self.conn.execute("DROP TRIGGER trg_draws_insert_validate")
        self.conn.execute("DROP INDEX idx_prediction_pools_size_run")
        self.conn.commit()
        issues = marksix.validate_schema_objects(self.conn)
        self.assertIn("schema object missing: trigger trg_draws_insert_validate", issues)
        self.assertIn("schema object missing: index idx_prediction_pools_size_run", issues)
        marksix.init_db(self.conn)
        self.assertEqual(marksix.validate_schema_objects(self.conn), [])

    def test_storage_triggers_reject_invalid_draws_and_pools(self) -> None:
        now = marksix.utc_now()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                """
                INSERT INTO draws(issue_no, draw_date, numbers_json, special_number, created_at, updated_at)
                VALUES ('26/001', '2026-01-01', '[1,2,3,4,5,5]', 6, ?, ?)
                """,
                (now, now),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                """
                INSERT INTO draws(issue_no, draw_date, numbers_json, special_number, created_at, updated_at)
                VALUES ('26/001', '2026-02-30', '[1,2,3,4,5,6]', 7, ?, ?)
                """,
                (now, now),
            )

        cursor = self.conn.execute(
            "INSERT INTO prediction_runs(issue_no, strategy, status, created_at) VALUES ('26/002', 'test', 'PENDING', ?)",
            (now,),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                """
                INSERT INTO prediction_pools(run_id, pool_size, numbers_json, created_at)
                VALUES (?, 6, '[1,2,3,4,5]', ?)
                """,
                (cursor.lastrowid, now),
            )

    def test_storage_triggers_reject_invalid_runs_and_extra_picks(self) -> None:
        now = marksix.utc_now()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO prediction_runs(issue_no, strategy, status, created_at) VALUES ('26/001', 'test', 'DONE', ?)",
                (now,),
            )
        cursor = self.conn.execute(
            "INSERT INTO prediction_runs(issue_no, strategy, status, created_at) VALUES ('26/001', 'test', 'PENDING', ?)",
            (now,),
        )
        run_id = cursor.lastrowid
        self.conn.executemany(
            """
            INSERT INTO prediction_picks(run_id, pick_type, number, rank, score, reason)
            VALUES (?, 'MAIN', ?, ?, 0.0, 'test')
            """,
            [(run_id, number, rank) for rank, number in enumerate(range(1, 7), 1)],
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                """
                INSERT INTO prediction_picks(run_id, pick_type, number, rank, score, reason)
                VALUES (?, 'MAIN', 7, 7, 0.0, 'test')
                """,
                (run_id,),
            )
        self.conn.execute(
            """
            INSERT INTO prediction_picks(run_id, pick_type, number, rank, score, reason)
            VALUES (?, 'SPECIAL', 7, 1, 0.0, 'test')
            """,
            (run_id,),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                """
                INSERT INTO prediction_picks(run_id, pick_type, number, rank, score, reason)
                VALUES (?, 'SPECIAL', 8, 1, 0.0, 'test')
                """,
                (run_id,),
            )

    def test_legacy_database_migrates_to_current_schema(self) -> None:
        legacy_path = self.create_legacy_database()
        migrated = marksix.connect_db(legacy_path)
        try:
            marksix.init_db(migrated)
            self.assertEqual(migrated.execute("PRAGMA user_version").fetchone()[0], marksix.SCHEMA_VERSION)
            self.assertTrue(marksix._column_exists(migrated, "prediction_picks", "pick_type"))
            for column in ("special_hit", "hit_count_10", "hit_rate_10", "hit_count_14", "hit_rate_14", "hit_count_20", "hit_rate_20"):
                self.assertTrue(marksix._column_exists(migrated, "prediction_runs", column))
            self.assertEqual(marksix.validate_database_records(migrated), [])
        finally:
            migrated.close()

    def test_legacy_migration_preserves_incomplete_prediction_records(self) -> None:
        legacy_path = self.create_legacy_database(with_incomplete_run=True)
        migrated = marksix.connect_db(legacy_path)
        try:
            marksix.init_db(migrated)
            self.assertEqual(migrated.execute("PRAGMA user_version").fetchone()[0], marksix.SCHEMA_VERSION)
            issues = marksix.validate_database_records(migrated)
            self.assertTrue(any("expected 6 MAIN and 1 SPECIAL" in issue for issue in issues))
            self.assertTrue(any("expected candidate pools" in issue for issue in issues))
        finally:
            migrated.close()

    def test_migration_rejects_existing_foreign_key_violations(self) -> None:
        legacy_path = str(Path(self.temp_dir.name) / "orphan-legacy.db")
        legacy = marksix.connect_db(legacy_path)
        marksix.init_db(legacy)
        trigger_names = [
            row[0]
            for row in legacy.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
        ]
        for name in trigger_names:
            legacy.execute(f"DROP TRIGGER {name}")
        legacy.commit()
        legacy.execute("PRAGMA foreign_keys = OFF")
        legacy.execute(
            """
            INSERT INTO prediction_picks(run_id, pick_type, number, rank, score, reason)
            VALUES (999, 'MAIN', 1, 1, 0.0, 'orphan')
            """
        )
        legacy.execute("PRAGMA user_version = 0")
        legacy.commit()
        legacy.close()

        migrated = marksix.connect_db(legacy_path)
        try:
            with self.assertRaisesRegex(RuntimeError, "foreign key"):
                marksix.init_db(migrated)
            self.assertEqual(migrated.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(
                migrated.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger'").fetchone()[0],
                0,
            )
        finally:
            migrated.close()

    def test_failed_migration_rolls_back_schema_changes(self) -> None:
        legacy_path = str(Path(self.temp_dir.name) / "invalid-legacy.db")
        legacy = marksix.connect_db(legacy_path)
        marksix.init_db(legacy)
        trigger_names = [
            row[0]
            for row in legacy.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
        ]
        for name in trigger_names:
            legacy.execute(f"DROP TRIGGER {name}")
        now = marksix.utc_now()
        legacy.execute(
            """
            INSERT INTO draws(issue_no, draw_date, numbers_json, special_number, created_at, updated_at)
            VALUES ('26/001', '2026-01-01', '[1,2,3,4,5,5]', 6, ?, ?)
            """,
            (now, now),
        )
        legacy.execute("PRAGMA user_version = 0")
        legacy.commit()
        legacy.close()

        migrated = marksix.connect_db(legacy_path)
        try:
            with self.assertRaises(RuntimeError):
                marksix.init_db(migrated)
            self.assertEqual(migrated.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(
                migrated.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger'").fetchone()[0],
                0,
            )
            self.assertEqual(migrated.execute("SELECT COUNT(*) FROM draws").fetchone()[0], 1)
        finally:
            migrated.close()

    def test_backup_and_restore_round_trip(self) -> None:
        self.add_draws(1, 25)
        marksix.generate_predictions(self.conn)
        backup_path = str(Path(self.temp_dir.name) / "backup.db")
        with redirect_stdout(io.StringIO()):
            marksix.cmd_backup(SimpleNamespace(db=self.db_path, output=backup_path, force=False))
            self.add_draws(26, 1)
            with self.assertRaises(FileExistsError):
                marksix.cmd_restore(SimpleNamespace(db=self.db_path, input=backup_path, force=False))
            marksix.cmd_restore(SimpleNamespace(db=self.db_path, input=backup_path, force=True))

        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM draws").fetchone()[0], 25)
        backup = marksix.connect_db(backup_path)
        try:
            self.assertEqual(backup.execute("PRAGMA user_version").fetchone()[0], marksix.SCHEMA_VERSION)
            self.assertEqual(marksix.validate_database_records(backup), [])
        finally:
            backup.close()

    def test_restore_migrates_legacy_backup_and_removes_stale_sidecars(self) -> None:
        legacy_path = self.create_legacy_database(filename="legacy-backup.db")
        target_path = Path(self.temp_dir.name) / "restored.db"
        Path(str(target_path) + "-wal").write_bytes(b"stale")
        Path(str(target_path) + "-shm").write_bytes(b"stale")
        with redirect_stdout(io.StringIO()):
            marksix.cmd_restore(
                SimpleNamespace(db=str(target_path), input=legacy_path, force=False)
            )
        restored = marksix.connect_db(str(target_path))
        try:
            self.assertEqual(restored.execute("PRAGMA user_version").fetchone()[0], marksix.SCHEMA_VERSION)
            self.assertEqual(restored.execute("SELECT COUNT(*) FROM draws").fetchone()[0], 1)
            self.assertEqual(marksix.validate_database_records(restored), [])
        finally:
            restored.close()
        self.assertFalse(Path(str(target_path) + "-wal").exists())
        self.assertFalse(Path(str(target_path) + "-shm").exists())

    def test_restore_rejects_incomplete_legacy_records(self) -> None:
        legacy_path = self.create_legacy_database(
            filename="incomplete-legacy-backup.db", with_incomplete_run=True
        )
        target_path = Path(self.temp_dir.name) / "rejected-restore.db"
        with redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "record validation"):
                marksix.cmd_restore(
                    SimpleNamespace(db=str(target_path), input=legacy_path, force=False)
                )
        self.assertFalse(target_path.exists())

    def test_check_and_maintain_report_healthy_database(self) -> None:
        self.add_draws(1, 25)
        marksix.generate_predictions(self.conn)
        check_output = io.StringIO()
        with redirect_stdout(check_output):
            marksix.cmd_check(SimpleNamespace(db=self.db_path))
        self.assertIn('"schema_version": 2', check_output.getvalue())

        maintain_output = io.StringIO()
        with redirect_stdout(maintain_output):
            marksix.cmd_maintain(SimpleNamespace(db=self.db_path, vacuum=True))
        self.assertIn('"integrity_check"', maintain_output.getvalue())
        self.assertIn('"ok"', maintain_output.getvalue())

    def test_check_reports_outdated_schema_without_crashing(self) -> None:
        empty_path = str(Path(self.temp_dir.name) / "empty.db")
        sqlite3.connect(empty_path).close()
        output = io.StringIO()
        with redirect_stdout(output):
            with self.assertRaises(RuntimeError):
                marksix.cmd_check(SimpleNamespace(db=empty_path))
        self.assertIn("schema: missing", output.getvalue())

    def test_watch_rolls_back_failed_poll(self) -> None:
        args = SimpleNamespace(db=self.db_path, interval=1.0, once=False, max_polls=1)

        def fail_after_write(conn: sqlite3.Connection, _args: SimpleNamespace) -> bool:
            marksix.upsert_draw(conn, self.make_draw("26/001", "2026-01-01"), source="test")
            raise RuntimeError("boom")

        with patch.object(marksix, "sync_latest_once", side_effect=fail_after_write):
            with redirect_stdout(io.StringIO()):
                marksix.cmd_watch(args)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM draws").fetchone()[0], 0)

    def test_show_does_not_backfill_missing_special_picks(self) -> None:
        self.add_draws(1, 25)
        now = marksix.utc_now()
        cursor = self.conn.execute(
            "INSERT INTO prediction_runs(issue_no, strategy, status, created_at) VALUES ('26/026', 'test', 'PENDING', ?)",
            (now,),
        )
        self.conn.executemany(
            """
            INSERT INTO prediction_picks(run_id, pick_type, number, rank, score, reason)
            VALUES (?, 'MAIN', ?, ?, 0.0, 'test')
            """,
            [(cursor.lastrowid, number, rank) for rank, number in enumerate(range(1, 7), 1)],
        )
        self.conn.commit()
        with patch.object(marksix, "init_db", side_effect=AssertionError("show must not migrate current database")):
            with redirect_stdout(io.StringIO()):
                marksix.cmd_show(SimpleNamespace(db=self.db_path))
        count = self.conn.execute(
            "SELECT COUNT(*) FROM prediction_picks WHERE run_id = ? AND pick_type = 'SPECIAL'",
            (cursor.lastrowid,),
        ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_parser_supports_storage_commands(self) -> None:
        parser = marksix.build_parser()
        backup_args = parser.parse_args(["--db", "test.db", "backup", "--output", "backup.db"])
        restore_args = parser.parse_args(["restore", "--input", "backup.db", "--force"])
        check_args = parser.parse_args(["check"])
        maintain_args = parser.parse_args(["maintain", "--vacuum"])
        self.assertEqual(backup_args.func, marksix.cmd_backup)
        self.assertEqual(restore_args.func, marksix.cmd_restore)
        self.assertEqual(check_args.func, marksix.cmd_check)
        self.assertEqual(maintain_args.func, marksix.cmd_maintain)

    def test_display_issue_uses_full_year(self) -> None:
        self.assertEqual(marksix.display_issue("26/133"), "2026/133")
        self.assertEqual(marksix.display_issue("08/001"), "2008/001")
        self.assertEqual(marksix.display_issue("2026/133"), "2026/133")
        self.assertEqual(marksix.display_issue("--"), "--")
        self.assertEqual(marksix.display_issue(""), "")

    def test_cli_output_uses_full_year_for_issue(self) -> None:
        self.add_draws(1, 3)
        marksix.record_sync_state(self.conn, "test", "test-url", "26/003")
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            marksix.print_dashboard(self.conn)
        output = buffer.getvalue()
        self.assertIn("最新开奖: 2026/003", output)
        self.assertIn("最新期: 2026/003", output)

    def test_strategy_significance_compares_to_random_baseline(self) -> None:
        self.add_draws(1, 20)
        now = marksix.utc_now()
        for seq in range(1, 21):
            self.conn.execute(
                """
                INSERT INTO prediction_runs(
                    issue_no, strategy, status, hit_count, hit_rate,
                    hit_count_10, hit_rate_10, hit_count_14, hit_rate_14,
                    hit_count_20, hit_rate_20, special_hit, created_at, reviewed_at
                ) VALUES (?, 'hot_v1', 'REVIEWED', 2, ?, 1, ?, 1, ?, 1, ?, 0, ?, ?)
                """,
                (f"26/{seq:03d}", 2 / 6, 1 / 6, 1 / 6, 1 / 6, now, now),
            )
        self.conn.commit()
        sig = {str(s["strategy"]): s for s in marksix.strategy_significance(self.conn)}["hot_v1"]
        self.assertEqual(sig["count"], 20)
        self.assertAlmostEqual(float(sig["avg_hit"]), 2.0, places=6)
        self.assertAlmostEqual(float(sig["excess"]), 2.0 - marksix.RANDOM_MAIN_HITS, places=6)
        self.assertGreater(float(sig["z"]), 2.73)
        self.assertEqual(sig["verdict"], "显著优于随机")

    def test_review_page_shows_random_baseline(self) -> None:
        self.add_draws(1, 20)
        now = marksix.utc_now()
        for seq in range(1, 21):
            hit = 1 if seq <= 15 else 0
            self.conn.execute(
                """
                INSERT INTO prediction_runs(
                    issue_no, strategy, status, hit_count, hit_rate,
                    hit_count_10, hit_rate_10, hit_count_14, hit_rate_14,
                    hit_count_20, hit_rate_20, special_hit, created_at, reviewed_at
                ) VALUES (?, 'hot_v1', 'REVIEWED', ?, ?, 1, ?, 1, ?, 1, ?, 0, ?, ?)
                """,
                (f"26/{seq:03d}", hit, hit / 6, 1 / 6, 1 / 6, 1 / 6, now, now),
            )
        self.conn.commit()
        html = web_app.render_review(self.db_path)
        self.assertIn("随机基准与显著性检验", html)
        self.assertIn("12.24%", html)
        self.assertIn("z 值", html)
        self.assertIn("与随机无异", html)


if __name__ == "__main__":
    unittest.main()
