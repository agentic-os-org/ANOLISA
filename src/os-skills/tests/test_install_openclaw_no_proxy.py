# SPDX-License-Identifier: Apache-2.0
"""Ensure sudo preserves NO_PROXY and no_proxy during OpenClaw npm install."""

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
    def test_sudo_env_forwards_no_proxy_vars(self) -> None:
        mod = _load_module()
        args = argparse.Namespace(
            npm_registry="https://user:password@registry.example.org",
            openclaw_package="openclaw",
            dry_run=False,
        )
        proxies = {
            "HTTPS_PROXY": "http://user:password@proxy.example:8080",
            "NO_PROXY": "localhost,.example.org",
            "no_proxy": "localhost,.example.net",
        }

        with (
            mock.patch.dict(os.environ, proxies, clear=True),
            mock.patch.object(mod, "_is_root", return_value=False),
            mock.patch.object(mod, "find_command", side_effect=lambda name: f"/usr/bin/{name}"),
            mock.patch.object(mod, "run_command") as run,
        ):
            mod.npm_install_openclaw(args)

        cmd = run.call_args.args[0]
        env = run.call_args.kwargs["env"]
        self.assertIn(
            "--preserve-env=HTTPS_PROXY,NO_PROXY,no_proxy,NPM_CONFIG_REGISTRY", cmd
        )
        expected = {**proxies, "NPM_CONFIG_REGISTRY": args.npm_registry}
        for name, value in expected.items():
            self.assertEqual(env[name], value)
            self.assertNotIn(value, " ".join(cmd))


if __name__ == "__main__":
    unittest.main()
