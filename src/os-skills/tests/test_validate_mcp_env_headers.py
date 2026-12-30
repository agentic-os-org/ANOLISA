#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check that validate_mcp.py requires string maps for env and headers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "setup-mcp"
    / "scripts"
    / "validate_mcp.py"
)

INVALID_VALUES = [
    ("array_env", "env", ["FOO=secret-sentinel"], "env must be a JSON object (got list)"),
    ("string_env", "env", "FOO=secret-sentinel", "env must be a JSON object (got str)"),
    ("null_env", "env", None, "env must be a JSON object (got NoneType)"),
    ("int_env", "env", 123, "env must be a JSON object (got int)"),
    ("bool_env", "env", True, "env must be a JSON object (got bool)"),
    ("array_headers", "headers", ["Authorization: secret-sentinel"], "headers must be a JSON object (got list)"),
    ("string_headers", "headers", "Authorization: secret-sentinel", "headers must be a JSON object (got str)"),
    ("null_headers", "headers", None, "headers must be a JSON object (got NoneType)"),
    ("float_headers", "headers", 1.5, "headers must be a JSON object (got float)"),
    ("bool_headers", "headers", False, "headers must be a JSON object (got bool)"),
]

for label, key in (
    ("env_name_empty", ""),
    ("env_name_equals", "DEMO=secret-sentinel"),
    ("env_name_nul", "DEMO\x00secret-sentinel"),
):
    INVALID_VALUES.append(
        (
            label,
            "env",
            {"OK": "1", key: "secret-sentinel-value"},
            "env entry 2 has an invalid name",
        )
    )

for field in ("env", "headers"):
    for value in (123, 1.5, False, None, ["secret-sentinel"], {}, "secret-sentinel\x00x"):
        INVALID_VALUES.append(
            (
                f"{field}_entry_{type(value).__name__}",
                field,
                {"OK": "1", "secret-sentinel": value},
                f"{field} entry 2 must be a string without NUL",
            )
        )


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONUTF8": "1"},
        check=False,
    )


class EnvAndHeadersShapeTests(unittest.TestCase):
    def test_merge_rejects_invalid_env_and_headers_without_writing(self) -> None:
        original = b'{"theme":"day","mcpServers":{"old":{"command":"working"}}}\n'
        for label, field, bad_value, message in INVALID_VALUES:
            server = (
                {"command": "npx", field: bad_value}
                if field == "env"
                else {"url": "https://example.com/mcp", field: bad_value}
            )
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "settings.json"
                path.write_bytes(original)
                batch = {
                    "mcpServers": {
                        "good": {"command": "npx", "env": {"OK": "1"}},
                        "bad": server,
                    }
                }
                result = _run_cli(json.dumps(batch), "--merge", str(path))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn(f"ERROR: [bad] {message}", result.stderr)
                self.assertNotIn("[good]", result.stderr)
                self.assertNotIn("secret-sentinel", result.stderr)
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse(Path(f"{path}.bak").exists())

    def test_check_rejects_invalid_env_and_headers_without_modifying_file(self) -> None:
        for label, field, bad_value, message in INVALID_VALUES:
            server = (
                {"command": "npx", field: bad_value}
                if field == "env"
                else {"httpUrl": "https://example.com/mcp", field: bad_value}
            )
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "settings.json"
                raw = json.dumps(
                    {
                        "mcpServers": {
                            "good": {"url": "https://example.com/ok", "headers": {"X-Test": "1"}},
                            "bad": server,
                        }
                    }
                )
                path.write_text(raw, encoding="utf-8")
                result = _run_cli("--check", str(path))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertNotIn("OK:", result.stdout)
                self.assertIn(f"ERROR: [bad] {message}", result.stderr)
                self.assertEqual(result.stderr.count("ERROR:"), 1)
                self.assertNotIn("secret-sentinel", result.stderr)
                self.assertEqual(path.read_text(encoding="utf-8"), raw)

    def test_object_env_and_headers_merge_and_check_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            payload = {
                "mcpServers": {
                    "stdio": {
                        "command": "npx",
                        "env": {"API_KEY": "ok", "EMPTY": "", "TOOL-OPTION": "x=y"},
                    },
                    "empty_env": {"command": "npx", "env": {}},
                    "remote": {
                        "url": "https://example.com/mcp",
                        "headers": {"X-Api-Key": "${TOKEN}", "X-Empty": ""},
                    },
                    "empty_headers": {
                        "httpUrl": "https://example.com/mcp2",
                        "headers": {},
                    },
                }
            }
            merged = _run_cli(json.dumps(payload), "--merge", str(path))
            self.assertEqual(merged.returncode, 0, merged.stderr)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), payload)
            checked = _run_cli("--check", str(path))
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertIn("OK: 4 server(s)", checked.stdout)

    def test_empty_stdio_env_name_reports_empty_reason_without_blocking_remote_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            original = b'{"mcpServers":{"keep":{"command":"working"}}}\n'
            path.write_bytes(original)
            bad_stdio = {
                "mcpServers": {
                    "bad": {"command": "npx", "env": {"": "secret-sentinel"}},
                }
            }
            merged = _run_cli(json.dumps(bad_stdio), "--merge", str(path))
            self.assertEqual(merged.returncode, 1, merged.stdout + merged.stderr)
            self.assertIn("env entry 1 has an invalid name", merged.stderr)
            self.assertIn("cannot be empty", merged.stderr)
            self.assertNotIn("secret-sentinel", merged.stderr)
            self.assertEqual(path.read_bytes(), original)

            path.write_text(json.dumps(bad_stdio), encoding="utf-8")
            checked = _run_cli("--check", str(path))
            self.assertEqual(checked.returncode, 1, checked.stdout + checked.stderr)
            self.assertIn("cannot be empty", checked.stderr)
            self.assertNotIn("secret-sentinel", checked.stderr)

            remote_path = Path(tmp) / "remote.json"
            remote = {
                "mcpServers": {
                    "remote": {
                        "url": "https://example.com/mcp",
                        "env": {"": "ignored-for-remote"},
                    }
                }
            }
            remote_merged = _run_cli(json.dumps(remote), "--merge", str(remote_path))
            self.assertEqual(remote_merged.returncode, 0, remote_merged.stderr)
            remote_checked = _run_cli("--check", str(remote_path))
            self.assertEqual(remote_checked.returncode, 0, remote_checked.stderr)


if __name__ == "__main__":
    unittest.main()
