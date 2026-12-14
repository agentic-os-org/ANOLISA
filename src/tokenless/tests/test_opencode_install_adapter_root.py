#!/usr/bin/env python3
"""OpenCode installer must accept a relative adapter root containing spaces."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_INSTALL = _REPO_ROOT / "adapters" / "tokenless" / "opencode" / "scripts" / "install.sh"


class OpenCodeInstallAdapterRootTests(unittest.TestCase):
    def test_relative_adapter_root_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin = root / "adapter root" / "opencode" / "plugin.js"
            plugin.parent.mkdir(parents=True)
            plugin.write_text("// plugin\n", encoding="utf-8")
            config = root / "config root" / "opencode"
            fake_bin = root / "bin"
            fake_bin.mkdir()
            cli = fake_bin / "opencode"
            cli.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            cli.chmod(0o755)
            env = dict(os.environ)
            env.update({
                "ANOLISA_ADAPTER_DIR": "./adapter root",
                "TOKENLESS_OPENCODE_CONFIG_DIR": str(config),
                "OPENCODE_BIN": str(cli),
                "ANOLISA_DRY_RUN": "0",
            })
            result = subprocess.run(
                ["bash", str(_INSTALL)], cwd=root, env=env, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            link = config / "plugins" / "tokenless.js"
            self.assertTrue(link.is_symlink(), f"{link} is not a symlink")
            self.assertEqual(link.resolve(), plugin.resolve())

    def test_absolute_adapter_root_still_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin = root / "adapter" / "opencode" / "plugin.js"
            plugin.parent.mkdir(parents=True)
            plugin.write_text("// plugin\n", encoding="utf-8")
            config = root / "config" / "opencode"
            fake_bin = root / "bin"
            fake_bin.mkdir()
            cli = fake_bin / "opencode"
            cli.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            cli.chmod(0o755)
            env = dict(os.environ)
            env.update({
                "ANOLISA_ADAPTER_DIR": str(plugin.parent.parent),
                "TOKENLESS_OPENCODE_CONFIG_DIR": str(config),
                "OPENCODE_BIN": str(cli),
                "ANOLISA_DRY_RUN": "0",
            })
            result = subprocess.run(
                ["bash", str(_INSTALL)], cwd=root, env=env, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            link = config / "plugins" / "tokenless.js"
            self.assertEqual(link.resolve(), plugin.resolve())


if __name__ == "__main__":
    unittest.main()
