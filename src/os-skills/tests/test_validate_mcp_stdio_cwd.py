#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check that validate_mcp.py rejects stdio cwd values a launcher cannot use."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"
)

# Node's spawn, which Copilot Shell uses, throws for each of these.
INVALID = [
    ("array", ["/srv/app"], "cwd must be a string (got list)"),
    ("object", {"path": "/srv/app"}, "cwd must be a string (got dict)"),
    ("integer", 42, "cwd must be a string (got int)"),
    ("float", 1.5, "cwd must be a string (got float)"),
    ("boolean", True, "cwd must be a string (got bool)"),
    ("nul", "private-dir\x00tail", "cwd must not contain NUL"),
    ("empty", "", "cwd must not be empty; omit it to use the current directory"),
]

# Omitted and null start in the current directory. The directory
# does not have to exist when the config is written.
VALID = [
    ("omitted", None, False),
    ("null", None, True),
    ("relative", "./workspace", True),
    ("parent", "../shared", True),
    ("braced variable", "${PROJECT_ROOT}/tools", True),
    ("variable", "$HOME", True),
    ("missing absolute", "/no/such/dir/anywhere", True),
    ("non-ASCII", "项目/工作区", True),
]


def _tree(root: Path) -> dict:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


class StdioCwdValidationTests(unittest.TestCase):
    @staticmethod
    def run_cli(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONUTF8": "1"},
            check=False,
        )

    def test_merge_rejects_the_whole_batch_and_writes_nothing(self) -> None:
        original = b'{"theme":"day","mcpServers":{"old":{"command":"working"}}}\n'
        for label, value, message in INVALID:
            for target in ("settings.json", "new/dir/settings.json"):
                with self.subTest(label=label, target=target), \
                        tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    (root / "settings.json").write_bytes(original)
                    before = _tree(root)
                    batch = {"mcpServers": {
                        "good": {"command": "node", "cwd": "./workspace"},
                        "bad": {"command": "node", "args": ["server.js"], "cwd": value},
                    }}
                    result = self.run_cli(json.dumps(batch), "--merge", str(root / target))
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(f"ERROR: [bad] {message}", result.stderr)
                    self.assertNotIn("[good]", result.stderr)
                    self.assertNotIn("private-dir", result.stderr)
                    self.assertEqual(_tree(root), before)

    def test_check_fails_and_names_only_the_bad_server(self) -> None:
        for label, value, message in INVALID:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "settings.json"
                config = {"mcpServers": {
                    "good": {"command": "node", "cwd": "${PROJECT_ROOT}"},
                    "remote": {"url": "https://example.com/sse"},
                    "bad": {"command": "node", "cwd": value},
                }}
                text = json.dumps(config)
                path.write_text(text, encoding="utf-8")
                result = self.run_cli("--check", str(path))
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("OK:", result.stdout)
                self.assertIn(f"ERROR: [bad] {message}", result.stderr)
                self.assertEqual(result.stderr.count("ERROR:"), 1)
                self.assertNotIn("private-dir", result.stderr)
                self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_usable_cwd_values_merge_and_check_unchanged(self) -> None:
        for label, value, present in VALID:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "settings.json"
                path.write_text('{"theme":"day"}', encoding="utf-8")
                server = {"command": "node", "args": ["server.js"]}
                if present:
                    server["cwd"] = value
                result = self.run_cli(
                    json.dumps({"mcpServers": {"demo": server}}), "--merge", str(path)
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                saved = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(saved["mcpServers"]["demo"], server)
                self.assertEqual(saved["theme"], "day")
                check = self.run_cli("--check", str(path))
                self.assertEqual(check.returncode, 0, check.stderr)
                self.assertIn("OK: 1 server(s)", check.stdout)


if __name__ == "__main__":
    unittest.main()
