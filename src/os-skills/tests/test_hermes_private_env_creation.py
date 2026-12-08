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

"""Regression tests for private, symlink-safe .env creation in install-hermes."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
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
) -> subprocess.CompletedProcess[str]:
    body = SCRIPT.read_text(encoding="utf-8").rstrip()
    assert body.endswith("main"), "install.sh must end in a bare main invocation"
    body = body[: -len("main")]
    harness = root / "run_copy_config_templates.sh"
    harness.write_text(
        body
        + f'\nHERMES_HOME="{hermes_home}"\n'
        + f'INSTALL_DIR="{install_dir}"\n'
        + "copy_config_templates\n",
        encoding="utf-8",
    )
    return subprocess.run(
        ["bash", str(harness)],
        capture_output=True,
        text=True,
        encoding="utf-8",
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
            env_link = hermes_home / ".env"
            env_link.symlink_to(dotfiles_env)

            res = _run_copy_config_templates(root, hermes_home, install_dir)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            self.assertTrue(env_link.is_symlink())
            self.assertEqual(
                dotfiles_env.read_text(encoding="utf-8"),
                "TELEGRAM_BOT_TOKEN=real-secret\n",
            )


if __name__ == "__main__":
    unittest.main()
