# SPDX-License-Identifier: Apache-2.0
"""Regression tests for Hermes tokenless adapter lookup through symlinks."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash")


def _extract_function(source: str, name: str) -> str:
    start = source.index(f"{name}() {{")
    return source[start : source.index("\n}", start) + 2]


@unittest.skipUnless(os.name == "posix" and BASH, "requires POSIX bash and symlinks")
class HermesSymlinkAdapterTests(unittest.TestCase):
    def test_tokenless_adapter_is_found_through_a_symlinked_installer(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        functions = "\n".join(
            _extract_function(source, name)
            for name in ("find_tokenless_adapter_dir", "install_tokenless_plugin")
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            scripts_dir = root / "repo/src/os-skills/ai/install-hermes/scripts"
            scripts_dir.mkdir(parents=True)
            adapter = root / "repo/src/tokenless/adapters/tokenless"
            (adapter / "hermes/scripts").mkdir(parents=True)
            (adapter / "manifest.json").write_text("{}\n", encoding="utf-8")
            marker = root / "installed.txt"
            install_script = adapter / "hermes/scripts/install.sh"
            install_script.write_text(
                "#!/bin/sh\n"
                f'printf "%s|%s\\n" "$ANOLISA_ADAPTER_DIR" "$HERMES_HOME" > "{marker}"\n',
                encoding="utf-8",
            )
            install_script.chmod(0o755)

            harness = scripts_dir / "harness.sh"
            harness.write_text(
                "#!/bin/bash\n"
                "set -euo pipefail\n"
                + functions
                + "\n"
                + "log_info() { printf 'INFO: %s\\n' \"$*\"; }\n"
                + "log_warn() { printf 'WARN: %s\\n' \"$*\"; }\n"
                + "log_success() { printf 'SUCCESS: %s\\n' \"$*\"; }\n"
                + "SKIP_TOKENLESS=false\n"
                + 'HERMES_HOME="$HOME/.hermes"\n'
                + 'INSTALL_DIR="$HERMES_HOME/hermes-agent"\n'
                + 'mkdir -p "$INSTALL_DIR"\n'
                + 'cd "$INSTALL_DIR"\n'
                + "install_tokenless_plugin\n",
                encoding="utf-8",
            )
            harness.chmod(0o755)

            entry = root / "entry"
            entry.symlink_to(harness)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            link = bin_dir / "install-hermes"
            link.symlink_to(Path("..") / "entry")

            env = dict(os.environ)
            env["HOME"] = str(root)
            env.pop("ANOLISA_TOKENLESS_ADAPTER_DIR", None)
            for use_symlink in (False, True):
                with self.subTest(use_symlink=use_symlink):
                    marker.unlink(missing_ok=True)
                    command = link if use_symlink else harness
                    result = subprocess.run(
                        [BASH, str(command)],
                        cwd=root,
                        env=env,
                        text=True,
                        capture_output=True,
                        timeout=20,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertTrue(marker.is_file(), result.stdout + result.stderr)
                    observed_adapter, observed_home = marker.read_text(
                        encoding="utf-8"
                    ).strip().split("|", 1)
                    self.assertEqual(Path(observed_adapter).resolve(), adapter.resolve())
                    self.assertEqual(Path(observed_home).resolve(), (root / ".hermes").resolve())


if __name__ == "__main__":
    unittest.main()
