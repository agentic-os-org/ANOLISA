#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check that validate_mcp.py --merge validates top-level mcp settings.

A bad mcp object must reject the whole batch before the existing config
or its backup is touched, and a non-object mcp must not be dropped
silently while the rest of the merge succeeds.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"


def tree(root):
    return {path.name: path.read_bytes() for path in sorted(root.iterdir()) if path.is_file()}


class McpSettingsMergeTests(unittest.TestCase):
    @staticmethod
    def run_cli(*args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True, text=True, encoding="utf-8",
            env={**os.environ, "PYTHONUTF8": "1"}, check=False,
        )

    def test_merge_rejects_bad_mcp_before_touching_config_or_backup(self):
        malformed = b'{"mcpServers": {"old": {"command": "working"}}\n'
        cases = (
            {"allowed": "filesystem"}, {"excluded": {}}, {"allowed": ["ok", 1]},
            {"serverCommand": 42}, {"serverCommand": "   "}, {"serverCommand": "node\x00x"},
            [], "filesystem",
        )
        for mcp in cases:
            with self.subTest(mcp=mcp), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / "settings.json"
                path.write_bytes(malformed)
                (root / "settings.json.bak").write_bytes(b"older backup")
                before = tree(root)
                payload = json.dumps({"mcpServers": {"demo": {"command": "node"}}, "mcp": mcp})
                result = self.run_cli(payload, "--merge", str(path))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("ERROR: mcp", result.stderr)
                self.assertNotIn("WARNING:", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(tree(root), before)

    def test_merge_rejects_non_object_mcp_instead_of_dropping_it(self):
        for mcp in ([], "filesystem", 42, True):
            with self.subTest(mcp=mcp), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "settings.json"
                payload = json.dumps({"mcpServers": {"demo": {"command": "node"}}, "mcp": mcp})
                result = self.run_cli(payload, "--merge", str(path))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("ERROR: mcp must be a JSON object", result.stderr)
                self.assertFalse(path.exists())

    def test_merge_accepts_valid_mcp_and_preserves_existing_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(
                json.dumps({
                    "theme": "day",
                    "mcp": {"allowed": ["old"], "keep": True},
                    "mcpServers": {"old": {"command": "node"}},
                }),
                encoding="utf-8",
            )
            payload = json.dumps({
                "mcpServers": {"new": {"command": "npx"}},
                "mcp": {
                    "allowed": ["new"], "excluded": ["old"],
                    "serverCommand": "node launcher.js",
                },
            })
            result = self.run_cli(payload, "--merge", str(path))
            self.assertEqual(result.returncode, 0, result.stderr)
            merged = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(merged["theme"], "day")
            self.assertEqual(
                merged["mcp"],
                {
                    "allowed": ["new"], "excluded": ["old"],
                    "serverCommand": "node launcher.js", "keep": True,
                },
            )
            self.assertEqual(
                merged["mcpServers"],
                {"old": {"command": "node"}, "new": {"command": "npx"}},
            )
            check = self.run_cli("--check", str(path))
            self.assertEqual(check.returncode, 0, check.stderr)

    def test_merge_null_mcp_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(
                json.dumps({
                    "mcp": {"allowed": ["old"]},
                    "mcpServers": {"old": {"command": "node"}},
                }),
                encoding="utf-8",
            )
            payload = json.dumps({"mcpServers": {"new": {"command": "npx"}}, "mcp": None})
            result = self.run_cli(payload, "--merge", str(path))
            self.assertEqual(result.returncode, 0, result.stderr)
            merged = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(merged["mcp"], {"allowed": ["old"]})
            self.assertEqual(
                merged["mcpServers"],
                {"old": {"command": "node"}, "new": {"command": "npx"}},
            )

    def test_merge_valid_mcp_with_malformed_existing_config_creates_backup(self):
        original = b'{"mcpServers": {"old": {"command": "working"}}\n'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "settings.json"
            path.write_bytes(original)
            payload = json.dumps({
                "mcpServers": {"demo": {"command": "node"}},
                "mcp": {"allowed": ["demo"], "serverCommand": "node launcher.js"},
            })
            result = self.run_cli(payload, "--merge", str(path))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("WARNING: Could not parse", result.stderr)
            self.assertEqual((root / "settings.json.bak").read_bytes(), original)
            merged = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(
                merged["mcp"],
                {"allowed": ["demo"], "serverCommand": "node launcher.js"},
            )
            self.assertEqual(merged["mcpServers"], {"demo": {"command": "node"}})

    def test_merge_reports_mcp_and_server_errors_together(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            payload = json.dumps({
                "mcpServers": {"bad": {"url": ""}},
                "mcp": {"allowed": "filesystem", "serverCommand": 42},
            })
            result = self.run_cli(payload, "--merge", str(path))
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("ERROR: [bad] url", result.stderr)
            self.assertIn("ERROR: mcp.allowed", result.stderr)
            self.assertIn("ERROR: mcp.serverCommand", result.stderr)
            self.assertFalse(path.exists())

    def test_merge_rejects_bad_mcp_without_creating_target(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "settings.json"
            payload = json.dumps({
                "mcpServers": {"demo": {"command": "node"}},
                "mcp": {"excluded": "risky"},
            })
            result = self.run_cli(payload, "--merge", str(path))
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("ERROR: mcp.excluded", result.stderr)
            self.assertFalse(path.parent.exists())

    def test_merge_rejects_invalid_existing_mcp_without_new_mcp(self):
        cases = (
            {"allowed": "filesystem"}, {"excluded": {}}, {"allowed": ["ok", 1]},
            {"serverCommand": 42}, {"serverCommand": "   "}, [], "filesystem",
        )
        for mcp in cases:
            with self.subTest(mcp=mcp), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / "settings.json"
                path.write_text(
                    json.dumps({"mcp": mcp, "mcpServers": {"old": {"command": "node"}}}),
                    encoding="utf-8",
                )
                before = tree(root)
                payload = json.dumps({"mcpServers": {"demo": {"command": "node"}}})
                result = self.run_cli(payload, "--merge", str(path))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("ERROR: mcp", result.stderr)
                self.assertIn("refusing to overwrite", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(tree(root), before)

    def test_merge_rejects_invalid_mcp_left_by_partial_update(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "settings.json"
            path.write_text(
                json.dumps({
                    "mcp": {"allowed": "filesystem", "keep": True},
                    "mcpServers": {"old": {"command": "node"}},
                }),
                encoding="utf-8",
            )
            before = tree(root)
            payload = json.dumps({
                "mcpServers": {"demo": {"command": "node"}},
                "mcp": {"excluded": ["old"]},
            })
            result = self.run_cli(payload, "--merge", str(path))
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("ERROR: mcp.allowed", result.stderr)
            self.assertIn("refusing to overwrite", result.stderr)
            self.assertEqual(tree(root), before)

    def test_merge_accepts_valid_existing_mcp_without_new_mcp(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(
                json.dumps({
                    "mcp": {"allowed": ["old"], "serverCommand": "node launcher.js"},
                    "mcpServers": {"old": {"command": "node"}},
                }),
                encoding="utf-8",
            )
            payload = json.dumps({"mcpServers": {"new": {"command": "npx"}}})
            result = self.run_cli(payload, "--merge", str(path))
            self.assertEqual(result.returncode, 0, result.stderr)
            merged = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(
                merged["mcp"],
                {"allowed": ["old"], "serverCommand": "node launcher.js"},
            )
            self.assertEqual(
                merged["mcpServers"],
                {"old": {"command": "node"}, "new": {"command": "npx"}},
            )


if __name__ == "__main__":
    unittest.main()
