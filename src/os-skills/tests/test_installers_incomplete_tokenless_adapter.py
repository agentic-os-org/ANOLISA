#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Incomplete tokenless adapters must not hide a later complete adapter."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = {
    "claude": (
        ROOT / "ai/install-claude-code/scripts/install-claude-code.sh",
        "claude-code/scripts/install.sh",
    ),
    "hermes": (
        ROOT / "ai/install-hermes/scripts/install.sh",
        "hermes/scripts/install.sh",
    ),
}
BASH = shutil.which("bash")


def _extract_function(source: str, name: str) -> str:
    start = source.index(f"{name}() {{")
    return source[start : source.index("\n}", start) + 2]


@unittest.skipUnless(os.name == "posix" and BASH, "requires POSIX bash")
class IncompleteTokenlessAdapterTests(unittest.TestCase):
    def _adapter(
        self,
        path: Path,
        installer: str,
        *,
        complete: bool = True,
        install_is_dir: bool = False,
    ) -> Path:
        _, relative_script = SCRIPTS[installer]
        path.mkdir(parents=True, exist_ok=True)
        (path / "manifest.json").write_text("{}\n", encoding="utf-8")
        if install_is_dir:
            (path / relative_script).mkdir(parents=True, exist_ok=True)
        elif complete:
            script = path / relative_script
            script.parent.mkdir(parents=True, exist_ok=True)
            script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        return path

    def _run(
        self,
        installer: str,
        root: Path,
        home: Path,
        *,
        override: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        source_path, _ = SCRIPTS[installer]
        function = _extract_function(
            source_path.read_text(encoding="utf-8"), "find_tokenless_adapter_dir"
        )
        system_dir = root / "system-adapter"
        function = function.replace(
            "/usr/share/anolisa/adapters/tokenless", str(system_dir)
        )
        scripts_dir = root / "src/os-skills" / source_path.parent.relative_to(ROOT)
        scripts_dir.mkdir(parents=True, exist_ok=True)
        harness = scripts_dir / "probe.sh"
        harness.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            + function
            + "\nfind_tokenless_adapter_dir\n",
            encoding="utf-8",
        )
        harness.chmod(0o755)
        env = {
            "HOME": str(home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }
        if override is not None:
            env["ANOLISA_TOKENLESS_ADAPTER_DIR"] = str(override)
        return subprocess.run(
            [BASH, str(harness)],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    def test_incomplete_override_falls_back_to_complete_home_adapter(self) -> None:
        for installer in SCRIPTS:
            with tempfile.TemporaryDirectory() as tmp:
                with self.subTest(installer=installer):
                    root = Path(tmp).resolve()
                    override = self._adapter(
                        root / "override", installer, complete=False
                    )
                    home = root / "home"
                    home_adapter = self._adapter(
                        home / ".local/share/anolisa/adapters/tokenless", installer
                    )
                    result = self._run(installer, root, home, override=override)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        Path(result.stdout.strip()).resolve(), home_adapter.resolve()
                    )

    def test_complete_override_is_preferred(self) -> None:
        for installer in SCRIPTS:
            with tempfile.TemporaryDirectory() as tmp:
                with self.subTest(installer=installer):
                    root = Path(tmp).resolve()
                    override = self._adapter(root / "override", installer)
                    home = root / "home"
                    self._adapter(
                        home / ".local/share/anolisa/adapters/tokenless", installer
                    )
                    result = self._run(installer, root, home, override=override)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        Path(result.stdout.strip()).resolve(), override.resolve()
                    )

    def test_incomplete_install_directory_falls_back_to_source_adapter(self) -> None:
        for installer in SCRIPTS:
            with tempfile.TemporaryDirectory() as tmp:
                with self.subTest(installer=installer):
                    root = Path(tmp).resolve()
                    override = self._adapter(
                        root / "override", installer, install_is_dir=True
                    )
                    home = root / "home"
                    home.mkdir()
                    source_adapter_dir = root / "src/tokenless/adapters/tokenless"
                    source_adapter = self._adapter(source_adapter_dir, installer)
                    result = self._run(installer, root, home, override=override)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        Path(result.stdout.strip()).resolve(),
                        source_adapter.resolve(),
                    )

    def test_only_incomplete_adapter_is_returned_for_diagnostic(self) -> None:
        for installer in SCRIPTS:
            with tempfile.TemporaryDirectory() as tmp:
                with self.subTest(installer=installer):
                    root = Path(tmp).resolve()
                    override = self._adapter(
                        root / "override", installer, complete=False
                    )
                    home = root / "home"
                    home.mkdir()
                    result = self._run(installer, root, home, override=override)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        Path(result.stdout.strip()).resolve(), override.resolve()
                    )

    def test_missing_adapter_returns_nonzero(self) -> None:
        for installer in SCRIPTS:
            with tempfile.TemporaryDirectory() as tmp:
                with self.subTest(installer=installer):
                    root = Path(tmp).resolve()
                    home = root / "home"
                    home.mkdir()
                    result = self._run(installer, root, home)
                    self.assertEqual(result.returncode, 1, result.stderr)


if __name__ == "__main__":
    unittest.main()
