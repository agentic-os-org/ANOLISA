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

"""Regression tests for private .env setup and upgrades in install-hermes."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from itertools import product
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-hermes"
    / "scripts"
    / "install.sh"
)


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
        f'\nHERMES_HOME="{hermes_home}"\n'
        + f'INSTALL_DIR="{install_dir}"\n'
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
class TestHermesPrivateEnvCreation(unittest.TestCase):
    def test_env_from_template_is_created_0600_with_no_leftover_staging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            install_dir = root / "install-dir"
            install_dir.mkdir()
            template = install_dir / ".env.example"
            template.write_text("OPENAI_API_KEY=\nTELEGRAM_BOT_TOKEN=\n", encoding="utf-8")
            template.chmod(0o644)

            res = _run_copy_config_templates(root, hermes_home, install_dir)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            env_file = hermes_home / ".env"
            self.assertTrue(env_file.is_file())
            self.assertFalse(env_file.is_symlink())
            self.assertEqual(
                env_file.read_text(encoding="utf-8"),
                "OPENAI_API_KEY=\nTELEGRAM_BOT_TOKEN=\n",
            )
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
            self.assertEqual(list(hermes_home.glob(".env.*")), [])

    def test_empty_env_without_template_is_created_0600(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            install_dir = root / "install-dir"
            install_dir.mkdir()

            res = _run_copy_config_templates(root, hermes_home, install_dir)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            env_file = hermes_home / ".env"
            self.assertTrue(env_file.is_file())
            self.assertFalse(env_file.is_symlink())
            self.assertEqual(env_file.read_text(encoding="utf-8"), "")
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
            self.assertEqual(list(hermes_home.glob(".env.*")), [])

    def test_dangling_env_symlink_is_replaced_without_creating_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            hermes_home.mkdir()
            install_dir = root / "install-dir"
            install_dir.mkdir()
            (install_dir / ".env.example").write_text("API_KEY=\n", encoding="utf-8")

            outside_target = root / "victim.env"
            env_link = hermes_home / ".env"
            env_link.symlink_to(outside_target)

            res = _run_copy_config_templates(root, hermes_home, install_dir)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            self.assertFalse(
                outside_target.exists(),
                "copy_config_templates must not follow a dangling .env symlink",
            )
            self.assertFalse(env_link.is_symlink())
            self.assertEqual(env_link.read_text(encoding="utf-8"), "API_KEY=\n")
            self.assertEqual(stat.S_IMODE(env_link.stat().st_mode), 0o600)

    def test_directory_env_symlink_is_replaced_without_writing_to_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            hermes_home.mkdir()
            install_dir = root / "install-dir"
            install_dir.mkdir()
            (install_dir / ".env.example").write_text("TEMPLATE=1\n", encoding="utf-8")

            target_dir = root / "directory-target"
            target_dir.mkdir()
            env_file = hermes_home / ".env"
            env_file.symlink_to(target_dir, target_is_directory=True)

            res = _run_copy_config_templates(root, hermes_home, install_dir)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            self.assertEqual(list(target_dir.iterdir()), [])
            self.assertEqual(list(hermes_home.glob(".env.*")), [])
            self.assertTrue(env_file.is_file())
            self.assertFalse(env_file.is_symlink())
            self.assertEqual(env_file.read_text(encoding="utf-8"), "TEMPLATE=1\n")
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)

    def test_directory_env_symlink_is_replaced_without_venv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            hermes_home.mkdir()
            install_dir = root / "install-dir"
            install_dir.mkdir()
            (install_dir / ".env.example").write_text("NO_VENV=1\n", encoding="utf-8")

            target_dir = root / "directory-target"
            target_dir.mkdir()
            env_file = hermes_home / ".env"
            env_file.symlink_to(target_dir, target_is_directory=True)

            res = _run_copy_config_templates(
                root,
                hermes_home,
                install_dir,
                with_venv=False,
                python_path=sys.executable,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            self.assertEqual(list(target_dir.iterdir()), [])
            self.assertEqual(list(hermes_home.glob(".env.*")), [])
            self.assertTrue(env_file.is_file())
            self.assertFalse(env_file.is_symlink())
            self.assertEqual(env_file.read_text(encoding="utf-8"), "NO_VENV=1\n")
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)

    def test_directory_env_symlink_is_replaced_via_shell_fallback_without_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            hermes_home.mkdir()
            install_dir = root / "install-dir"
            install_dir.mkdir()
            (install_dir / ".env.example").write_text("FALLBACK=1\n", encoding="utf-8")

            curated_bin = root / "no-python-bin"
            curated_bin.mkdir()
            for tool in ("bash", "mkdir", "mktemp", "cat", "chmod", "mv", "rm", "grep", "ls", "cp"):
                for directory in ("/usr/bin", "/bin"):
                    candidate = Path(directory) / tool
                    if candidate.exists() and not (curated_bin / tool).exists():
                        (curated_bin / tool).symlink_to(candidate)
                        break

            target_dir = root / "directory-target"
            target_dir.mkdir()
            env_file = hermes_home / ".env"
            env_file.symlink_to(target_dir, target_is_directory=True)

            res = _run_copy_config_templates(
                root,
                hermes_home,
                install_dir,
                with_venv=False,
                python_path="",
                env={"PATH": str(curated_bin), "HOME": str(root)},
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            self.assertEqual(list(target_dir.iterdir()), [])
            self.assertEqual(list(hermes_home.glob(".env.*")), [])
            self.assertTrue(env_file.is_file())
            self.assertFalse(env_file.is_symlink())
            self.assertEqual(env_file.read_text(encoding="utf-8"), "FALLBACK=1\n")
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)

    def test_concurrent_creation_preserves_the_new_path(self) -> None:
        names = (".env", "config.yaml", "SOUL.md")
        for name, backend, kind in product(names, ("python", "mv", "portable"), ("file", "dir")):
            with self.subTest((name, backend, kind)), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                home, install, tools = root / "home", root / "install", root / "bin"
                for directory in (home, install, tools):
                    directory.mkdir()
                for sibling in names:
                    if sibling != name:
                        (home / sibling).touch(mode=0o600)
                (install / "cli-config.yaml.example").write_bytes(b"model: demo\n")
                for tool in ("bash", "mkdir", "mktemp", "cat", "chmod", "stat", "rm", "grep"):
                    (tools / tool).symlink_to(shutil.which(tool))
                # Start the second writer after staging and run the real publisher.
                with_venv = backend == "python"
                publisher = install / "venv/bin/python" if with_venv else tools / "mv"
                publisher.parent.mkdir(parents=True, exist_ok=True)
                publisher.write_text(
                    "#!/bin/sh\nset -e\n"
                    'if [ "$1" = --version ]; then\n'
                    '    [ "$BACKEND" != portable ] || exit 1\n'
                    'elif [ ! -e "$DEST" ]; then\n'
                    '    if [ "$KIND" = dir ]; then mkdir "$DEST"\n'
                    '    else printf personal > "$DEST"; fi\n'
                    'fi\nexec "$REAL" "$@"\n',
                    encoding="utf-8",
                )
                publisher.chmod(0o755)
                dest = home / name
                result = _run_copy_config_templates(
                    root,
                    home,
                    install,
                    with_venv=with_venv,
                    python_path="",
                    env={
                        "HOME": str(root),
                        "PATH": str(tools),
                        "DEST": str(dest),
                        "KIND": kind,
                        "BACKEND": backend,
                        "REAL": sys.executable if with_venv else shutil.which("mv"),
                    },
                )
                self.assertNotEqual(result.returncode, 0)
                if kind == "dir":
                    self.assertEqual(list(dest.iterdir()), [])
                else:
                    self.assertEqual(dest.read_bytes(), b"personal")
                self.assertFalse(list(home.glob(f".{name.lstrip('.')}.*")))
                self.assertNotIn("Traceback", result.stderr)

    def test_existing_regular_env_only_loses_group_and_other_permissions(self) -> None:
        for mode in (0o644, 0o640, 0o666, 0o444, 0o601, 0o600, 0o400):
            with self.subTest(mode=oct(mode)), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                hermes_home = root / "hermes-home"
                hermes_home.mkdir()
                install_dir = root / "install-dir"
                install_dir.mkdir()
                (install_dir / ".env.example").write_text("TEMPLATE=1\n", encoding="utf-8")
                env_file = hermes_home / ".env"
                env_file.write_text("EXISTING=1\n", encoding="utf-8")
                env_file.chmod(mode)

                res = _run_copy_config_templates(root, hermes_home, install_dir)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

                self.assertEqual(env_file.read_text(encoding="utf-8"), "EXISTING=1\n")
                self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), mode & 0o700)
                self.assertEqual("Restricted permissions" in res.stdout, bool(mode & 0o077))

    def test_existing_env_directory_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            env_dir = hermes_home / ".env"
            env_dir.mkdir(parents=True)
            existing_file = env_dir / "user-file"
            existing_file.write_text("keep me\n", encoding="utf-8")
            install_dir = root / "install-dir"
            install_dir.mkdir()
            (install_dir / ".env.example").write_text("TEMPLATE=1\n", encoding="utf-8")

            res = _run_copy_config_templates(root, hermes_home, install_dir)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("expected a regular file", res.stdout)

            self.assertTrue(env_dir.is_dir())
            self.assertEqual(list(env_dir.iterdir()), [existing_file])
            self.assertEqual(existing_file.read_text(encoding="utf-8"), "keep me\n")
            self.assertEqual(list(hermes_home.glob(".env.*")), [])

    def test_existing_env_and_valid_symlink_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            hermes_home.mkdir()
            install_dir = root / "install-dir"
            install_dir.mkdir()
            (install_dir / ".env.example").write_text("TEMPLATE=1\n", encoding="utf-8")

            dotfiles_env = root / "dotfiles.env"
            dotfiles_env.write_text("TELEGRAM_BOT_TOKEN=real-secret\n", encoding="utf-8")
            dotfiles_env.chmod(0o644)
            env_link = hermes_home / ".env"
            env_link.symlink_to(dotfiles_env)

            res = _run_copy_config_templates(root, hermes_home, install_dir)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            self.assertTrue(env_link.is_symlink())
            self.assertEqual(env_link.readlink(), dotfiles_env)
            self.assertEqual(stat.S_IMODE(dotfiles_env.stat().st_mode), 0o644)
            self.assertNotIn("Restricted permissions", res.stdout)
            self.assertEqual(
                dotfiles_env.read_text(encoding="utf-8"),
                "TELEGRAM_BOT_TOKEN=real-secret\n",
            )

    def test_directory_config_and_soul_symlinks_are_replaced_without_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            hermes_home.mkdir()
            install_dir = root / "install-dir"
            install_dir.mkdir()
            (install_dir / "cli-config.yaml.example").write_text(
                "model: fallback\n", encoding="utf-8"
            )

            curated_bin = root / "curated-bin"
            curated_bin.mkdir()
            for tool in ("bash", "mkdir", "mktemp", "cat", "chmod", "mv", "rm", "grep", "ls", "cp"):
                resolved = Path("/usr/bin") / tool
                if not resolved.exists():
                    resolved = Path("/bin") / tool
                if resolved.exists():
                    (curated_bin / tool).symlink_to(resolved)

            config_target = root / "cfg-target"
            soul_target = root / "soul-target"
            config_target.mkdir()
            soul_target.mkdir()
            config_file = hermes_home / "config.yaml"
            soul_file = hermes_home / "SOUL.md"
            config_file.symlink_to(config_target, target_is_directory=True)
            soul_file.symlink_to(soul_target, target_is_directory=True)

            res = _run_copy_config_templates(
                root,
                hermes_home,
                install_dir,
                with_venv=False,
                python_path="",
                env={"PATH": str(curated_bin), "HOME": str(root)},
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(list(config_target.iterdir()), [])
            self.assertEqual(list(soul_target.iterdir()), [])
            self.assertTrue(config_file.is_file() and not config_file.is_symlink())
            self.assertTrue(soul_file.is_file() and not soul_file.is_symlink())
            self.assertEqual(config_file.read_text(encoding="utf-8"), "model: fallback\n")
            self.assertIn("# Hermes Agent Persona", soul_file.read_text(encoding="utf-8"))
            self.assertEqual(stat.S_IMODE(config_file.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(soul_file.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
