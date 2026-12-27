# SPDX-License-Identifier: Apache-2.0
"""Verify --no-venv config publishing ignores a stale checkout venv interpreter."""

from __future__ import annotations

import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash")
REAL_PYTHON = shutil.which("python3") or shutil.which("python")


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _interpreter(path: Path, label: str, log: Path, *, broken: bool = False) -> Path:
    if broken:
        return _write_exec(path, f'#!/bin/sh\nprintf "%s\\n" "{label}" >> "{log}"\nexit 127\n')
    return _write_exec(
        path, f'#!/bin/sh\nprintf "%s\\n" "{label}" >> "{log}"\nexec "{REAL_PYTHON}" "$@"\n'
    )


def _function(name: str) -> str:
    source = SCRIPT.read_text(encoding="utf-8")
    start = source.index(f"{name}() {{")
    return source[start : source.index("\n}", start) + 2]


@unittest.skipUnless(BASH and REAL_PYTHON, "requires bash and python3")
class HermesNoVenvConfigPythonTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.install_dir = self.root / "install"
        self.install_dir.mkdir()
        self.log = self.root / "calls.log"

    def _calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def _run_replace(
        self,
        *,
        use_venv: bool,
        venv_broken: bool,
        python_path: str | None,
        path_env: str = "/usr/bin:/bin",
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        _interpreter(
            self.install_dir / "venv" / "bin" / "python", "venv", self.log, broken=venv_broken
        )
        src = self.root / "src.txt"
        dst = self.root / "dst.txt"
        src.write_text("payload\n", encoding="utf-8")
        env = {
            "HOME": str(self.home),
            "PATH": path_env,
            "INSTALL_DIR": str(self.install_dir),
            "USE_VENV": "true" if use_venv else "false",
            "SRC": str(src),
            "DST": str(dst),
        }
        if python_path is not None:
            env["PYTHON_PATH"] = python_path
        script = _function("_replace_env_file") + '\n_replace_env_file "$SRC" "$DST"\n'
        result = subprocess.run(
            [BASH, "-c", script], env=env, capture_output=True, text=True, timeout=10
        )
        return result, dst

    def test_no_venv_uses_python_path_instead_of_stale_venv(self) -> None:
        managed = _interpreter(self.root / "managed" / "python3", "managed", self.log)
        result, dst = self._run_replace(
            use_venv=False, venv_broken=True, python_path=str(managed)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(dst.read_text(encoding="utf-8"), "payload\n")
        self.assertEqual(self._calls(), ["managed"])

    def test_no_venv_ignores_venv_when_python_path_is_unset(self) -> None:
        bin_dir = self.root / "bin"
        _interpreter(bin_dir / "python3", "path", self.log)
        result, dst = self._run_replace(
            use_venv=False,
            venv_broken=False,
            python_path=None,
            path_env=f"{bin_dir}:/usr/bin:/bin",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(dst.read_text(encoding="utf-8"), "payload\n")
        self.assertEqual(self._calls(), ["path"])

    def test_venv_mode_still_prefers_venv_python(self) -> None:
        managed = _interpreter(self.root / "managed" / "python3", "managed", self.log)
        result, dst = self._run_replace(
            use_venv=True, venv_broken=False, python_path=str(managed)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(dst.read_text(encoding="utf-8"), "payload\n")
        self.assertEqual(self._calls(), ["venv"])

    def test_no_venv_copy_config_templates_publishes_files_without_stale_venv(self) -> None:
        _interpreter(
            self.install_dir / "venv" / "bin" / "python", "venv", self.log, broken=True
        )
        managed = _interpreter(self.root / "managed" / "python3", "managed", self.log)
        (self.install_dir / ".env.example").write_text("API_KEY=example\n", encoding="utf-8")
        (self.install_dir / "cli-config.yaml.example").write_text(
            "model: example\n", encoding="utf-8"
        )
        (self.install_dir / "tools").mkdir()
        (self.install_dir / "tools" / "skills_sync.py").write_text("# stub\n", encoding="utf-8")
        hermes_home = self.root / "hermes-home"
        source = SCRIPT.read_text(encoding="utf-8")
        script = source[: source.index("# Helper functions")]
        script += _function("_replace_env_file") + "\n" + _function("copy_config_templates") + "\n"
        script += (
            'log_info() { :; }\nlog_success() { :; }\nlog_warn() { :; }\n'
            'log_error() { echo "$1" >&2; }\n'
            f'HERMES_HOME="{hermes_home}"\nINSTALL_DIR="{self.install_dir}"\n'
            f'PYTHON_PATH="{managed}"\ncopy_config_templates\n'
        )
        result = subprocess.run(
            [BASH, "-c", script, "install.sh", "--no-venv"],
            cwd=self.root,
            env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((hermes_home / ".env").read_text(encoding="utf-8"), "API_KEY=example\n")
        self.assertEqual(
            (hermes_home / "config.yaml").read_text(encoding="utf-8"), "model: example\n"
        )
        self.assertTrue((hermes_home / "SOUL.md").is_file())
        for name in (".env", "config.yaml", "SOUL.md"):
            self.assertEqual(stat.S_IMODE((hermes_home / name).stat().st_mode), 0o600)
        self.assertEqual(self._calls(), ["managed"] * 4)


if __name__ == "__main__":
    unittest.main()
