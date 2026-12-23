# SPDX-License-Identifier: Apache-2.0
"""Verify install-hermes reports config template staging failures instead of aborting silently."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
MKTEMP = shutil.which("mktemp") or "/usr/bin/mktemp"


def _run_with_mktemp_failure(
    root: Path, hermes_home: Path, install_dir: Path, failing_suffix: str
) -> subprocess.CompletedProcess[str]:
    venv_python = install_dir / "venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True, exist_ok=True)
    if not venv_python.exists():
        venv_python.symlink_to(sys.executable)
    stub_bin = root / "stub-bin"
    stub_bin.mkdir()
    mktemp_stub = stub_bin / "mktemp"
    mktemp_stub.write_text(
        "#!/bin/sh\n"
        f'case "$1" in *{failing_suffix}) exit 1 ;; esac\n'
        f'exec "{MKTEMP}" "$@"\n',
        encoding="utf-8",
    )
    mktemp_stub.chmod(0o755)
    body = SCRIPT.read_text(encoding="utf-8").rstrip()
    assert body.endswith("main"), "install.sh must end in a bare main invocation"
    body = body[: -len("main")]
    harness = root / "run_copy_config_templates.sh"
    harness.write_text(
        body
        + f'\nHERMES_HOME="{hermes_home}"\nINSTALL_DIR="{install_dir}"\ncopy_config_templates\n',
        encoding="utf-8",
    )
    env = dict(os.environ, PATH=f"{stub_bin}:{os.environ['PATH']}")
    return subprocess.run(
        ["bash", str(harness)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        preexec_fn=lambda: os.umask(0o022),
        timeout=30,
    )


@unittest.skipUnless(os.name == "posix", "POSIX bash and file modes are required")
class HermesConfigStagingFailureTests(unittest.TestCase):
    def _setup(self, root: Path) -> tuple[Path, Path]:
        hermes_home = root / "hermes-home"
        install_dir = root / "install-dir"
        install_dir.mkdir()
        (install_dir / "cli-config.yaml.example").write_text("model: qwen-plus\n", encoding="utf-8")
        return hermes_home, install_dir

    def test_config_mktemp_failure_reports_error_instead_of_silent_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home, install_dir = self._setup(root)
            res = _run_with_mktemp_failure(root, hermes_home, install_dir, ".config.yaml.XXXXXX")
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("Could not stage a private config.yaml file", res.stdout)
            self.assertEqual(list(hermes_home.glob(".config.yaml.*")), [])
            self.assertFalse((hermes_home / "config.yaml").exists())

    def test_soul_mktemp_failure_reports_error_instead_of_silent_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home, install_dir = self._setup(root)
            res = _run_with_mktemp_failure(root, hermes_home, install_dir, ".SOUL.md.XXXXXX")
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("Could not stage a private SOUL.md file", res.stdout)
            self.assertEqual(list(hermes_home.glob(".SOUL.md.*")), [])
            self.assertFalse((hermes_home / "SOUL.md").exists())
            self.assertTrue((hermes_home / "config.yaml").is_file())

    def test_env_mktemp_failure_still_reports_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home, install_dir = self._setup(root)
            res = _run_with_mktemp_failure(root, hermes_home, install_dir, ".env.XXXXXX")
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("Could not stage a private .env file", res.stdout)
            self.assertFalse((hermes_home / ".env").exists())

    def test_config_mktemp_failure_keeps_existing_env_and_skips_soul(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home, install_dir = self._setup(root)
            hermes_home.mkdir()
            env_file = hermes_home / ".env"
            env_file.write_text("TELEGRAM_BOT_TOKEN=real-token\n", encoding="utf-8")
            env_file.chmod(0o600)
            res = _run_with_mktemp_failure(root, hermes_home, install_dir, ".config.yaml.XXXXXX")
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("Could not stage a private config.yaml file", res.stdout)
            self.assertEqual(env_file.read_text(encoding="utf-8"), "TELEGRAM_BOT_TOKEN=real-token\n")
            self.assertFalse((hermes_home / "SOUL.md").exists())

    def test_soul_mktemp_failure_keeps_existing_config_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home, install_dir = self._setup(root)
            hermes_home.mkdir()
            (hermes_home / ".env").write_text("EXISTING=1\n", encoding="utf-8")
            (hermes_home / "config.yaml").write_text("custom: true\n", encoding="utf-8")
            res = _run_with_mktemp_failure(root, hermes_home, install_dir, ".SOUL.md.XXXXXX")
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("Could not stage a private SOUL.md file", res.stdout)
            self.assertEqual((hermes_home / ".env").read_text(encoding="utf-8"), "EXISTING=1\n")
            self.assertEqual((hermes_home / "config.yaml").read_text(encoding="utf-8"), "custom: true\n")


if __name__ == "__main__":
    unittest.main()
