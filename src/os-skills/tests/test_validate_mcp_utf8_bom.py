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

"""Regression tests for UTF-8 BOM handling in validate_mcp.py."""

import ast
import json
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


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


class TestValidateMcpUtf8Bom(unittest.TestCase):
    def test_script_avoids_python39_only_string_methods(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SCRIPT), feature_version=(3, 6))
        attributes = {
            node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
        }
        self.assertNotIn("removeprefix", attributes)
        self.assertNotIn("removesuffix", attributes)

    def test_script_avoids_python37_only_string_methods(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SCRIPT), feature_version=(3, 6))
        attributes = {
            node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
        }
        self.assertNotIn("isascii", attributes)

    def test_merge_preserves_existing_settings_with_utf8_bom(self) -> None:
        existing = {
            "theme": "dark",
            "mcpServers": {"existing": {"command": "npx", "args": ["-y", "a"]}},
        }
        incoming = json.dumps({"mcpServers": {"added": {"command": "uvx"}}})
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "mcp.json"
            config.write_bytes(b"\xef\xbb\xbf" + json.dumps(existing).encode("utf-8"))

            result = _run(incoming, "--merge", str(config))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("WARNING:", result.stderr)
            self.assertFalse(config.with_name("mcp.json.bak").exists())

            merged = json.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(merged["theme"], "dark")
            self.assertEqual(sorted(merged["mcpServers"]), ["added", "existing"])

    def test_check_accepts_valid_config_with_utf8_bom(self) -> None:
        payload = {"mcpServers": {"srv": {"command": "npx", "args": ["-y", "x"]}}}
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "mcp.json"
            config.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))

            result = _run("--check", str(config))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("OK: 1 server(s)", result.stdout)

    def test_check_still_rejects_invalid_json_after_utf8_bom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "mcp.json"
            config.write_bytes(b"\xef\xbb\xbf{broken")

            result = _run("--check", str(config))
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("ERROR: Invalid JSON", result.stderr)

    def test_merge_accepts_input_json_with_utf8_bom(self) -> None:
        incoming = "\ufeff" + json.dumps({"mcpServers": {"added": {"command": "uvx"}}})
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "mcp.json"
            config.write_text(
                json.dumps({"mcpServers": {"existing": {"command": "npx"}}}),
                encoding="utf-8",
            )

            result = _run(incoming, "--merge", str(config))
            self.assertEqual(result.returncode, 0, result.stderr)

            merged = json.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(sorted(merged["mcpServers"]), ["added", "existing"])

    def test_merge_still_rejects_invalid_input_json_after_utf8_bom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "mcp.json"

            result = _run("\ufeff{broken", "--merge", str(config))
            self.assertEqual(result.returncode, 1)
            self.assertIn("ERROR: Invalid JSON", result.stderr)
            self.assertFalse(config.exists())


if __name__ == "__main__":
    unittest.main()
