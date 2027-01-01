"""SDK contract sockets and native packaging remain portable across runner setups."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_ci_checks import AW, GateFixture


class SdkContractTests(unittest.TestCase):
    def test_semantic_socket_uses_short_private_state_under_long_tmpdir(self) -> None:
        tests = AW / "sdk/tests"
        spec = importlib.util.spec_from_file_location(
            "semantic_contract", tests / "semantic_contract.py"
        )
        semantic = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", [str(tests), *sys.path]):
            spec.loader.exec_module(semantic)
        with tempfile.TemporaryDirectory(prefix="aw-semantic-path-", dir="/tmp") as directory:
            root = Path(directory) / ("long-runner-directory-" * 6)
            root.mkdir()
            seen = []

            def case(binary, command, output, environment, mode, state):
                state.mkdir(mode=0o700)
                self.assertGreater(len(str(output)), 108)
                with socket.socket(socket.AF_UNIX) as server:
                    server.bind(str(state / "aw.sock"))
                seen.append(mode)

            with patch.object(semantic, "run_case", side_effect=case), patch.dict(
                "os.environ", {"TMPDIR": str(root)}
            ):
                semantic.run("aw", [], root, {})
            self.assertEqual(seen, ["block", "report", "empty"])

    def test_native_package_profiles_seed_pip_and_build_backend(self) -> None:
        manifest = json.loads((AW / "tests/native-matrix.json").read_text())
        tools = {"pip==24.0", "setuptools==68.1.2", "wheel==0.42.0"}
        for agent in ("qwenpaw", "sdk"):
            self.assertTrue(tools <= set(manifest["agents"][agent]["requirements"]))
        row = manifest["agents"]["qwenpaw"]
        cases = [
            case
            for case in row["cases"]
            if case["name"]
            in {
                "after-only-sdk",
                "configured-after-sdk",
                "configured-before-sdk",
                "configured-input-sdk",
            }
        ]
        self.assertEqual(len(cases), 4)
        self.assertTrue(all(case["argv"][0] == "{python}" for case in cases))
        for case in cases:
            self.assertTrue(
                all(result["file"].startswith("fixtures/") for result in case["results"])
            )

    def test_contract_registry_matches_both_consumer_sets_and_rejects_omission(self) -> None:
        tests = AW / "sdk/tests"
        with patch.object(sys, "path", [str(tests), *sys.path]):
            import package_harness
            import semantic_contract

        self.assertEqual(
            package_harness.check_registered_contracts(tests),
            ["event", "semantic", "source"],
        )
        reduced = {k: v for k, v in package_harness.CONTRACTS.items() if k != "semantic"}
        with patch.object(package_harness, "CONTRACTS", reduced):
            with self.assertRaisesRegex(RuntimeError, "contract registry mismatch"):
                package_harness.check_registered_contracts(tests)
        with tempfile.TemporaryDirectory(prefix="aw-semantic-receipt-") as out_dir:
            completed = unittest.mock.Mock(
                stdout=json.dumps({"status": "passed", "contracts": ["event", "source"]})
            )
            with patch.object(
                sys, "argv", ["semantic_contract.py", "--bin", "/tmp", "--output", out_dir]
            ), patch.object(semantic_contract.subprocess, "run", return_value=completed):
                with self.assertRaisesRegex(RuntimeError, "did not complete semantic contract"):
                    semantic_contract.main()
            self.assertFalse((Path(out_dir) / "result.json").exists())


class CoreWheelTests(GateFixture):
    def setUp(self) -> None:
        super().setUp()
        with patch.object(sys, "path", [str(AW / "sdk/tests"), *sys.path]):
            import python_package

        self.package = python_package
        installed = self.root / "installed"
        installed.mkdir()
        (installed / "aw_sdk.py").touch()
        self.environment = dict(os.environ, PYTHONPATH=str(installed))
        self.tests = self.root / "tests"
        self.tests.mkdir()
        (self.tests / "aw_sdk.py").write_text("raise ImportError('shadowed wheel')")
        for i in range(4):
            (self.tests / f"test{i}.py").write_text(
                "import os, unittest, pathlib\n"
                "class Case(unittest.TestCase):\n"
                "    def test_one(self):\n"
                f"        pathlib.Path('worker-{i}').write_text(str(os.getpid()))\n"
            )

    def run_shards(self) -> None:
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.package.run_core_tests(pool, self.root, self.tests, self.environment)

    def test_noisy_modules_run_in_independent_processes(self) -> None:
        (self.tests / "test_noise.py").write_text(
            "import subprocess, sys, unittest\n"
            "print('discovery')\n"
            "class Noise(unittest.TestCase):\n"
            "    def test_logs(self):\n"
            "        print('test')\n"
            "        subprocess.run([sys.executable, '-c', 'print(42)'],\n"
            "                       check=True, timeout=5)\n"
        )
        self.run_shards()
        workers = {(self.root / f"worker-{i}").read_text() for i in range(4)}
        self.assertEqual(len(workers), 4)

    def test_reject_incomplete_shards(self) -> None:
        case = "import unittest\nclass Case(unittest.TestCase):\n    def test_one(self): "
        for code, error in (
            ("", "Empty test shard"),
            ("import missing_wheel_fixture", "ModuleNotFoundError"),
            (case + "self.skipTest('skip')", "skipped=1"),
            (case + "self.fail('fixture failure')", "fixture failure"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(RuntimeError, error):
                (self.tests / "test0.py").write_text(code)
                self.run_shards()

    def test_reject_inconsistent_totals_and_missing_reports(self) -> None:
        for counts in ([(5, 1)] * 4, [(4, 1)] * 3 + [(5, 1)]):
            with patch.object(ThreadPoolExecutor, "map", return_value=counts):
                with self.assertRaisesRegex(RuntimeError, "Ran 4 of 5"):
                    self.run_shards()
        with patch.object(self.package, "run"), self.assertRaises(FileNotFoundError):
            self.run_shards()
