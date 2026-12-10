import os
import sys
import unittest
from pathlib import Path
from unittest import mock

HOOKS_DIR = Path(__file__).resolve().parents[1] / "adapters" / "tokenless" / "common" / "hooks"
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

from hook_utils import build_before_model_request  # noqa: E402


class TestBeforeModelRecoveryCapability(unittest.TestCase):
    def test_defaults_to_none_when_env_unset(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TOKENLESS_SCHEMA_RECOVERY_TOOL", None)
            req = build_before_model_request([], {}, "opencode", session_id="s1")
        self.assertEqual(req["input"]["capabilities"]["recovery"], {"kind": "none"})

    def test_uses_tool_recovery_when_env_set(self):
        with mock.patch.dict(
            os.environ, {"TOKENLESS_SCHEMA_RECOVERY_TOOL": "tokenless_retrieve"}, clear=False
        ):
            req = build_before_model_request([], {}, "opencode", session_id="s1")
        self.assertEqual(
            req["input"]["capabilities"]["recovery"],
            {"kind": "tool", "name": "tokenless_retrieve"},
        )

    def test_blank_env_falls_back_to_none(self):
        with mock.patch.dict(os.environ, {"TOKENLESS_SCHEMA_RECOVERY_TOOL": "   "}, clear=False):
            req = build_before_model_request([], {}, "opencode", session_id="s1")
        self.assertEqual(req["input"]["capabilities"]["recovery"], {"kind": "none"})


if __name__ == "__main__":
    unittest.main()
