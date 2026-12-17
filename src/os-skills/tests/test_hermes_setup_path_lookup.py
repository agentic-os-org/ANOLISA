# SPDX-License-Identifier: Apache-2.0
"""Verify install-hermes setup_path locates hermes via command -v without which."""

import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesSetupPathLookupTest(unittest.TestCase):
    def _extract_functions(self, *names: str) -> str:
        source = SCRIPT.read_text(encoding="utf-8")
        parts = []
        for name in names:
            start = source.index(f"{name}() {{")
            parts.append(source[start : source.index("\n}", start) + 2])
        return "\n\n".join(parts)

    def test_no_venv_finds_hermes_without_which_binary(self) -> None:
        funcs = self._extract_functions(
            "is_termux",
            "get_command_link_dir",
            "get_command_link_display_dir",
            "setup_path",
        )
        driver = "\n".join(
            [
                "#!/bin/bash",
                "set -e",
                "USE_VENV=false",
                'DISTRO="linux"',
                'SHELL="/bin/bash"',
                "log_info() { echo \"INFO:$*\"; }",
                "log_warn() { echo \"WARN:$*\"; }",
                "log_success() { echo \"OK:$*\"; }",
                "log_error() { echo \"ERR:$*\"; }",
                funcs,
                "setup_path",
                'echo "HERMES_BIN=$HERMES_BIN"',
            ]
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            (home / ".bashrc").write_text("", encoding="utf-8")

            # Construct a minimal PATH containing standard utilities + hermes,
            # but intentionally lacking `which` (common on minimal Linux containers).
            bin_dir = root / "bin"
            bin_dir.mkdir()
            hermes_bin = bin_dir / "hermes"
            hermes_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            hermes_bin.chmod(stat.S_IRWXU)

            for util in ("mkdir", "ln", "tr", "grep", "basename"):
                for candidate in (f"/usr/bin/{util}", f"/bin/{util}"):
                    if Path(candidate).exists():
                        (bin_dir / util).symlink_to(candidate)
                        break

            result = subprocess.run(
                ["/bin/bash", "-c", driver],
                cwd=root,
                env={
                    "HOME": str(home),
                    "PATH": str(bin_dir),
                },
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertIn(f"HERMES_BIN={hermes_bin}", result.stdout)
            self.assertNotIn("hermes not found on PATH", result.stdout)
            symlink = home / ".local/bin/hermes"
            self.assertTrue(symlink.is_symlink())
            self.assertEqual(symlink.resolve(), hermes_bin.resolve())


if __name__ == "__main__":
    unittest.main()
