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

"""Regression tests for optional env and headers map validation in validate_mcp.py."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "setup-mcp"
    / "scripts"
    / "validate_mcp.py"
)


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONUTF8": "1"},
        check=False,
    )


class ValidateMcpEnvHeadersShapeTests(unittest.TestCase):
    def test_merge_rejects_non_object_env_and_headers_without_touching_config(self) -> None:
        bad_shapes = (["FOO=bar"], "FOO=bar", None, 42, True, False)
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            original = '{"mcpServers":{"keep":{"command":"echo"}}}\n'
            cfg.write_text(original, encoding="utf-8")
            for field, transport in (
                ("env", {"command": "npx"}),
                ("headers", {"httpUrl": "https://mcp.example/v1"}),
            ):
                for bad in bad_shapes:
                    with self.subTest(field=field, bad=bad):
                        payload = {"mcpServers": {"s": {**transport, field: bad}}}
                        res = _run(json.dumps(payload), "--merge", str(cfg))
                        self.assertEqual(res.returncode, 1)
                        self.assertIn(f"ERROR: [s] {field} must be a JSON object", res.stderr)
                        self.assertEqual(cfg.read_text(encoding="utf-8"), original)

    def test_check_and_merge_reject_non_string_values_without_leaking_secrets(self) -> None:
        secret = "SUPER_SECRET_TOKEN_98765"
        cases = (
            ("env", {"command": "npx"}, {"PORT": 8080, "TOKEN": secret}),
            ("env", {"command": "npx"}, {"FLAG": True, "TOKEN": secret}),
            ("env", {"command": "npx"}, {"EMPTY": None, "TOKEN": secret}),
            ("headers", {"httpUrl": "https://mcp.example/v1"}, {"X-List": ["a"], "Auth": secret}),
            ("headers", {"url": "https://mcp.example/sse"}, {"X-Obj": {"k": "v"}, "Auth": secret}),
        )
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            for field, transport, mapping in cases:
                with self.subTest(field=field, mapping=mapping):
                    doc = {"mcpServers": {"srv": {**transport, field: mapping}}}
                    cfg.write_text(json.dumps(doc), encoding="utf-8")
                    res_check = _run("--check", str(cfg))
                    self.assertEqual(res_check.returncode, 1)
                    self.assertIn(f"ERROR: [srv] {field} keys and values must be strings", res_check.stderr)
                    self.assertNotIn(secret, res_check.stderr)
                    self.assertNotIn(secret, res_check.stdout)

                    target = Path(td) / "merge_target.json"
                    res_merge = _run(json.dumps(doc), "--merge", str(target))
                    self.assertEqual(res_merge.returncode, 1)
                    self.assertIn(f"ERROR: [srv] {field} keys and values must be strings", res_merge.stderr)
                    self.assertNotIn(secret, res_merge.stderr)
                    self.assertFalse(target.exists())

    def test_rejects_nul_in_env_and_headers_keys_or_values_without_leaking_secret(self) -> None:
        secret = "NUL_SECRET_VALUE_54321"
        cases = (
            ("env", {"command": "npx"}, {"BAD\x00KEY": secret}),
            ("env", {"command": "npx"}, {"TOKEN": f"{secret}\x00tail"}),
            ("headers", {"httpUrl": "https://mcp.example/v1"}, {"X\x00Hdr": secret}),
            ("headers", {"url": "https://mcp.example/sse"}, {"Authorization": f"Bearer {secret}\x00"}),
        )
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            for field, transport, mapping in cases:
                with self.subTest(field=field):
                    doc = {"mcpServers": {"s": {**transport, field: mapping}}}
                    cfg.write_text(json.dumps(doc), encoding="utf-8")
                    res = _run("--check", str(cfg))
                    self.assertEqual(res.returncode, 1)
                    self.assertIn(f"ERROR: [s] {field} must not contain NUL", res.stderr)
                    self.assertNotIn(secret, res.stderr)

    def test_merge_and_check_accept_empty_and_valid_string_env_and_headers(self) -> None:
        good = {
            "mcpServers": {
                "fs": {"command": "npx", "args": ["-y", "srv"], "env": {"TOKEN": "$TOK"}},
                "api": {"httpUrl": "https://mcp.example/v1", "headers": {"Authorization": "Bearer $TOK"}},
                "empty-maps": {"url": "https://mcp.example/sse", "env": {}, "headers": {}},
            }
        }
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            res_merge = _run(json.dumps(good), "--merge", str(cfg))
            self.assertEqual(res_merge.returncode, 0, res_merge.stderr)
            res_check = _run("--check", str(cfg))
            self.assertEqual(res_check.returncode, 0, res_check.stderr)
            saved = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(saved["mcpServers"]["fs"]["env"], {"TOKEN": "$TOK"})
            self.assertEqual(saved["mcpServers"]["api"]["headers"], {"Authorization": "Bearer $TOK"})
            self.assertEqual(saved["mcpServers"]["empty-maps"]["headers"], {})


if __name__ == "__main__":
    unittest.main()
