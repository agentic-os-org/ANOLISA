# SPDX-License-Identifier: Apache-2.0
"""Config paths whose "." or ".." the OS cannot follow must not reach a write.

realpath() collapses "missing/..", "file/.." and a final "." as text, but
open() fails on them. merge() used to write to the collapsed path while it
read the original one, so it saw no settings and replaced the real file.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"
PAYLOAD = json.dumps({"mcpServers": {"added": {"command": "uvx"}}})
EXISTING = b'{"theme": "dark", "mcpServers": {"keep": {"command": "npx"}}}\n'
NOT_A_DIRECTORY = "ERROR: Config path goes through a missing directory or a file: "
NOT_A_FILE = "ERROR: Config path must be a file path, not a directory: "


def _run(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *args],
        cwd=cwd,
        env={"PATH": os.defpath, "HOME": str(cwd), "XDG_CACHE_HOME": str(cwd / "cache")},
        capture_output=True,
        check=False,
        encoding="utf-8",
        timeout=10,
    )


class DotSegmentPathTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "valid").mkdir()
        (self.root / "file").write_bytes(b"not a directory")
        self.config = self.root / "settings.json"
        self.config.write_bytes(EXISTING)
        (self.root / "settings.json.bak").write_bytes(b"older backup")

    def snapshot(self) -> dict:
        return {
            str(path.relative_to(self.root)): path.read_bytes() if path.is_file() else None
            for path in sorted(self.root.rglob("*"))
        }

    def assert_rejected(self, result, message: str, path: str, before: dict) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn(message + path, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        # Same names and bytes: no write, backup, lock, staging file or directory.
        self.assertEqual(self.snapshot(), before)

    def test_merge_rejects_paths_the_os_cannot_follow(self) -> None:
        sep = os.sep
        cases = [
            (f"missing{sep}..{sep}settings.json", NOT_A_DIRECTORY),
            (f"file{sep}..{sep}settings.json", NOT_A_DIRECTORY),
            (f"valid{sep}missing{sep}..{sep}..{sep}settings.json", NOT_A_DIRECTORY),
            (f"settings.json{sep}.", NOT_A_FILE),
            (f"settings.json{sep}..", NOT_A_FILE),
            (f"valid{sep}..", NOT_A_FILE),
            (".", NOT_A_FILE),
            ("..", NOT_A_FILE),
        ]
        for prefix in ("", str(self.root) + sep):
            for name, message in cases:
                path = prefix + name
                with self.subTest(path=path):
                    before = self.snapshot()
                    result = _run(self.root, PAYLOAD, "--merge", path)
                    self.assert_rejected(result, message, path, before)

    def test_check_rejects_the_same_paths(self) -> None:
        sep = os.sep
        for name, message in (
            (f"missing{sep}..{sep}settings.json", NOT_A_DIRECTORY),
            (f"file{sep}..{sep}settings.json", NOT_A_DIRECTORY),
            (f"settings.json{sep}.", NOT_A_FILE),
        ):
            with self.subTest(path=name):
                before = self.snapshot()
                self.assert_rejected(_run(self.root, "--check", name), message, name, before)

    @unittest.skipIf(
        os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "Requires non-root POSIX permissions",
    )
    def test_symlink_to_unsearchable_directory_before_dot_is_rejected(self) -> None:
        blocked = self.root / "blocked"
        blocked.mkdir()
        self.addCleanup(lambda: blocked.chmod(0o755))
        blocked.chmod(0o000)
        (self.root / "link").symlink_to(blocked, target_is_directory=True)
        name = os.path.join("link", ".", "settings.json")
        result = _run(self.root, PAYLOAD, "--merge", name)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn(NOT_A_DIRECTORY + name, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.config.read_bytes(), EXISTING)
        self.assertEqual((self.root / "settings.json.bak").read_bytes(), b"older backup")

    def test_paths_the_os_can_follow_still_merge(self) -> None:
        sep = os.sep
        for name in (
            f"valid{sep}..{sep}settings.json",
            f".{sep}settings.json",
            f"valid{sep}.{sep}..{sep}settings.json",
            str(self.root / "valid" / ".." / "settings.json"),
        ):
            with self.subTest(path=name):
                self.config.write_bytes(EXISTING)
                result = _run(self.root, PAYLOAD, "--merge", name)
                self.assertEqual(result.returncode, 0, result.stderr)
                saved = json.loads(self.config.read_text(encoding="utf-8"))
                self.assertEqual(saved["theme"], "dark")
                self.assertEqual(sorted(saved["mcpServers"]), ["added", "keep"])
                self.assertEqual(_run(self.root, "--check", name).returncode, 0)

    def test_missing_directories_are_still_created(self) -> None:
        name = os.path.join("new", "nested", "settings.json")
        result = _run(self.root, PAYLOAD, "--merge", name)
        self.assertEqual(result.returncode, 0, result.stderr)
        saved = json.loads((self.root / name).read_text(encoding="utf-8"))
        self.assertEqual(list(saved["mcpServers"]), ["added"])

    def test_symlinked_directory_before_dot_dot_follows_the_link(self) -> None:
        elsewhere = self.root / "elsewhere"
        (elsewhere / "inner").mkdir(parents=True)
        target = elsewhere / "settings.json"
        target.write_bytes(EXISTING)
        try:
            (self.root / "link").symlink_to(elsewhere / "inner", target_is_directory=True)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        name = os.path.join("link", "..", "settings.json")
        result = _run(self.root, PAYLOAD, "--merge", name)
        self.assertEqual(result.returncode, 0, result.stderr)
        # Like open(), ".." after a link leaves the link's target directory.
        saved = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(sorted(saved["mcpServers"]), ["added", "keep"])
        self.assertEqual(self.config.read_bytes(), EXISTING)

    def test_blank_and_nul_dot_paths_fail_without_modifying_workspace(self) -> None:
        import importlib.util, io
        from contextlib import redirect_stderr, redirect_stdout

        before = self.snapshot()
        for bad_path in ("", "   ", "\t\n"):
            for args in ((PAYLOAD, "--merge", bad_path), ("--check", bad_path)):
                with self.subTest(args=args):
                    result = _run(self.root, *args)
                    self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                    self.assertIn("ERROR: Config path is required", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(self.snapshot(), before)

        spec = importlib.util.spec_from_file_location("validate_mcp_dot_nul", SCRIPT)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        nul_dot = os.path.join(str(self.root), "valid", "..", "a\x00b.json")
        for fn, call_args in ((module.merge, (PAYLOAD, nul_dot)), (module.check, (nul_dot,))):
            with self.subTest(fn=fn.__name__):
                stderr = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                    fn(*call_args)
                self.assertEqual(raised.exception.code, 1)
                self.assertIn("ERROR: Config path must not contain NUL bytes", stderr.getvalue())
                self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
