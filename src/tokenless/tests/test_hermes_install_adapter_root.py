#!/usr/bin/env python3
"""Hermes installer must accept a relative adapter root containing spaces."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_INSTALL = _REPO_ROOT / "adapters" / "tokenless" / "hermes" / "scripts" / "install.sh"


def _make_source(root: Path, adapter_name: str) -> Path:
    source = root / adapter_name / "hermes"
    source.mkdir(parents=True)
    (source / "plugin.yaml").write_text("name: tokenless\n", encoding="utf-8")
    (source / "__init__.py").write_text("# plugin\n", encoding="utf-8")
    return source


class HermesInstallAdapterRootTests(unittest.TestCase):
    def _env(self, root: Path, adapter_root: str, hermes_home: Path) -> dict:
        # Pin HOME and HERMES_BIN so a hermes CLI on the host is never run.
        env = dict(os.environ)
        env.pop("CDPATH", None)
        env.update({
            "ANOLISA_ADAPTER_DIR": adapter_root,
            "HERMES_HOME": str(hermes_home),
            "HERMES_BIN": str(root / "no-hermes"),
            "HOME": str(root / "home"),
            "ANOLISA_DRY_RUN": "0",
            "PATH": "/usr/bin:/bin",
        })
        return env

    def _install(self, cwd: Path, env: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(_INSTALL)],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
        )

    def _assert_linked(self, hermes_home: Path, source: Path) -> None:
        for name in ("plugin.yaml", "__init__.py"):
            link = hermes_home / "plugins" / "tokenless" / name
            self.assertTrue(link.is_symlink(), f"{link} is not a symlink")
            self.assertEqual(link.resolve(), (source / name).resolve())

    def test_relative_adapter_root_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _make_source(root, "adapter root")
            hermes_home = root / "hermes home"
            env = self._env(root, "./adapter root", hermes_home)
            result = self._install(root, env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self._assert_linked(hermes_home, source)

    def test_bare_relative_root_ignores_cdpath(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _make_source(root, "adapterroot")
            decoy = root / "decoy"
            (decoy / "adapterroot" / "hermes").mkdir(parents=True)
            hermes_home = root / "hermes-home"
            env = self._env(root, "adapterroot", hermes_home)
            env["CDPATH"] = str(decoy)
            result = self._install(root, env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self._assert_linked(hermes_home, source)

    def test_missing_relative_root_keeps_installer_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self._env(root, "./nope", root / "hermes-home")
            result = self._install(root, env)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("Plugin source not found", result.stderr)
            self.assertIn("[tokenless]", result.stdout)

    def test_absolute_adapter_root_still_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = _make_source(root, "adapter")
            hermes_home = root / "hermes-home"
            env = self._env(root, str(source.parent), hermes_home)
            result = self._install(root, env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self._assert_linked(hermes_home, source)


if __name__ == "__main__":
    unittest.main()
