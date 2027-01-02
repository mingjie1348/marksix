"""Phase 3: analyze_*.py public-API migration and JSON output snapshots."""
from __future__ import annotations

import hashlib
import json
import random
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from marksix import domain, queries, services  # noqa: E402

FIXTURE_DRAWS = 200
SEED = 20260102

CASES = {
    "analyze_cold": ["--warmup", "80", "--train", "140"],
    "analyze_hot": ["--warmup", "80", "--train", "140"],
    "analyze_momentum": ["--warmup", "80", "--train", "140"],
    "analyze_features": [],
    "analyze_meta": ["--warmup", "80", "--train", "140"],
    "analyze_ensemble": ["--train", "80:140", "--oos", "140:200"],
    "analyze_vote": ["--train", "80:140", "--oos", "140:200"],
    "analyze_adaptive": ["--warmup", "80", "--train", "140"],
    "analyze_coherence": ["--warmup", "80", "--train", "140"],
}

# sha256 of the normalized JSON payload (sort_keys, compact separators) recorded
# from this fixture before the Phase 3 script refactor.
EXPECTED_HASHES = {
    "analyze_adaptive": "0ab4b8147c368cb8c64d4a8531ffdc8879da94c11941a2ec04e30c48bfca856e",
    "analyze_coherence": "0ab4b8147c368cb8c64d4a8531ffdc8879da94c11941a2ec04e30c48bfca856e",
    "analyze_cold": "3fc420cc7d84998b527abcf7d6ff6443e1dcee1cf98424b309a72697f846b9de",
    "analyze_ensemble": "44f72aedd4313c69073f14e5dc72cd6ce8035f1ce2b4af6de15956b9608203a4",
    "analyze_features": "30df1df3312396167c113e928f5c6c7320940ed0ca2cdd7ae3b5330fbd067ff6",
    "analyze_hot": "bb7877d56de08ea750d3b72c07ae2765bb4af7ee0ca9a99f22a056558d17a8af",
    "analyze_meta": "88b3dc5444dadbf350b18d97b10d2f1a8f734fc03539f7b53a4ca6fa02cdda46",
    "analyze_momentum": "dfab9b76865fc97e4b565ac74eb53962b4ccb676f33d8d4cf7feccb1fec170ec",
    "analyze_vote": "a6ff9442e0f191539a5ec92fec8a91d043eaa47dd98574f9c3c4a87e71f29b30",
}


def _fixture_records(count: int = FIXTURE_DRAWS):
    rng = random.Random(SEED)
    records = []
    for seq in range(1, count + 1):
        numbers = sorted(rng.sample(range(1, 50), 6))
        special = rng.choice([n for n in range(1, 50) if n not in numbers])
        records.append(
            domain.DrawRecord(
                issue_no=f"26/{seq:03d}",
                draw_date=(date(2026, 1, 1) + timedelta(days=seq - 1)).isoformat(),
                numbers=numbers,
                special_number=special,
            )
        )
    return records


def _normalized_sha(payload) -> str:
    blob = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


class AnalysisScriptSnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.db_path = str(tmp / "parquet")
        cls.out_dir = tmp / "out"
        cls.out_dir.mkdir()
        conn = queries.connect_db(cls.db_path)
        try:
            queries.init_db(conn)
            services.sync_from_records(conn, _fixture_records(), source="fixture")
            services.run_historical_backtest(conn, rebuild=True, progress_every=0)
        finally:
            conn.close()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def _run_script(self, name: str):
        out = self.out_dir / f"{name}.json"
        if out.exists():
            out.unlink()
        proc = subprocess.run(
            [sys.executable, str(ROOT / f"{name}.py"), "--db", self.db_path, "--json", str(out), *CASES[name]],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, msg=f"{name} failed:\n{proc.stderr[-800:]}")
        self.assertTrue(out.is_file(), f"{name} did not write {out}")
        return json.loads(out.read_text(encoding="utf-8"))

    def test_json_snapshots_are_stable(self) -> None:
        for name in CASES:
            with self.subTest(script=name):
                payload = self._run_script(name)
                digest = _normalized_sha(payload)
                self.assertEqual(
                    digest,
                    EXPECTED_HASHES[name],
                    msg=f"{name} JSON snapshot changed: {json.dumps(payload, ensure_ascii=False)[:600]}",
                )

    def test_scripts_use_public_api_only(self) -> None:
        private_helps = []
        for path in sorted(ROOT.glob("analyze_*.py")):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("marksix_local", text, f"{path.name} still imports the legacy monolith")
            for index, line in enumerate(text.splitlines(), 1):
                if "ma._" in line or "m._" in line:
                    private_helps.append(f"{path.name}:{index}: {line.strip()}")
        self.assertEqual(private_helps, [])
        import marksix.analysis as analysis

        for symbol in (
            "pick_top_six",
            "compute_feature_maps",
            "percentile_rank_map",
            "combine_adaptive_weights",
            "vote_score_by_rule",
            "draws_ordered_asc",
        ):
            self.assertTrue(callable(getattr(analysis, symbol)), symbol)


if __name__ == "__main__":
    unittest.main()
