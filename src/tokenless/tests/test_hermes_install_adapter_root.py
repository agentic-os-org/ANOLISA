#!/usr/bin/env python3
"""Hermes installer must accept a relative adapter root containing spaces."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_INSTALL = _REPO_ROOT / "adapters" / "tokenless" / "hermes" / "scripts" / "install.sh"


class HermesInstallAdapterRootTests(unittest.TestCase):
    def _install(self, cwd: Path, adapter_root: str, env: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(_INSTALL)],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
        )

    def test_relative_adapter_root_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "adapter root" / "hermes"
            source.mkdir(parents=True)
            (source / "plugin.yaml").write_text("name: tokenless\n", encoding="utf-8")
            (source / "__init__.py").write_text("# plugin\n", encoding="utf-8")
            hermes_home = root / "hermes home"
            env = dict(os.environ)
            env.update({
                "ANOLISA_ADAPTER_DIR": "./adapter root",
                "HERMES_HOME": str(hermes_home),
                "ANOLISA_DRY_RUN": "0",
                "PATH": "/usr/bin:/bin",
            })
            result = self._install(root, "./adapter root", env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            for name in ("plugin.yaml", "__init__.py"):
                link = hermes_home / "plugins" / "tokenless" / name
                self.assertTrue(link.is_symlink(), f"{link} is not a symlink")
                self.assertEqual(link.resolve(), (source / name).resolve())

    def test_absolute_adapter_root_still_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "adapter" / "hermes"
            source.mkdir(parents=True)
            (source / "plugin.yaml").write_text("name: tokenless\n", encoding="utf-8")
            (source / "__init__.py").write_text("# plugin\n", encoding="utf-8")
            hermes_home = root / "hermes-home"
            env = dict(os.environ)
            env.update({
                "ANOLISA_ADAPTER_DIR": str(source.parent),
                "HERMES_HOME": str(hermes_home),
                "ANOLISA_DRY_RUN": "0",
                "PATH": "/usr/bin:/bin",
            })
            result = self._install(root, str(source.parent), env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            link = hermes_home / "plugins" / "tokenless" / "plugin.yaml"
            self.assertEqual(link.resolve(), (source / "plugin.yaml").resolve())


if __name__ == "__main__":
    unittest.main()
