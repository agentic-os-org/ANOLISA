#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for directory Markdown targets in install-qwenpaw/scripts/setup.sh."""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1] / "ai" / "install-qwenpaw"
SETUP_SCRIPT = SKILL_DIR / "scripts" / "setup.sh"


def _mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _create_stubs(stub_dir: Path) -> None:
    stub_dir.mkdir(parents=True, exist_ok=True)
    stubs = {
        "uv": "#!/usr/bin/env bash\necho 'uv 0.6.0-stub'\n",
        "pgrep": "#!/usr/bin/env bash\nexit 1\n",
        "sleep": "#!/usr/bin/env bash\nexit 0\n",
        "curl": "#!/usr/bin/env bash\nprintf '200'\n",
        "qwenpaw": (
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = "--version" ]; then echo \'qwenpaw 0.1.0-stub\'; exit 0; fi\n'
            "exit 0\n"
        ),
    }
    for name, content in stubs.items():
        path = stub_dir / name
        path.write_text(content, encoding="utf-8", newline="\n")
        path.chmod(0o755)


@unittest.skipUnless(os.name == "posix", "POSIX bash and file modes are required")
class QwenPawMarkdownDirTargetTests(unittest.TestCase):
    def _run_setup(self, home: Path, stubs: Path) -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(home), "PATH": f"{stubs}:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
        return subprocess.run(
            ["bash", str(SETUP_SCRIPT), "sk-newkey", "ding-new", "sec-new", "qwen3-max"],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            preexec_fn=lambda: os.umask(0o022), timeout=30,
        )

    def test_directory_markdown_target_preserves_existing_configs_and_markdowns(self) -> None:
        for blocked_name in ("AGENTS.md", "HEARTBEAT.md"):
            with self.subTest(blocked_name=blocked_name), tempfile.TemporaryDirectory() as td:
                home, stubs = Path(td) / "home", Path(td) / "stubs"
                qwenpaw_dir = home / ".qwenpaw"
                providers = home / ".qwenpaw.secret" / "providers"
                previous = {
                    qwenpaw_dir / "config.json": b'{"channels": {"dingtalk": {"client_id": "keep"}}}\n',
                    providers / "builtin" / "dashscope.json": b'{"api_key": "sk-keep"}\n',
                    providers / "active_model.json": b'{"model": "keep"}\n',
                }
                for path, original in previous.items():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(original)
                    path.chmod(0o600)
                earlier_md = qwenpaw_dir / ("SOUL.md" if blocked_name == "AGENTS.md" else "AGENTS.md")
                earlier_md.write_bytes(b"keep-earlier-markdown\n")
                blocked = qwenpaw_dir / blocked_name
                blocked.mkdir()
                _create_stubs(stubs)

                res = self._run_setup(home, stubs)

                self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn(blocked_name, res.stderr)
                self.assertNotIn("Traceback (most recent call last)", res.stderr)
                self.assertNotIn("config.json 已写入", res.stdout)
                self.assertNotIn("Markdown 文件已复制", res.stdout)
                self.assertTrue(blocked.is_dir() and not blocked.is_symlink())
                self.assertEqual(earlier_md.read_bytes(), b"keep-earlier-markdown\n")
                for path, original in previous.items():
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(_mode_of(path), 0o600)
                    self.assertEqual(list(path.parent.glob(f".{path.name}.*")), [])
                self.assertEqual(list(qwenpaw_dir.glob(f".{blocked_name}.*")), [])

    def test_directory_markdown_target_on_fresh_install_publishes_no_partial_configs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, stubs = Path(td) / "home", Path(td) / "stubs"
            qwenpaw_dir = home / ".qwenpaw"
            (qwenpaw_dir / "SOUL.md").mkdir(parents=True)
            _create_stubs(stubs)

            res = self._run_setup(home, stubs)

            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("SOUL.md", res.stderr)
            self.assertNotIn("Traceback (most recent call last)", res.stderr)
            for path in (
                qwenpaw_dir / "config.json",
                qwenpaw_dir / "AGENTS.md",
                home / ".qwenpaw.secret" / "providers" / "builtin" / "dashscope.json",
                home / ".qwenpaw.secret" / "providers" / "active_model.json",
            ):
                self.assertFalse(path.exists(), f"unexpected partial file: {path}")

    def test_symlink_to_directory_markdown_target_is_replaced_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home, stubs, external_dir = tmp / "home", tmp / "stubs", tmp / "external-dir"
            qwenpaw_dir = home / ".qwenpaw"
            qwenpaw_dir.mkdir(parents=True)
            external_dir.mkdir()
            sentinel = external_dir / "keep.txt"
            sentinel.write_text("DO NOT TOUCH\n", encoding="utf-8")
            target = qwenpaw_dir / "HEARTBEAT.md"
            target.symlink_to(external_dir, target_is_directory=True)
            _create_stubs(stubs)

            res = self._run_setup(home, stubs)

            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertFalse(target.is_symlink())
            self.assertTrue(target.is_file())
            self.assertEqual(target.read_bytes(), (SKILL_DIR / "reference" / "HEARTBEAT.md").read_bytes())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "DO NOT TOUCH\n")


if __name__ == "__main__":
    unittest.main()
