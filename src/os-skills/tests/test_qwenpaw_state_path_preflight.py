#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""State path preflight tests for install-qwenpaw setup.sh.

setup.sh validated ~/.qwenpaw/qwenpaw.log and qwenpaw.pid only in step 6,
after uv/QwenPaw installation, ~/.bashrc updates, and config publishing, and
accepted an unwritable or non-regular log file. The checks now run before any
side effect and reject a log that is not a writable regular file.
"""
from __future__ import annotations

import os
import socket
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SETUP_SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "install-qwenpaw" / "scripts" / "setup.sh"
API_KEY = "sk-" + "state-path-fixture"
CLIENT_ID = "ding-state-id"
CLIENT_SECRET = "state-secret-value"


def _exec(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)


def _stubs(stub_dir: Path, trace: Path) -> None:
    stub_dir.mkdir(parents=True, exist_ok=True)
    _exec(stub_dir / "uv", f'printf "uv:%s\\n" "$*" >> "{trace}"\n'
          'if [ "${1:-}" = "--version" ]; then echo "uv 0.6.0-stub"; exit 0; fi\nexit 0')
    _exec(stub_dir / "sleep", "exit 0")
    _exec(stub_dir / "curl", 'printf "200"')
    _exec(stub_dir / "qwenpaw", f'printf "qwenpaw:%s\\n" "$*" >> "{trace}"\n'
          'if [ "${1:-}" = "--version" ]; then echo "qwenpaw 0.1.0-stub"; exit 0; fi\nexit 0')


def _seed(home: Path) -> dict[Path, tuple[bytes, int]]:
    qwenpaw_dir = home / ".qwenpaw"
    providers = home / ".qwenpaw.secret" / "providers"
    seeded = {
        qwenpaw_dir / "config.json": (b'{"channels": {"dingtalk": {"client_id": "keep"}}}\n', 0o600),
        providers / "builtin" / "dashscope.json": (b'{"api_key": "sk-keep"}\n', 0o600),
        qwenpaw_dir / "AGENTS.md": (b"keep-agents\n", 0o644),
        qwenpaw_dir / "SOUL.md": (b"keep-soul\n", 0o644),
    }
    for path, (content, mode) in seeded.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(mode)
    return seeded


def _snapshot(seeded: dict[Path, tuple[bytes, int]]) -> dict[Path, tuple[bytes, int]]:
    return {path: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) for path in seeded}


class QwenPawStatePathPreflightTests(unittest.TestCase):
    def _run(self, home: Path, stubs: Path) -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(home), "PATH": f"{stubs}:/usr/local/bin:/usr/bin:/bin",
               "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.run(
            ["bash", str(SETUP_SCRIPT), API_KEY, CLIENT_ID, CLIENT_SECRET],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
        )

    def _assert_rejected(self, home: Path, stubs: Path, trace: Path,
                         seeded: dict[Path, tuple[bytes, int]], expected: str) -> None:
        before = _snapshot(seeded)
        res = self._run(home, stubs)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(expected, res.stderr)
        self.assertNotIn("Traceback (most recent call last)", res.stderr)
        self.assertNotIn("[1/6]", res.stdout)
        self.assertEqual(_snapshot(seeded), before)
        self.assertFalse(trace.exists(), "no uv/qwenpaw command may run before preflight passes")
        for path in (home / ".qwenpaw" / "media", home / ".qwenpaw" / "active_skills",
                     home / ".qwenpaw" / "customized_skills", home / ".bashrc"):
            self.assertFalse(path.exists(), f"unexpected side effect: {path}")

    def test_invalid_state_paths_rejected_before_side_effects(self) -> None:
        for name in ("qwenpaw.log", "qwenpaw.pid"):
            for kind in ("symlink-file", "symlink-dir", "directory"):
                with self.subTest(name=name, kind=kind), tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    home, stubs, trace = root / "home", root / "stubs", root / "trace"
                    seeded = _seed(home)
                    _stubs(stubs, trace)
                    path = home / ".qwenpaw" / name
                    if kind == "directory":
                        path.mkdir()
                    else:
                        target = root / f"external-{name}"
                        if kind == "symlink-file":
                            target.write_text("DO NOT TOUCH\n", encoding="utf-8")
                        else:
                            target.mkdir()
                            (target / "keep.txt").write_text("KEEP\n", encoding="utf-8")
                        path.symlink_to(target, target_is_directory=(kind == "symlink-dir"))
                    self._assert_rejected(home, stubs, trace, seeded, name)
                    if kind == "directory":
                        self.assertTrue(path.is_dir() and not path.is_symlink())
                    elif kind == "symlink-file":
                        self.assertEqual(target.read_text(encoding="utf-8"), "DO NOT TOUCH\n")
                    else:
                        self.assertEqual((target / "keep.txt").read_text(encoding="utf-8"), "KEEP\n")

    def test_non_regular_log_rejected(self) -> None:
        for kind in ("fifo", "socket"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                home, stubs, trace = root / "home", root / "stubs", root / "trace"
                home.mkdir()
                _stubs(stubs, trace)
                log = home / ".qwenpaw" / "qwenpaw.log"
                log.parent.mkdir(parents=True)
                if kind == "fifo":
                    os.mkfifo(log)
                else:
                    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    self.addCleanup(sock.close)
                    sock.bind(str(log))
                self._assert_rejected(home, stubs, trace, {}, "普通文件")
                mode = log.stat().st_mode
                self.assertTrue(stat.S_ISFIFO(mode) if kind == "fifo" else stat.S_ISSOCK(mode))

    @unittest.skipIf(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        "Permission-based case requires a non-root POSIX process",
    )
    def test_unwritable_log_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, stubs, trace = root / "home", root / "stubs", root / "trace"
            home.mkdir()
            _stubs(stubs, trace)
            log = home / ".qwenpaw" / "qwenpaw.log"
            log.parent.mkdir(parents=True)
            log.write_text("OLD LOG\n", encoding="utf-8")
            log.chmod(0o444)
            self._assert_rejected(home, stubs, trace, {}, "不可写")
            self.assertEqual(log.read_text(encoding="utf-8"), "OLD LOG\n")

    def test_writable_or_missing_log_proceeds(self) -> None:
        for label, mode in (("missing", None), ("0600", 0o600), ("0644", 0o644), ("0200", 0o200)):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                home, stubs, trace = root / "home", root / "stubs", root / "trace"
                home.mkdir()
                _stubs(stubs, trace)
                log = home / ".qwenpaw" / "qwenpaw.log"
                if mode is not None:
                    log.parent.mkdir(parents=True)
                    log.write_text("OLD\n", encoding="utf-8")
                    log.chmod(mode)
                res = self._run(home, stubs)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertTrue(log.is_file() and not log.is_symlink())
                self.assertTrue((home / ".qwenpaw" / "config.json").is_file())
                self.assertIn("qwenpaw:app", trace.read_text(encoding="utf-8"))
                pid_file = home / ".qwenpaw" / "qwenpaw.pid"
                self.assertTrue(pid_file.is_file() and not pid_file.is_symlink())
                self.assertEqual(stat.S_IMODE(pid_file.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
