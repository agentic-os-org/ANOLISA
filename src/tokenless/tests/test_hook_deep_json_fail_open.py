#!/usr/bin/env python3
# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Regression tests verifying tokenless hooks fail open on deeply nested JSON (#12938, #12940)."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

_TOKENLESS_ROOT = Path(__file__).resolve().parents[1]
_HOOKS_DIR = _TOKENLESS_ROOT / "adapters" / "tokenless" / "common" / "hooks"
_POST_TOOL_HOOK = _HOOKS_DIR / "compress_response_hook.py"
_PRE_TOOL_HOOK = _HOOKS_DIR / "rewrite_hook.py"


def _deep_json_payload(depth: int = 2000) -> str:
    return '{"tool_name":"Bash","tool_response":' + ("[" * depth) + "0" + ("]" * depth) + "}"


def _deep_pre_tool_payload(depth: int = 2000) -> str:
    return '{"tool_name":"Bash","tool_input":{"command":"ls","extra":' + ("[" * depth) + "0" + ("]" * depth) + "}}"


class DeepJsonFailOpenTest(unittest.TestCase):
    def _run_hook(self, script: Path, payload: str, *extra_args: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["TOKENLESS_AGENT_ID"] = "qwenwork"
        return subprocess.run(
            [sys.executable, str(script), *extra_args],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )

    def test_post_tool_hook_fails_open_on_deeply_nested_json(self) -> None:
        result = self._run_hook(_POST_TOOL_HOOK, _deep_json_payload(2000))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "{}")

    def test_pre_tool_rewrite_hook_fails_open_on_deeply_nested_json(self) -> None:
        result = self._run_hook(_PRE_TOOL_HOOK, _deep_pre_tool_payload(2000))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "{}")

    def test_pre_tool_recovery_only_fails_open_on_deeply_nested_json(self) -> None:
        result = self._run_hook(
            _PRE_TOOL_HOOK, _deep_pre_tool_payload(2000), "--recovery-only"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "{}")


if __name__ == "__main__":
    unittest.main()
