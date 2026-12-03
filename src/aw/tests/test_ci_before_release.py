"""Guard manual dispatch and the evidence required for native masking."""

import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[3]
SCENARIO = Path(__file__).parent / "before_release/tool_after"
spec = importlib.util.spec_from_file_location("mask_evidence", SCENARIO / "verify.py")
evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence)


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
