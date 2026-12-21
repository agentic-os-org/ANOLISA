# SPDX-License-Identifier: Apache-2.0
"""Ensure sudo env preserves NO_PROXY and no_proxy during OpenClaw npm install."""

import argparse
import importlib.util
import os
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("install_openclaw_no_proxy", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class OpenClawNoProxyTest(unittest.TestCase):
    def test_sudo_env_forwards_no_proxy_vars(self):
        mod = _load_module()
        args = argparse.Namespace(
            npm_registry="https://registry.internal.example",
            openclaw_package="openclaw",
            dry_run=False,
        )
        captured = {}

        def fake_run(cmd, dry_run=False):
            captured["cmd"] = cmd

        with (
            mock.patch.dict(
                os.environ,
                {
                    "HTTPS_PROXY": "http://proxy.example:8080",
                    "NO_PROXY": "localhost,127.0.0.1,.internal.example",
                    "no_proxy": "localhost,.internal.example",
                },
                clear=True,
            ),
            mock.patch.object(mod, "_is_root", return_value=False),
            mock.patch.object(mod, "find_command", side_effect=lambda name: f"/usr/bin/{name}"),
            mock.patch.object(mod, "run_command", side_effect=fake_run),
        ):
            mod.npm_install_openclaw(args)

        cmd = captured["cmd"]
        self.assertIn("HTTPS_PROXY=http://proxy.example:8080", cmd)
        self.assertIn("NO_PROXY=localhost,127.0.0.1,.internal.example", cmd)
        self.assertIn("no_proxy=localhost,.internal.example", cmd)


if __name__ == "__main__":
    unittest.main()
