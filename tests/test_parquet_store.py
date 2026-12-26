from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from datetime import date, timedelta
from pathlib import Path

import marksix_local as marksix
import parquet_db
import parquet_store


def _record(seq: int) -> marksix.DrawRecord:
    numbers = [((seq * 3 + index * 7) % 49) + 1 for index in range(6)]
    special = (numbers[0] % 49) + 1
    while special in numbers:
        special = special % 49 + 1
    return marksix.DrawRecord(
        issue_no=f"26/{seq:03d}",
        draw_date=(date(2026, 1, 1) + timedelta(days=seq - 1)).isoformat(),
        numbers=numbers,
        special_number=special,
    )


def _build_parquet_database(data_dir: Path) -> None:
    conn = marksix.connect_db(str(data_dir))
    try:
        marksix.init_db(conn)
        marksix.sync_from_records(conn, [_record(seq) for seq in range(1, 27)], source="test")
        self_target = marksix.generate_predictions(conn)  # predicts 26/027
        assert self_target == "26/027"
        marksix.record_sync_state(conn, "test", "https://example.invalid", "26/026")
        report = marksix.assess_freshness(
            conn, now=marksix.datetime(2026, 1, 27, tzinfo=marksix.timezone.utc)
        )
        marksix.record_freshness_state(conn, report)
        conn.commit()
    finally:
        conn.close()


def _build_legacy_sqlite(path: Path, *, drop_special: bool = False) -> None:
    """Create a minimal complete legacy SQLite database for import tests."""
    legacy = sqlite3.connect(path)
    legacy.executescript(
        """
        CREATE TABLE draws (
            issue_no TEXT PRIMARY KEY, draw_date TEXT NOT NULL, numbers_json TEXT NOT NULL,
            special_number INTEGER NOT NULL, source TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE prediction_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, issue_no TEXT NOT NULL, strategy TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING', hit_count INTEGER, hit_rate REAL,
            hit_count_10 INTEGER, hit_rate_10 REAL, hit_count_14 INTEGER, hit_rate_14 REAL,
            hit_count_20 INTEGER, hit_rate_20 REAL, special_hit INTEGER,
            created_at TEXT NOT NULL, reviewed_at TEXT, UNIQUE(issue_no, strategy)
        );
        CREATE TABLE prediction_picks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL, pick_type TEXT NOT NULL DEFAULT 'MAIN',
            number INTEGER NOT NULL, rank INTEGER NOT NULL, score REAL NOT NULL, reason TEXT NOT NULL,
            UNIQUE(run_id, number)
        );
        CREATE TABLE prediction_pools (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL, pool_size INTEGER NOT NULL,
            numbers_json TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(run_id, pool_size)
        );
        CREATE TABLE model_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
        """
    )
    now = "2026-01-27T00:00:00.000000+00:00"
    legacy.execute(
        "INSERT INTO draws VALUES ('26/001','2026-01-01','[1,2,3,4,5,6]',7,'test',?,?)",
        (now, now),
    )
    cur = legacy.execute(
        """
        INSERT INTO prediction_runs(
            issue_no, strategy, status, hit_count, hit_rate,
            hit_count_10, hit_rate_10, hit_count_14, hit_rate_14,
            hit_count_20, hit_rate_20, special_hit, created_at, reviewed_at
        ) VALUES ('26/001','hot_v1','REVIEWED',1,?,2,?,3,?,4,?,0,?,?)
        """,
        (1 / 6, 2 / 6, 3 / 6, 4 / 6, now, now),
    )
    run_id = cur.lastrowid
    picks = [(run_id, "MAIN", number, rank, 1.0, "legacy") for rank, number in enumerate(range(1, 7), 1)]
    if not drop_special:
        picks.append((run_id, "SPECIAL", 7, 1, 1.0, "legacy"))
    legacy.executemany(
        "INSERT INTO prediction_picks(run_id, pick_type, number, rank, score, reason) VALUES (?,?,?,?,?,?)",
        picks,
    )
    for size in (6, 10, 14, 20):
        legacy.execute(
            "INSERT INTO prediction_pools(run_id, pool_size, numbers_json, created_at) VALUES (?,?,?,?)",
            (run_id, size, json.dumps(list(range(1, size + 1))), now),
        )
    legacy.execute("INSERT INTO model_state VALUES ('last_sync_issue','26/001',?)", (now,))
    legacy.commit()
    legacy.close()


class ParquetWriteLayerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.data_dir = self.root / "data"
        _build_parquet_database(self.data_dir)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_snapshot_layout_counts_and_read_only_layer(self) -> None:
        manifest = parquet_store.read_manifest(self.data_dir)
        self.assertEqual(manifest["format"], parquet_store.SNAPSHOT_FORMAT)
        self.assertEqual(manifest["schema_version"], 2)
        self.assertEqual(manifest["counts"]["draws"], 26)
        self.assertEqual(manifest["counts"]["prediction_runs"], 8)
        self.assertEqual(manifest["counts"]["prediction_picks"], 8 * 7)
        self.assertEqual(manifest["counts"]["prediction_pools"], 8 * 4)
        for rel in manifest["files"].values():
            self.assertTrue((self.data_dir / rel).is_file(), rel)
        self.assertLess(sum(manifest["bytes"].values()), 400 * 1024)

        with parquet_store.ParquetStore(self.data_dir) as store:
            self.assertEqual(store.version, manifest["version"])
            row = store.execute(
                "SELECT issue_no, numbers_json FROM draws WHERE issue_no = ?", ("26/026",)
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "26/026")
            self.assertEqual(row["issue_no"], "26/026")
            self.assertEqual(dict(row)["issue_no"], "26/026")
            self.assertEqual(tuple(row)[0], "26/026")
            self.assertEqual(json.loads(row["numbers_json"]), _record(26).numbers)
            for sql in (
                "INSERT INTO draws(issue_no) VALUES ('x')",
                "UPDATE draws SET source='x'",
                "DELETE FROM draws",
                "CREATE TABLE evil AS SELECT 1",
                "DROP TABLE draws",
            ):
                with self.assertRaises(ValueError, msg=sql):
                    store.execute(sql)

    def test_each_commit_publishes_new_version_and_prunes_old(self) -> None:
        first_version = parquet_store.read_manifest(self.data_dir)["version"]
        conn = parquet_db.ParquetDatabase(self.data_dir, keep_versions=2)
        try:
            marksix.upsert_draw(conn, _record(27), source="test")
            conn.commit()
            second_version = conn.version
            self.assertNotEqual(first_version, second_version)
            self.assertTrue((self.data_dir / "versions" / first_version).is_dir())
            marksix.upsert_draw(conn, _record(28), source="test")
            conn.commit()
            third_version = conn.version
        finally:
            conn.close()
        manifest = parquet_store.read_manifest(self.data_dir)
        self.assertEqual(manifest["version"], third_version)
        self.assertEqual(manifest["counts"]["draws"], 28)
        versions = sorted(p.name for p in (self.data_dir / "versions").iterdir() if not p.name.startswith("."))
        self.assertEqual(versions, sorted([second_version, third_version]))
        self.assertFalse((self.data_dir / "versions" / first_version).exists())

        fresh = parquet_db.ParquetDatabase(self.data_dir)
        try:
            self.assertEqual(int(fresh.execute("SELECT COUNT(*) FROM draws").fetchone()[0]), 28)
        finally:
            fresh.close()

    def test_stale_writer_gets_version_conflict(self) -> None:
        writer_a = parquet_db.ParquetDatabase(self.data_dir)
        writer_b = parquet_db.ParquetDatabase(self.data_dir)
        try:
            marksix.upsert_draw(writer_a, _record(27), source="a")
            writer_a.commit()
            marksix.upsert_draw(writer_b, _record(28), source="b")
            with self.assertRaises(parquet_db.ParquetVersionConflictError):
                writer_b.commit()
        finally:
            writer_a.close()
            writer_b.close()
        fresh = parquet_db.ParquetDatabase(self.data_dir)
        try:
            issues = [row["issue_no"] for row in fresh.execute("SELECT issue_no FROM draws ORDER BY issue_no").fetchall()]
            self.assertIn("26/027", issues)
            self.assertNotIn("26/028", issues)
        finally:
            fresh.close()

    def test_audit_rejects_invalid_state_without_publishing(self) -> None:
        before = parquet_store.read_manifest(self.data_dir)["version"]
        conn = parquet_db.ParquetDatabase(self.data_dir)
        try:
            now = marksix.utc_now()
            conn.execute(
                """
                INSERT INTO draws(issue_no, draw_date, numbers_json, special_number, created_at, updated_at)
                VALUES ('26/028', '2026-02-30', '[1,2,3,4,5,6]', 7, ?, ?)
                """,
                (now, now),
            )
            with self.assertRaises(parquet_db.ParquetAuditError) as ctx:
                conn.commit()
            self.assertIn("invalid issue/date/numbers", str(ctx.exception))
            self.assertEqual(int(conn.execute("SELECT COUNT(*) FROM draws").fetchone()[0]), 26)
        finally:
            conn.close()
        self.assertEqual(parquet_store.read_manifest(self.data_dir)["version"], before)

    def test_backup_and_restore_publish_new_version(self) -> None:
        backup = self.root / "backup.zip"
        with redirect_stdout(io.StringIO()):
            parquet_store.backup_snapshot(self.data_dir, backup)
        self.assertTrue(zipfile.is_zipfile(backup))
        with zipfile.ZipFile(backup) as zf:
            self.assertIn("current.json", zf.namelist())

        conn = parquet_db.ParquetDatabase(self.data_dir)
        try:
            marksix.upsert_draw(conn, _record(27), source="test")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(parquet_store.read_manifest(self.data_dir)["counts"]["draws"], 27)

        with self.assertRaises(FileExistsError):
            parquet_store.restore_snapshot(backup, self.data_dir, force=False)
        manifest = parquet_store.restore_snapshot(backup, self.data_dir, force=True)
        self.assertTrue(manifest["version"].startswith("restore-"))
        self.assertEqual(manifest["counts"]["draws"], 26)
        fresh = parquet_db.ParquetDatabase(self.data_dir)
        try:
            self.assertEqual(int(fresh.execute("SELECT COUNT(*) FROM draws").fetchone()[0]), 26)
            self.assertEqual(parquet_db.audit_legacy_tables(fresh, strict=True), [])
        finally:
            fresh.close()

    def test_restore_rejects_broken_archive_without_switching(self) -> None:
        before = parquet_store.read_manifest(self.data_dir)["version"]
        broken = self.root / "broken.zip"
        with zipfile.ZipFile(broken, "w") as zf:
            zf.writestr("current.json", json.dumps({"format": parquet_store.SNAPSHOT_FORMAT, "files": {"draws": "x"}}))
        with self.assertRaises(ValueError):
            parquet_store.restore_snapshot(broken, self.data_dir, force=True)
        self.assertEqual(parquet_store.read_manifest(self.data_dir)["version"], before)

        not_zip = self.root / "not-a-backup.bin"
        not_zip.write_bytes(b"garbage")
        with self.assertRaises(ValueError):
            parquet_store.restore_snapshot(not_zip, self.data_dir, force=True)

    def test_export_from_legacy_sqlite_and_restore_import(self) -> None:
        legacy_path = self.root / "legacy.db"
        _build_legacy_sqlite(legacy_path)
        imported_dir = self.root / "imported"
        manifest = parquet_store.export_parquet_from_sqlite(legacy_path, imported_dir, version="legacy-v1")
        self.assertEqual(manifest["counts"]["draws"], 1)
        self.assertEqual(manifest["counts"]["prediction_runs"], 1)
        self.assertEqual(manifest["counts"]["prediction_picks"], 7)
        self.assertEqual(manifest["counts"]["prediction_pools"], 4)
        with parquet_store.ParquetStore(imported_dir) as store:
            self.assertEqual(int(store.execute("SELECT COUNT(*) FROM draws").fetchone()[0]), 1)

        restored_dir = self.root / "restored-from-sqlite"
        with redirect_stdout(io.StringIO()):
            parquet_store.restore_snapshot(legacy_path, restored_dir)
        conn = parquet_db.ParquetDatabase(restored_dir)
        try:
            self.assertEqual(int(conn.execute("SELECT COUNT(*) FROM prediction_runs").fetchone()[0]), 1)
            self.assertEqual(parquet_db.audit_legacy_tables(conn, strict=True), [])
        finally:
            conn.close()

    def test_export_rejects_incomplete_sqlite_without_publishing(self) -> None:
        legacy_path = self.root / "incomplete.db"
        _build_legacy_sqlite(legacy_path, drop_special=True)
        target = self.root / "broken-export"
        with self.assertRaises(RuntimeError) as ctx:
            parquet_store.export_parquet_from_sqlite(legacy_path, target, version="broken")
        self.assertIn("audit failed", str(ctx.exception))
        self.assertFalse((target / "current.json").exists())
        versions_dir = target / "versions"
        self.assertFalse(versions_dir.exists() and any(versions_dir.iterdir()))

    def test_cli_info_and_query(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            rc = parquet_store.main(["info", "--data-dir", str(self.data_dir)])
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["counts"]["draws"], 26)

        out = io.StringIO()
        with redirect_stdout(out):
            rc = parquet_store.main(
                [
                    "query",
                    "--data-dir",
                    str(self.data_dir),
                    "--sql",
                    "SELECT COUNT(*) AS n, MAX(issue_no) AS latest FROM draws",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue()), [{"n": 26, "latest": "26/026"}])


if __name__ == "__main__":
    unittest.main()
