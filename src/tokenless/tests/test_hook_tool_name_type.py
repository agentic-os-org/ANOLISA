"""Regression tests for non-string and unhashable tool_name hook payloads."""

import importlib.util
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

TOKENLESS_ROOT = Path(__file__).resolve().parents[1]
COMMON_DIR = TOKENLESS_ROOT / "adapters" / "tokenless" / "common" / "hooks"
if str(COMMON_DIR) not in sys.path:
    sys.path.insert(0, str(COMMON_DIR))

import hook_runtime  # noqa: E402
import hook_utils  # noqa: E402
import result_utils  # noqa: E402

ADAPTERS = (
    "claude-code",
    "codex",
    "copilot-shell",
    "cosh-ng",
    "opencode",
    "qoder",
    "qwencode",
    "qwenwork",
    "unknown",
)
BAD_TOOL_NAMES = (None, 123, True, ["Bash"], {"name": "Bash"}, "")


def _load_adapter(name: str):
    path = TOKENLESS_ROOT / "adapters" / "tokenless" / name / "hook_adapter.py"
    spec = importlib.util.spec_from_file_location(f"adapter_{name.replace('-', '_')}", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class TestNonStringToolName(unittest.TestCase):
    def test_content_origin_and_retrieve_guard_bad_tool_names(self):
        for bad in BAD_TOOL_NAMES:
            with self.subTest(tool_name=bad):
                self.assertEqual(result_utils.content_origin(bad), "api_response")
                self.assertFalse(hook_utils.is_tokenless_retrieve_command(bad, {"command": "echo hi"}))
                self.assertEqual(
                    hook_utils.get_thresholds(bad),
                    (hook_utils._TRUNCATE_STRINGS_AT, hook_utils._TRUNCATE_ARRAYS_AT, hook_utils._MAX_DEPTH),
                )

    def test_all_adapters_handle_non_string_tool_name(self):
        with mock.patch.dict(os.environ, {"COSH_NG_VERSION": "1.4.0"}):
            for name in ADAPTERS:
                adapter = _load_adapter(name)
                for bad in BAD_TOOL_NAMES:
                    with self.subTest(adapter=name, tool_name=bad):
                        res = adapter.response({"tool_name": bad, "tool_response": "x" * 300})
                        self.assertEqual(res.origin, "api_response")
                        tool_name, _ = adapter.pre_tool_input({"tool_name": bad})
                        self.assertIsInstance(tool_name, str)
                        self.assertEqual(tool_name, "")

    def test_qwenwork_retrieve_helpers_guard_non_string_tool_name(self):
        adapter = _load_adapter("qwenwork")
        self.assertIsNone(adapter.rewrite_qwenwork_retrieve(["Bash"], {"command": "echo hi"}))
        self.assertFalse(adapter.is_retrieve_result({"name": "Bash"}, {}))

    def test_post_tool_normalizes_unhashable_tool_name(self):
        adapter = _load_adapter("claude-code")
        payload = {
            "tool_name": ["Bash"],
            "tool_input": {"command": "echo hi"},
            "tool_response": "x" * 300,
            "tool_use_id": "call-1",
        }
        captured = {}

        def fake_run_compress(_bin, req, _timeout, _op):
            captured["tool_name"] = req["input"]["tool_name"]
            return {"disposition": "skipped"}

        with (
            mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))),
            mock.patch.object(hook_runtime, "consume_output_optimization", return_value="none"),
            mock.patch.object(hook_runtime, "resolve_binary", return_value="/bin/tokenless"),
            mock.patch.object(hook_runtime, "run_compress", side_effect=fake_run_compress),
            mock.patch("builtins.print"),
        ):
            hook_runtime.post_tool(adapter, "claude-code")
        self.assertEqual(captured["tool_name"], "unknown")

    def test_pre_tool_preserves_input_on_non_string_tool_name(self):
        adapter = _load_adapter("qoder")
        rewrite_resp = {
            "action": "replace_arguments",
            "output_optimization": "rtk",
            "arguments": {"command": "rtk git status"},
        }
        for bad in (None, 123, True, ["Bash"], {"name": "Bash"}):
            with self.subTest(tool_name=bad):
                payload = {
                    "tool_name": bad,
                    "tool_input": {"command": "git status"},
                    "session_id": "review",
                    "tool_use_id": "call-2",
                }
                stdout = io.StringIO()
                with (
                    mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))),
                    mock.patch.object(sys, "stdout", stdout),
                    mock.patch.object(hook_runtime, "resolve_binary", return_value="/bin/tokenless"),
                    mock.patch.object(hook_runtime, "run_compress", return_value=rewrite_resp) as m_run,
                    mock.patch.object(hook_runtime, "mark_rtk_optimized"),
                ):
                    with self.assertRaises(SystemExit) as cm:
                        hook_runtime.pre_tool(adapter, "qoder")
                    self.assertEqual(cm.exception.code, 0)
                m_run.assert_not_called()
                self.assertEqual(json.loads(stdout.getvalue()), {})

        valid_payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "git status"},
            "session_id": "review",
            "tool_use_id": "call-3",
        }
        stdout = io.StringIO()
        with (
            mock.patch.object(sys, "stdin", io.StringIO(json.dumps(valid_payload))),
            mock.patch.object(sys, "stdout", stdout),
            mock.patch.object(hook_runtime, "resolve_binary", return_value="/bin/tokenless"),
            mock.patch.object(hook_runtime, "run_compress", return_value=rewrite_resp) as m_run,
            mock.patch.object(hook_runtime, "mark_rtk_optimized"),
        ):
            hook_runtime.pre_tool(adapter, "qoder")
        m_run.assert_called_once()
        out = json.loads(stdout.getvalue())
        self.assertEqual(out["hookSpecificOutput"]["updatedInput"]["command"], "rtk git status")


if __name__ == "__main__":
    unittest.main()
