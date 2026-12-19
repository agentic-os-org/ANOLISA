# SPDX-License-Identifier: Apache-2.0
"""Verify --skip-tokenless controls tokenless independently of --skip-install-openclaw."""

from __future__ import annotations

import importlib.util
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_tokenless_flag", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TokenlessFlagTest(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_installer()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.adapter_dir = self.root / "adapter"
        install_sh = self.adapter_dir / "openclaw" / "scripts" / "install.sh"
        install_sh.parent.mkdir(parents=True)
        install_sh.write_text("#!/bin/sh\nexit 0\n")

    def _run_main(self, *cli_flags: str):
        argv = [
            "install_openclaw.py",
            "--config",
            str(self.root / "openclaw.json"),
            "--skip-preflight",
            "--skip-gateway",
            *cli_flags,
        ]
        stdout = io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(self.module, "dependency_precheck"),
            mock.patch.object(self.module, "build_config", return_value=({}, {})),
            mock.patch.object(self.module, "preflight_model_call"),
            mock.patch.object(self.module, "apply_config"),
            mock.patch.object(self.module, "print_summary"),
            mock.patch.object(self.module, "install_openclaw") as install_oc,
            mock.patch.object(
                self.module,
                "find_tokenless_adapter_dir",
                return_value=self.adapter_dir,
            ),
            mock.patch.object(self.module, "run_command") as run_cmd,
            redirect_stdout(stdout),
        ):
            self.module.main()
        return install_oc, run_cmd, stdout.getvalue()

    def test_skip_install_openclaw_still_installs_tokenless(self) -> None:
        install_oc, run_cmd, _ = self._run_main("--skip-install-openclaw")
        install_oc.assert_not_called()
        run_cmd.assert_called_once()
        cmd = run_cmd.call_args.args[0]
        self.assertEqual(cmd[0], "bash")
        self.assertTrue(cmd[1].endswith("/openclaw/scripts/install.sh"))

    def test_skip_install_openclaw_and_skip_tokenless_skips_both(self) -> None:
        install_oc, run_cmd, out = self._run_main("--skip-install-openclaw", "--skip-tokenless")
        install_oc.assert_not_called()
        run_cmd.assert_not_called()
        self.assertIn("--skip-tokenless", out)


if __name__ == "__main__":
    unittest.main()
