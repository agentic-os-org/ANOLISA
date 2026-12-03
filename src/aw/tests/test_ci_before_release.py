"""Guard manual dispatch and the evidence required for native masking."""

import importlib.util
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
SCENARIO = Path(__file__).parent / "before_release/sdk"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCENARIO / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


evidence = load("verify")
cold = load("cold_start")


class BeforeReleaseTests(unittest.TestCase):
    def test_only_manual_dispatch(self):
        workflow = (ROOT / ".github/workflows/aw-before-release.yml").read_text()
        triggers = workflow.split("\non:\n")[1].split("\npermissions:")[0]
        self.assertEqual(
            [
                line
                for line in triggers.splitlines()
                if line.startswith("  ") and not line.startswith("   ")
            ],
            ["  workflow_dispatch:"],
        )
        for name in evidence.TOOLS:
            self.assertIn(name, triggers)
        for other in ("aw-ci.yml", "aw-release.yml", "release.yaml"):
            self.assertNotIn(
                "uses: ./.github/workflows/aw-before-release.yml",
                (ROOT / ".github/workflows" / other).read_text(),
            )

    def test_mask_requires_provider_success_and_exact_consumer_text(self):
        call = dict(
            provider="security", step="mask", status="ok", failure=None, tool="bash"
        )
        expected = evidence.EXPECTED["mask"]
        self.assertEqual(
            evidence.checked_payload("pi", "mask", [[expected]], [call]), expected
        )
        for outputs, calls in [
            ([], [call]),
            ([[expected]], []),
            ([[expected]], [dict(call, status="error")]),
            ([["[REDACTED_CARD:1111]"]], [call]),
            ([[expected + " 4111 1111 1111 1111"]], [call]),
        ]:
            with self.assertRaises(ValueError):
                evidence.checked_payload("pi", "mask", outputs, calls)

    def test_qoder_needs_both_native_result_and_reply(self):
        call = dict(
            provider="security", step="mask", status="ok", failure=None, tool="Bash"
        )
        text = evidence.EXPECTED["plain"]
        with self.assertRaises(ValueError):
            evidence.checked_payload("qoder", "plain", [[text]], [call])
        self.assertEqual(
            evidence.checked_payload("qoder", "plain", [[text], [text]], [call]), text
        )


class ColdStartupTests(unittest.TestCase):
    def test_codex_inventory_preserves_hook_path_and_discards_launch_state(self):
        runtime = load("runtime_case")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "profile"
            home.mkdir()
            (home / "config.toml").write_text("original")
            (home / "hooks.json").write_text("{}")
            env = dict(HOME=str(root), CODEX_HOME=str(home))

            def inventory(exe, work, values, profile, out, expected):
                self.assertEqual(profile, home)
                self.assertEqual(values["CODEX_HOME"], str(home))
                (work / "workspace-state").touch()
                (Path(values["HOME"]) / "user-state").touch()
                (profile / "state.sqlite").touch()
                (profile / "config.toml").write_text("trusted")

            runtime.prepare_codex_hooks(inventory, "codex", env, home, root, 1)
            self.assertEqual(list(root.iterdir()), [home])
            self.assertEqual(
                {p.name for p in home.iterdir()}, {"config.toml", "hooks.json"}
            )
            self.assertEqual((home / "config.toml").read_text(), "trusted")

    def test_plugin_wait_is_in_session_only(self):
        runtime = load("runtime_case")
        startup = runtime.Startup("aw")
        ticks = [0, 10, 30, 33, 40]
        with patch.object(
            runtime.time, "monotonic_ns", side_effect=[t * 1_000_000 for t in ticks]
        ), patch.object(runtime, "cmd") as connect:
            connect.return_value.stdout = '{"result":{"state":"completed"}}'
            startup.start()
            startup.ready(1, "/", {"AW_CONFIG": "test"}, before_attach=lambda: None)
            startup.session()
        self.assertEqual(
            startup.report(),
            dict(ready_ms=10, pre_attach_wait_ms=20, attach_ms=3, session_ms=40),
        )

    def test_alternating_pairs_keep_raw_times_and_pairwise_medians(self):
        calls = []
        # Marginal medians differ by 10, but the median paired delta is 5.
        sessions = iter([10, 15, 25, 20, 30, 100, 45, 50])

        def sample(name, arm):
            calls.append(arm)
            return dict(
                pre_attach_wait_ms=0,
                ready_ms=5,
                attach_ms=2 if arm == "aw" else None,
                session_ms=next(sessions),
            )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "samples.json"
            failed, rows = cold.measure(["pi"], 4, sample, path)
            pairs = json.loads(path.read_text())["frameworks"]["pi"]["pairs"]
        self.assertFalse(failed)
        self.assertEqual(calls, ["native", "aw", "aw", "native"] * 2)
        self.assertEqual([p["delta_ms"]["session_ms"] for p in pairs], [5, 5, 70, -5])
        self.assertIn("| 25.0 | 35.0 | +5.0 |", "\n".join(rows))

    def test_incomplete_pair_fails_and_keeps_partial_evidence(self):
        def sample(name, arm):
            return dict(
                ready_ms=10,
                pre_attach_wait_ms=0,
                attach_ms=20 if arm == "aw" else None,
                session_ms=15,
            )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "samples.json"
            failed, rows = cold.measure(["pi"], 1, sample, path)
            pair = json.loads(path.read_text())["frameworks"]["pi"]["pairs"][0]
        self.assertTrue(failed)
        self.assertIn("| pi | Failed |", "\n".join(rows))
        self.assertEqual(pair["failed"], "aw")
        self.assertIn("native", pair)
        self.assertNotIn("delta_ms", pair)
