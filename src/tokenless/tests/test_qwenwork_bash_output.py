import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOKENLESS_ROOT = Path(__file__).resolve().parents[1]
QWENWORK_DIR = TOKENLESS_ROOT / "adapters" / "tokenless" / "qwenwork"
COMMON_DIR = TOKENLESS_ROOT / "adapters" / "tokenless" / "common" / "hooks"
for _p in (str(QWENWORK_DIR), str(COMMON_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import hook_adapter  # noqa: E402


class TestQwenWorkBashOutputPreserve(unittest.TestCase):
    def setUp(self):
        self._orig_recovery = hook_adapter._QWENWORK_RECOVERY
        self._orig_shell_recovery = hook_adapter._QWENWORK_SHELL_RECOVERY
        self._orig_state_dir = hook_adapter.hook_utils._OPTIMIZATION_STATE_DIR

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._restore_globals)

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "QODER_PLUGIN_ROOT": self._tmp.name,
                "TOKENLESS_DATA_DIR": self._tmp.name,
            },
            clear=False,
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def _restore_globals(self):
        hook_adapter._QWENWORK_RECOVERY = self._orig_recovery
        hook_adapter._QWENWORK_SHELL_RECOVERY = self._orig_shell_recovery
        hook_adapter.hook_utils._OPTIMIZATION_STATE_DIR = self._orig_state_dir

    def _make_payload(self, stdout="", stderr="", **extra):
        envelope = {"stdout": stdout, "stderr": stderr, "kind": "completed"}
        data = {
            "tool_name": "Bash",
            "tool_input": {"command": "echo test"},
            "tool_response": envelope,
        }
        data.update(extra)
        return data, envelope

    def test_line_threshold_1999_vs_2000(self):
        with mock.patch.object(hook_adapter.sys, "platform", "darwin"):
            data_1999, env_1999 = self._make_payload(stdout="x\n" * 1999)
            self.assertFalse(hook_adapter._preserve_native_bash_preview(data_1999, env_1999))

            data_2000, env_2000 = self._make_payload(stdout="x\n" * 2000)
            self.assertTrue(hook_adapter._preserve_native_bash_preview(data_2000, env_2000))

            data_2000_no_nl, env_2000_no_nl = self._make_payload(stdout="x\n" * 1999 + "x")
            self.assertTrue(
                hook_adapter._preserve_native_bash_preview(data_2000_no_nl, env_2000_no_nl)
            )

    def test_byte_threshold_ascii_and_multibyte_utf8(self):
        with mock.patch.object(hook_adapter.sys, "platform", "darwin"):
            data_below, env_below = self._make_payload(stdout="a" * (16 * 1024 - 1))
            self.assertFalse(hook_adapter._preserve_native_bash_preview(data_below, env_below))

            data_exact, env_exact = self._make_payload(stdout="a" * (16 * 1024))
            self.assertTrue(hook_adapter._preserve_native_bash_preview(data_exact, env_exact))

            # 5462 Chinese chars = 16386 UTF-8 bytes >= 16 KiB while char count < 16384
            data_utf8, env_utf8 = self._make_payload(stdout="中" * 5462)
            self.assertTrue(hook_adapter._preserve_native_bash_preview(data_utf8, env_utf8))

    def test_stdout_and_stderr_combined(self):
        with mock.patch.object(hook_adapter.sys, "platform", "darwin"):
            data_bytes, env_bytes = self._make_payload(
                stdout="a" * (10 * 1024),
                stderr="b" * (6 * 1024),
            )
            self.assertTrue(hook_adapter._preserve_native_bash_preview(data_bytes, env_bytes))

            data_lines, env_lines = self._make_payload(
                stdout="x\n" * 1200,
                stderr="y\n" * 800,
            )
            self.assertTrue(hook_adapter._preserve_native_bash_preview(data_lines, env_lines))

    def test_non_darwin_workspace_shell_and_non_shell_skipped(self):
        with mock.patch.object(hook_adapter.sys, "platform", "linux"):
            data, env = self._make_payload(stdout="a" * (16 * 1024))
            self.assertFalse(hook_adapter._preserve_native_bash_preview(data, env))

        with mock.patch.object(hook_adapter.sys, "platform", "darwin"):
            data_ws, env_ws = self._make_payload(
                stdout="a" * (16 * 1024),
                **{hook_adapter._WORKSPACE_SHELL_MARKER: True},
            )
            self.assertFalse(hook_adapter._preserve_native_bash_preview(data_ws, env_ws))

            data_other, env_other = self._make_payload(
                stdout="a" * (16 * 1024),
                tool_name="Read",
            )
            self.assertFalse(hook_adapter._preserve_native_bash_preview(data_other, env_other))

    def test_response_skips_when_preserved(self):
        with mock.patch.object(hook_adapter.sys, "platform", "darwin"):
            data, _ = self._make_payload(stdout="x\n" * 2000)
            with self.assertRaises(SystemExit) as cm:
                hook_adapter.response(data)
            self.assertEqual(cm.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
