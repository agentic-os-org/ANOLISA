# SPDX-License-Identifier: Apache-2.0
"""Verify install-hermes config.yaml creation rejects unsupported path types."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


def _run_copy_config_templates(
    root: Path,
    hermes_home: Path,
    install_dir: Path,
    *,
    with_venv: bool = True,
    python_path: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    if with_venv:
        venv_python = install_dir / "venv" / "bin" / "python"
        venv_python.parent.mkdir(parents=True, exist_ok=True)
        if not venv_python.exists():
            venv_python.symlink_to(sys.executable)
    body = SCRIPT.read_text(encoding="utf-8").rstrip()
    assert body.endswith("main"), "install.sh must end in a bare main invocation"
    body = body[: -len("main")]
    extra = (
        f'\nHERMES_HOME="{hermes_home}"\nINSTALL_DIR="{install_dir}"\n'
        + (f'PYTHON_PATH="{python_path}"\n' if python_path is not None else "")
        + "copy_config_templates\n"
    )
    harness = root / "run_copy_config_templates.sh"
    harness.write_text(body + extra, encoding="utf-8")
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
class HermesConfigTemplatePathTests(unittest.TestCase):
    def _setup(self, root: Path) -> tuple[Path, Path]:
        hermes_home = root / "hermes-home"
        install_dir = root / "install-dir"
        install_dir.mkdir()
        (install_dir / "cli-config.yaml.example").write_text("model: qwen-plus\n", encoding="utf-8")
        return hermes_home, install_dir

    def test_creates_private_config_from_template_without_leftovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home, install_dir = self._setup(root)
            res = _run_copy_config_templates(root, hermes_home, install_dir)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            config = hermes_home / "config.yaml"
            self.assertTrue(config.is_file())
            self.assertFalse(config.is_symlink())
            self.assertEqual(config.read_text(encoding="utf-8"), "model: qwen-plus\n")
            self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
            self.assertEqual(list(hermes_home.glob(".config.yaml.*")), [])

    def test_existing_regular_config_and_symlink_are_preserved(self) -> None:
        for label in ("regular_file", "symlink_to_file"):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                hermes_home, install_dir = self._setup(root)
                hermes_home.mkdir()
                config = hermes_home / "config.yaml"
                if label == "regular_file":
                    config.write_text("custom: true\n", encoding="utf-8")
                else:
                    target = root / "dotfiles-config.yaml"
                    target.write_text("custom: true\n", encoding="utf-8")
                    config.symlink_to(target)
                res = _run_copy_config_templates(root, hermes_home, install_dir)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("already exists, keeping it", res.stdout)
                self.assertEqual(config.read_text(encoding="utf-8"), "custom: true\n")
                if label == "symlink_to_file":
                    self.assertTrue(config.is_symlink())

    def test_dangling_config_symlink_is_replaced_without_creating_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home, install_dir = self._setup(root)
            hermes_home.mkdir()
            outside = root / "victim-config.yaml"
            config = hermes_home / "config.yaml"
            config.symlink_to(outside)
            res = _run_copy_config_templates(root, hermes_home, install_dir)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertFalse(outside.exists(), "dangling symlink target must not be created")
            self.assertFalse(config.is_symlink())
            self.assertEqual(config.read_text(encoding="utf-8"), "model: qwen-plus\n")
            self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)

    def test_directory_and_symlink_to_directory_config_are_rejected(self) -> None:
        for label in ("directory", "symlink_to_directory"):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                hermes_home, install_dir = self._setup(root)
                hermes_home.mkdir()
                config = hermes_home / "config.yaml"
                target_dir = root / "config-dir"
                target_dir.mkdir()
                if label == "directory":
                    config.mkdir()
                    (config / "keep.txt").write_text("keep\n", encoding="utf-8")
                else:
                    config.symlink_to(target_dir, target_is_directory=True)
                res = _run_copy_config_templates(root, hermes_home, install_dir)
                self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("expected a regular file, found an unsupported path", res.stdout)
                self.assertEqual(list(hermes_home.glob(".config.yaml.*")), [])
                if label == "directory":
                    self.assertTrue(config.is_dir())
                    self.assertEqual((config / "keep.txt").read_text(encoding="utf-8"), "keep\n")
                else:
                    self.assertTrue(config.is_symlink())
                    self.assertEqual(list(target_dir.iterdir()), [])

    def test_fifo_config_path_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home, install_dir = self._setup(root)
            hermes_home.mkdir()
            config = hermes_home / "config.yaml"
            os.mkfifo(config)
            res = _run_copy_config_templates(root, hermes_home, install_dir)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("expected a regular file, found an unsupported path", res.stdout)
            self.assertTrue(stat.S_ISFIFO(config.lstat().st_mode))

    def test_config_creation_without_python_uses_shell_replace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home, install_dir = self._setup(root)
            curated_bin = root / "no-python-bin"
            curated_bin.mkdir()
            for tool in ("bash", "mkdir", "mktemp", "cat", "chmod", "mv", "rm", "grep", "ls", "cp"):
                for directory in ("/usr/bin", "/bin"):
                    candidate = Path(directory) / tool
                    if candidate.exists() and not (curated_bin / tool).exists():
                        (curated_bin / tool).symlink_to(candidate)
                        break
            res = _run_copy_config_templates(
                root, hermes_home, install_dir,
                with_venv=False, python_path="",
                env={"PATH": str(curated_bin), "HOME": str(root)},
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            config = hermes_home / "config.yaml"
            self.assertEqual(config.read_text(encoding="utf-8"), "model: qwen-plus\n")
            self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
