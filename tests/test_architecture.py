"""Architecture safety-net tests (Phase 0).

These tests pin the deterministic outputs of the prediction/backtest pipeline
before refactoring, and assert the deployment artifacts ship the static assets
the web app needs at runtime.
"""
from __future__ import annotations

import ast
import hashlib
import json
import random
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import marksix_local as marksix
import web_app

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DRAWS = 125


def _fixture_draws(count: int = FIXTURE_DRAWS):
    records = []
    for seq in range(1, count + 1):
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
    return records


def _sha(payload) -> str:
    blob = json.dumps(payload, ensure_ascii=False, default=str, sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()


class GoldenPipelineRegressionTests(unittest.TestCase):
    """Values recorded from main@d9b16af before the architecture refactor."""

    EXPECTED_PREDICTION = {
        "issue": "26/126",
        "picks_sha256": "ee3d6654e96f46a59100fd3157389d318d5078a4fb487c45dbe001d9e6471a52",
        "pools_sha256": "f34b33692ee47ae8bc656d22ad4f0f98ce680ab5a3e819e3ecccfcd17878f4ea",
        "picks_count": 56,
    }
    EXPECTED_BACKTEST = {
        "issues": 105,
        "runs": 840,
        "rows_sha256": "ebdb21b44b0c3d60fc7e435e19e0a52b18568d97a0e1054964de800e088de1d7",
        "picks_sha256": "16a73c5cc6028b320ee3b572528fbae643812efe31721915e325c3a4c7685905",
        "pools_sha256": "dc7b7ac0da33d26d825f73e7db637b7f4b374667e0e5b6a2f90af15dc1081192",
        "rows_count": 840,
        "picks_count": 5880,
        "pools_count": 3360,
    }

    def test_prediction_and_backtest_outputs_are_stable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "parquet")
            conn = marksix.connect_db(db_path)
            marksix.init_db(conn)
            marksix.sync_from_records(conn, _fixture_draws(), source="fixture")
            target = marksix.generate_predictions(conn)
            self.assertEqual(target, self.EXPECTED_PREDICTION["issue"])
            runs = conn.execute(
                "SELECT strategy,status FROM prediction_runs WHERE issue_no=? ORDER BY 1", (target,)
            ).fetchall()
            picks = conn.execute(
                "SELECT r.strategy,p.pick_type,p.number,p.rank,ROUND(p.score,9),p.reason "
                "FROM prediction_picks p JOIN prediction_runs r ON r.id=p.run_id "
                "WHERE r.issue_no=? ORDER BY 1,2,4,3",
                (target,),
            ).fetchall()
            pools = conn.execute(
                "SELECT r.strategy,pl.pool_size,pl.numbers_json FROM prediction_pools pl "
                "JOIN prediction_runs r ON r.id=pl.run_id WHERE r.issue_no=? ORDER BY 1,2",
                (target,),
            ).fetchall()
            self.assertEqual(len(runs), 8)
            self.assertEqual(_sha([tuple(r) for r in picks]), self.EXPECTED_PREDICTION["picks_sha256"])
            self.assertEqual(_sha([tuple(r) for r in pools]), self.EXPECTED_PREDICTION["pools_sha256"])
            self.assertEqual(len(picks), self.EXPECTED_PREDICTION["picks_count"])

            issues, runs_processed = marksix.run_historical_backtest(
                conn, rebuild=True, progress_every=0
            )
            rows = conn.execute(
                "SELECT issue_no,strategy,hit_count,hit_rate,hit_count_10,hit_rate_10,"
                "hit_count_14,hit_rate_14,hit_count_20,hit_rate_20,special_hit "
                "FROM prediction_runs WHERE status='REVIEWED' ORDER BY 1,2"
            ).fetchall()
            bt_picks = conn.execute(
                "SELECT r.issue_no,r.strategy,p.pick_type,p.number,p.rank,ROUND(p.score,9),p.reason "
                "FROM prediction_picks p JOIN prediction_runs r ON r.id=p.run_id "
                "WHERE r.status='REVIEWED' ORDER BY 1,2,3,4,5"
            ).fetchall()
            bt_pools = conn.execute(
                "SELECT r.issue_no,r.strategy,pl.pool_size,pl.numbers_json FROM prediction_pools pl "
                "JOIN prediction_runs r ON r.id=pl.run_id WHERE r.status='REVIEWED' ORDER BY 1,2,3"
            ).fetchall()
            conn.close()

        self.assertEqual(issues, self.EXPECTED_BACKTEST["issues"])
        self.assertEqual(runs_processed, self.EXPECTED_BACKTEST["runs"])
        self.assertEqual(_sha([tuple(r) for r in rows]), self.EXPECTED_BACKTEST["rows_sha256"])
        self.assertEqual(_sha([tuple(r) for r in bt_picks]), self.EXPECTED_BACKTEST["picks_sha256"])
        self.assertEqual(_sha([tuple(r) for r in bt_pools]), self.EXPECTED_BACKTEST["pools_sha256"])
        self.assertEqual(len(rows), self.EXPECTED_BACKTEST["rows_count"])
        self.assertEqual(len(bt_picks), self.EXPECTED_BACKTEST["picks_count"])
        self.assertEqual(len(bt_pools), self.EXPECTED_BACKTEST["pools_count"])


class StorageConcurrencyTests(unittest.TestCase):
    """P0: stale snapshots must not clobber committed writes."""

    def test_two_connections_do_not_lose_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "parquet")
            conn_a = marksix.connect_db(db_path)
            conn_b = marksix.connect_db(db_path)
            marksix.set_model_state(conn_a, "race_a", "1")
            conn_a.commit()
            # conn_b was opened before conn_a committed and still holds the old
            # snapshot; its first write must reload the newest snapshot first.
            marksix.set_model_state(conn_b, "race_b", "2")
            conn_b.commit()
            conn_a.close()
            conn_b.close()
            fresh = marksix.connect_db(db_path)
            self.assertEqual(marksix.get_model_state(fresh, "race_a"), "1")
            self.assertEqual(marksix.get_model_state(fresh, "race_b"), "2")
            self.assertEqual(fresh.db_revision, 2)
            fresh.close()

    def test_batch_rolls_back_all_writes_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "parquet")
            conn = marksix.connect_db(db_path)
            marksix.set_model_state(conn, "before", "1")
            conn.commit()
            with self.assertRaises(RuntimeError):
                with conn.batch():
                    marksix.set_model_state(conn, "temp", "2")
                    marksix.record_sync_state(conn, "test", "url", "26/001")
                    raise RuntimeError("boom")
            fresh = marksix.connect_db(db_path)
            self.assertEqual(marksix.get_model_state(fresh, "before"), "1")
            self.assertIsNone(marksix.get_model_state(fresh, "temp"))
            self.assertEqual(fresh.db_revision, 1)
            fresh.close()
            conn.close()

    def test_commit_publishes_immutable_version_and_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "parquet")
            conn = marksix.connect_db(db_path)
            marksix.set_model_state(conn, "probe", "1")
            conn.commit()
            conn.close()
            root = Path(db_path)
            manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["revision"], 1)
            version_path = root / manifest["tables"]["model_state"]["path"]
            self.assertTrue(version_path.is_file())
            self.assertIn("versions", version_path.parts)
            self.assertTrue((root / "model_state.parquet").is_file())
            # A later commit must not mutate the already published snapshot file.
            before = version_path.read_bytes()
            conn = marksix.connect_db(db_path)
            marksix.set_model_state(conn, "probe", "2")
            conn.commit()
            conn.close()
            self.assertEqual(version_path.read_bytes(), before)


class DeploymentArtifactTests(unittest.TestCase):
    def test_dockerfile_ships_runtime_static_assets(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        copy_lines = [line for line in dockerfile.splitlines() if line.startswith("COPY ")]
        joined = " ".join(copy_lines)
        self.assertIn("assessment.html", joined)
        self.assertIn("design_tokens.css", joined)

    def test_compose_web_is_single_writer_readonly_until_locking(self) -> None:
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        web_block = compose.split("  web:", 1)[1].split("\n  watch:", 1)[0]
        self.assertIn("--no-auto-sync", web_block)
        self.assertIn("--no-freshness-monitor", web_block)
        watch_block = compose.split("  watch:", 1)[1]
        self.assertIn("watch", watch_block)

    def test_assessment_page_and_tokens_are_available(self) -> None:
        self.assertTrue((ROOT / "assessment.html").is_file())
        self.assertTrue((ROOT / "design_tokens.css").is_file())
        html = web_app.render_assessment()
        self.assertGreater(len(html), 1000)
        self.assertIn("__DESIGN_TOKENS_CSS__", web_app.ASSESSMENT_TEMPLATE.read_text(encoding="utf-8"))
        self.assertIn("--", web_app._DESIGN_TOKENS_CSS)


class _ImportCollector(ast.NodeVisitor):
    """Collect module names referenced by import statements and importlib calls."""

    def __init__(self) -> None:
        self.modules: set[str] = set()

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.modules.add(alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module:
            self.modules.add(node.module)
            if node.module == "marksix":
                for alias in node.names:
                    self.modules.add(f"marksix.{alias.name}")

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        name = None
        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr
        if name in {"__import__", "import_module"} and node.args:
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                self.modules.add(arg.value)
        self.generic_visit(node)


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    collector = _ImportCollector()
    collector.visit(tree)
    return collector.modules


def _internal_deps(module_name: str) -> set[str]:
    path = ROOT / "marksix" / f"{module_name}.py"
    deps = set()
    for mod in _imported_modules(path):
        if mod.startswith("marksix."):
            deps.add(mod.split(".", 2)[1])
    return deps


class LayeringTests(unittest.TestCase):
    """Phase 2: the package must stay acyclic and the web app must not touch the monolith."""

    PACKAGE_MODULES = (
        "constants",
        "domain",
        "queries",
        "sources",
        "strategies",
        "diagnostics",
        "services",
        "cli",
    )
    ALLOWED = {
        "constants": set(),
        "domain": {"constants"},
        "queries": {"constants", "domain"},
        "sources": {"constants", "domain"},
        "strategies": {"constants", "domain", "queries"},
        "diagnostics": {"constants", "strategies"},
        "services": {"constants", "domain", "queries", "sources", "strategies", "diagnostics"},
        "cli": set(PACKAGE_MODULES) - {"cli"},
    }

    def test_package_modules_exist_and_only_depend_downwards(self) -> None:
        for name in self.PACKAGE_MODULES:
            self.assertTrue((ROOT / "marksix" / f"{name}.py").is_file(), name)
            deps = _internal_deps(name)
            self.assertFalse(deps - self.ALLOWED[name], f"{name} imports unexpected {deps - self.ALLOWED[name]}")
            self.assertNotIn("marksix_local", deps)
            self.assertNotIn("web_app", deps)

    def test_web_app_uses_layered_api_not_legacy_monolith(self) -> None:
        modules = _imported_modules(ROOT / "web_app.py")
        self.assertNotIn("marksix_local", modules)
        self.assertFalse(any(m.startswith("marksix_local") for m in modules))
        self.assertIn("marksix.services", modules)
        self.assertIn("marksix.queries", modules)
        self.assertNotIn("marksix.cli", modules)

    def test_facade_still_forwards_attribute_patches_to_owner_module(self) -> None:
        from unittest import mock

        from marksix import services
        import marksix_local as legacy

        original = services.sync_latest_once
        sentinel = lambda *a, **k: None  # noqa: E731
        with mock.patch.object(legacy, "sync_latest_once", sentinel):
            self.assertIs(services.sync_latest_once, sentinel)
            self.assertIs(legacy.sync_latest_once, sentinel)
        self.assertIs(services.sync_latest_once, original)
        self.assertIs(legacy.sync_latest_once, original)

    def test_web_app_exposes_background_sync_worker_factory(self) -> None:
        config = web_app.AppConfig(db_path=":memory:")
        self.assertTrue(config.background_sync)
        self.assertTrue(hasattr(web_app, "create_app"))
        self.assertTrue(hasattr(web_app, "SyncWorker"))


class PickAlgorithmTests(unittest.TestCase):
    """Phase 3+: exact acceleration of constrained picks and mining outcomes."""

    def test_legacy_replacement_matches_bruteforce_scan(self) -> None:
        from marksix import strategies

        def oracle(top6, alternatives, score_by_num):
            slots = sorted(
                range(6), key=lambda idx: (score_by_num[top6[idx]], top6[idx])
            )
            for slot in slots:
                for alt in alternatives:
                    candidate = list(top6)
                    candidate[slot] = alt
                    if strategies._satisfies_constraints(candidate):
                        return {slot: alt}
            for a_pos in range(len(slots)):
                for b_pos in range(a_pos + 1, len(slots)):
                    i, j = slots[a_pos], slots[b_pos]
                    for alt_a in alternatives:
                        for alt_b in alternatives:
                            if alt_a == alt_b:
                                continue
                            candidate = list(top6)
                            candidate[i] = alt_a
                            candidate[j] = alt_b
                            if strategies._satisfies_constraints(candidate):
                                return {i: alt_a, j: alt_b}
            return None

        rnd = random.Random(20270102)
        cases = []
        # Small number pools keep the brute-force oracle fast while still
        # covering single-, double- and impossible-replacement cases.
        for _ in range(60):
            size = rnd.randint(11, 18)
            keys = rnd.sample(range(1, 50), size)
            snd = rnd.choice(["uniform", "high", "low", "ties", "odd"])
            if snd == "uniform":
                scores = {n: rnd.random() for n in keys}
            elif snd == "high":
                scores = {n: n / 50.0 + rnd.random() * 0.01 for n in keys}
            elif snd == "low":
                scores = {n: 1.0 - n / 50.0 + rnd.random() * 0.01 for n in keys}
            elif snd == "ties":
                scores = {n: float(rnd.choice([0, 1, 2])) for n in keys}
            else:
                scores = {
                    n: (10.0 if n & 1 else 0.0) + rnd.random() * 0.001 for n in keys
                }
            cases.append(scores)
        # A few full 1..49 maps with extreme sums exercise the widest scans.
        for bias in (1.0, -1.0, 0.0, 3.0):
            cases.append(
                {
                    n: bias * n + rnd.random() * 0.001 if bias else rnd.random()
                    for n in range(1, 50)
                }
            )
        for scores in cases:
            ranked = sorted(scores, key=lambda n: (-scores[n], n))
            top6 = ranked[:6]
            alternatives = ranked[6:]
            expected = oracle(top6, alternatives, scores)
            got = strategies._find_legacy_replacement(top6, alternatives, scores)
            self.assertEqual(got, expected, msg=f"scores={scores} top6={top6}")

    def test_two_tier_mining_uses_fast_path_and_exact_fallback(self) -> None:
        from unittest import mock

        from marksix import strategies

        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "parquet")
            conn = marksix.connect_db(db_path)
            marksix.init_db(conn)
            marksix.sync_from_records(conn, _fixture_draws(130), source="fixture")
            rows = marksix._draws_ordered_asc(conn)
            conn.close()
        candidates = marksix._candidate_mined_configs()[:12]
        with mock.patch.object(
            strategies, "_mining_outcome", wraps=strategies._mining_outcome
        ) as spy:
            duckdb_scores = strategies._duckdb_candidate_scores(rows, candidates, 20, 100)
        python_scores = strategies._python_candidate_scores(rows, candidates, 20, 100)
        total_pairs = 100 * len(candidates)
        # Some pairs take the SQL fast path, boundary pairs still invoke the
        # exact Python reference.
        self.assertGreater(spy.call_count, 0)
        self.assertLess(spy.call_count, total_pairs)
        for duck, py in zip(duckdb_scores, python_scores):
            self.assertAlmostEqual(duck, py, places=12)


if __name__ == "__main__":
    unittest.main()
