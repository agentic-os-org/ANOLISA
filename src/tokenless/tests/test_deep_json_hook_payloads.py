#!/usr/bin/env python3
"""Hook stdin readers must pass through over-deep JSON payloads.

json.load raises RecursionError (not a ValueError) for a deeply nested
document. pre_tool, post_tool and before_model caught only JSON decode
errors, so a hostile or malformed hook payload crashed the hook with a
traceback instead of the documented fail-open pass-through.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
HOOKS_DIR = REPO_ROOT / "adapters/tokenless/common/hooks"
CODEX_SCRIPTS = REPO_ROOT / "adapters/tokenless/codex/scripts"
DEEP_JSON = "[" * 20000 + "]" * 20000


def _write_stub(directory: str) -> None:
    if os.name == "nt":
        mock = Path(directory) / "tokenless.cmd"
        mock.write_text("@echo off\r\nexit /b 0\r\n", encoding="utf-8")
    else:
        mock = Path(directory) / "tokenless"
        mock.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        mock.chmod(mock.stat().st_mode | stat.S_IEXEC)


def _run_hook(name: str, payload: str, agent_id: str = "claude-code", path_prefix: str = ""):
    env = os.environ.copy()
    env["TOKENLESS_AGENT_ID"] = agent_id
    env.pop("COSH_RUNTIME", None)
    env.pop("COSH_NG_VERSION", None)
    if path_prefix:
        env["PATH"] = path_prefix + os.pathsep + env.get("PATH", "")
    return subprocess.run(
        [sys.executable, str(HOOKS_DIR / name)],
        input=payload,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )


class DeepJsonHookPayloadTests(unittest.TestCase):
    def _assert_passthrough(self, proc: subprocess.CompletedProcess) -> None:
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertNotIn("RecursionError", proc.stderr)
        self.assertIn(proc.stdout.strip(), ("", "{}"))

    def test_pretool_passes_through_deep_payload(self) -> None:
        self._assert_passthrough(_run_hook("rewrite_hook.py", DEEP_JSON))

    def test_posttool_passes_through_deep_payload(self) -> None:
        self._assert_passthrough(_run_hook("compress_response_hook.py", DEEP_JSON))

    def test_before_model_passes_through_deep_payload(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            _write_stub(tmp)
            self._assert_passthrough(
                _run_hook(
                    "compress_schema_hook.py",
                    DEEP_JSON,
                    agent_id="copilot-shell",
                    path_prefix=tmp,
                )
            )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_codex_scripts_pass_through_deep_payload(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            _write_stub(tmp)
            env = os.environ.copy()
            env.pop("COSH_RUNTIME", None)
            env.pop("COSH_NG_VERSION", None)
            env["PATH"] = tmp + os.pathsep + env.get("PATH", "")
            for script in ("rewrite-hook", "tool-ready"):
                if script == "tool-ready" and os.name == "nt":
                    # tool-ready resolves its own trust dir via os.getuid.
                    continue
                with self.subTest(script=script):
                    proc = subprocess.run(
                        [sys.executable, str(CODEX_SCRIPTS / script)],
                        input=DEEP_JSON,
                        capture_output=True,
                        text=True,
                        timeout=30,
                        env=env,
                    )
                    self._assert_passthrough(proc)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_posttool_passes_through_deep_string_tool_response(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            _write_stub(tmp)
            payload = json.dumps(
                {
                    "session_id": "session-1",
                    "tool_use_id": "call-1",
                    "tool_name": "Bash",
                    "tool_input": {"command": "echo hi"},
                    "tool_response": DEEP_JSON,
                }
            )
            self._assert_passthrough(
                _run_hook("compress_response_hook.py", payload, path_prefix=tmp)
            )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
