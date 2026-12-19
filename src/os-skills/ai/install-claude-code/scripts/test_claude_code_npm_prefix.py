#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression test: try_npm_install survives failing `npm config get prefix`."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("install-claude-code.sh")


class NpmPrefixFallbackTests(unittest.TestCase):
    def test_failed_npm_config_get_prefix_does_not_abort_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            stubs = root / "bin"
            stubs.mkdir()
            # curl fails so installer falls through to Method B (npm)
            (stubs / "curl").write_text("#!/bin/sh\nexit 22\n", encoding="utf-8")
            (stubs / "rpm").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (stubs / "node").write_text("#!/bin/sh\necho v20.0.0\n", encoding="utf-8")
            npm_log = root / "npm.log"
            (stubs / "npm").write_text(
                f"""#!/bin/sh
echo "$*" >> "{npm_log}"
if [ "$1" = "config" ] && [ "$2" = "get" ] && [ "$3" = "prefix" ]; then
  exit 1
fi
if [ "$1" = "install" ]; then
  mkdir -p "$HOME/.local/bin"
  printf '#!/bin/sh\necho "fake-claude 0.0.0"\n' > "$HOME/.local/bin/claude"
  chmod +x "$HOME/.local/bin/claude"
  exit 0
fi
exit 0
""",
                encoding="utf-8",
            )
            for name in ("curl", "rpm", "node", "npm"):
                (stubs / name).chmod(0o755)

            env = dict(os.environ)
            env["HOME"] = str(home)
            env["PATH"] = f"{stubs}:{home / '.local/bin'}:{env['PATH']}"
            res = subprocess.run(
                ["bash", str(SCRIPT), "--skip-tokenless"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            logged = npm_log.read_text(encoding="utf-8")
            self.assertIn("config get prefix", logged)
            self.assertIn("install -g @anthropic-ai/claude-code", logged)
            self.assertIn("Claude Code installed via npm.", res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
