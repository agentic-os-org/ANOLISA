"""Keep the short-policy fixture and its native acceptance inventory aligned."""

import hashlib
import json
import unittest
from pathlib import Path


AW = Path(__file__).resolve().parents[1]
FIXTURE = "fixtures/aw.v1alpha2.yaml"
ADAPTERS = {
    "agentscope",
    "claude-sdk",
    "codex",
    "deepseek-harness",
    "hermes",
    "openclaw",
    "pi",
    "qoder",
    "qoder-sdk",
    "qwenpaw",
}
SCENARIOS = {
    "shell_allowed",
    "shell_denied",
    "shell_required_failure",
    "shell_changed_after_check",
    "compression_adopted",
    "compression_recoverable_failure",
}


class ShortConfigInventoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = (AW / "tests" / FIXTURE).read_bytes()
        self.inventory = json.loads((AW / "tests/short-config-matrix.json").read_text())

    def test_shared_fixture_has_only_provider_scoped_modes(self) -> None:
        self.assertEqual(
            self.fixture,
            b"apiVersion: aw/v1alpha2\n"
            b"providers:\n  sec-core:\n"
            b"    shell_scan: enforce\n  tokenless:\n"
            b"    tool_output_compression: best_effort\n",
        )
        self.assertEqual(self.inventory["policy_fixture"], FIXTURE)
        self.assertEqual(
            self.inventory["policy_sha256"], hashlib.sha256(self.fixture).hexdigest()
        )

    def test_inventory_covers_ten_real_adapters_and_both_providers(self) -> None:
        self.assertEqual(set(self.inventory["adapters"]), ADAPTERS)
        self.assertNotIn("sdk", self.inventory["adapters"])
        self.assertEqual(set(self.inventory["providers"]), {"sec-core", "tokenless"})
        native = json.loads((AW / "tests/native-matrix.json").read_bytes())["agents"]
        for name, adapter in self.inventory["adapters"].items():
            with self.subTest(adapter=name):
                lane = native["hermes-0.23.1" if name == "hermes" else name]
                case = next(case for case in lane["cases"] if case["name"] == adapter["native_case"])
                covered = {scenario for result in case["results"]
                           for scenario in result.get("cases", {}).get("names", [])}
                self.assertTrue(SCENARIOS <= covered)
                self.assertTrue(adapter["versions"])
                self.assertTrue(adapter["entrypoint"])
                self.assertTrue(adapter["shell_tools"])
                for tool in adapter["shell_tools"]:
                    self.assertTrue(tool["native_name"])
                    self.assertTrue(tool["provider_name"])
                    self.assertTrue(tool["command_pointers"])
                self.assertTrue(adapter["compression"]["result_pointers"])
                self.assertTrue(adapter["compression"]["consumer"])
                self.assertEqual(set(adapter["acceptance"]), SCENARIOS)
                for scenario, status in adapter["acceptance"].items():
                    with self.subTest(adapter=name, scenario=scenario):
                        self.assertIn(status, {"pending", "passed", "failed", "not_run"})

    def test_inventory_preserves_current_provider_operation_boundaries(self) -> None:
        providers = self.inventory["providers"]
        self.assertEqual(providers["sec-core"]["operations"]["shell_scan"], "scan_code")
        self.assertEqual(providers["sec-core"]["operations"]["tool_output_mask"], "scan_tool_output")
        self.assertEqual(providers["sec-core"]["failure_action"], "block")
        self.assertEqual(
            providers["tokenless"]["operations"]["tool_output_compression"],
            "post_tool",
        )
        self.assertEqual(providers["tokenless"]["failure_action"], "report")
        self.assertEqual(providers["tokenless"]["operations"]["pre_tool"], "pre_tool")
        self.assertEqual(
            providers["tokenless"]["effects"]["pre_tool"], ["block", "replace_input"]
        )
        self.assertEqual(
            providers["tokenless"]["short_config"]["enabled_operations"], ["post_tool"]
        )
        self.assertEqual(
            providers["tokenless"]["short_config"]["excluded_operations"], ["pre_tool"]
        )


if __name__ == "__main__":
    unittest.main()
