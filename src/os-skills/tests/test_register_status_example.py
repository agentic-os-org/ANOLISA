"""Keep the Skill's machine-readable example usable by CLI consumers."""

import json
import re
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "others" / "anolisa-register" / "SKILL.md"


class RegisterStatusExampleTest(unittest.TestCase):
    def test_registered_example_uses_cli_envelope(self):
        # Mirror anolisa-cli/tests/json_envelopes.rs without probing the host.
        blocks = re.findall(r"^```json\n(.*?)^```$", SKILL.read_text(encoding="utf-8"), re.M | re.S)
        self.assertTrue(blocks)
        result = json.loads(blocks[0])
        self.assertIs(result["ok"], True)
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["command"], "register status")
        self.assertNotIn("error", result)
        for field in ("product_type", "consent_state", "upload_active"):
            self.assertNotIn(field, result)
        data = result["data"]
        self.assertIsInstance(data["product_type"], str)
        self.assertEqual(data["consent_state"], "registered")
        self.assertIs(data["upload_active"], True)
