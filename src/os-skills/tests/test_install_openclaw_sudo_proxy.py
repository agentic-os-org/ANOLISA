# SPDX-License-Identifier: Apache-2.0
"""Verify sudo_command preserves proxy environment variables under sudo."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_sudo_proxy", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class OpenClawSudoProxyEnvTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_installer()

    def test_sudo_command_forwards_proxy_vars_via_env(self) -> None:
        mapping = {
            "sudo": "/usr/bin/sudo",
            "env": "/usr/bin/env",
            "dnf": "/usr/bin/dnf",
        }
        with (
            mock.patch.dict(
                os.environ,
                {
                    "HTTP_PROXY": "http://proxy.example:8080",
                    "HTTPS_PROXY": "https://proxy.example:8443",
                    "NO_PROXY": "localhost,127.0.0.1",
                    "no_proxy": "localhost,.internal",
                },
                clear=True,
            ),
            mock.patch.object(self.mod, "_is_root", return_value=False),
            mock.patch.object(
                self.mod,
                "find_command",
                side_effect=lambda name, *_a, **_kw: mapping.get(name, ""),
            ),
        ):
            cmd = self.mod.sudo_command(["dnf", "install", "-y", "nodejs"])

        self.assertEqual(cmd[:2], ["/usr/bin/sudo", "/usr/bin/env"])
        self.assertIn("HTTP_PROXY=http://proxy.example:8080", cmd)
        self.assertIn("HTTPS_PROXY=https://proxy.example:8443", cmd)
        self.assertIn("NO_PROXY=localhost,127.0.0.1", cmd)
        self.assertIn("no_proxy=localhost,.internal", cmd)
        self.assertEqual(cmd[-4:], ["/usr/bin/dnf", "install", "-y", "nodejs"])

    def test_sudo_command_omits_env_wrapper_when_no_proxy_vars_set(self) -> None:
        mapping = {
            "sudo": "/usr/bin/sudo",
            "env": "/usr/bin/env",
            "dnf": "/usr/bin/dnf",
        }
        with (
            mock.patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True),
            mock.patch.object(self.mod, "_is_root", return_value=False),
            mock.patch.object(
                self.mod,
                "find_command",
                side_effect=lambda name, *_a, **_kw: mapping.get(name, ""),
            ),
        ):
            cmd = self.mod.sudo_command(["dnf", "install", "-y", "nodejs"])

        self.assertEqual(cmd, ["/usr/bin/sudo", "/usr/bin/dnf", "install", "-y", "nodejs"])

    def test_sudo_command_returns_direct_command_when_root(self) -> None:
        with (
            mock.patch.dict(
                os.environ,
                {"HTTPS_PROXY": "http://proxy.example:8080"},
                clear=True,
            ),
            mock.patch.object(self.mod, "_is_root", return_value=True),
            mock.patch.object(
                self.mod,
                "find_command",
                side_effect=lambda name, *_a, **_kw: f"/usr/bin/{name}",
            ),
        ):
            cmd = self.mod.sudo_command(["dnf", "install", "-y", "nodejs"])

        self.assertEqual(cmd, ["/usr/bin/dnf", "install", "-y", "nodejs"])

    @unittest.skipUnless(os.name == "posix", "POSIX executable stubs are required")
    def test_sudo_command_skips_inaccessible_and_overlong_path_entries(self) -> None:
        """sudo_command() must skip ENAMETOOLONG and PermissionError PATH entries while forwarding proxy vars."""
        with tempfile.TemporaryDirectory(prefix="openclaw-sudo-path-") as tmp:
            root = Path(tmp)
            blocked_bin, valid_bin = root / "blocked-bin", root / "valid-bin"
            blocked_bin.mkdir()
            valid_bin.mkdir()
            stubs = {}
            for binary in ("sudo", "env", "dnf"):
                stub_path = valid_bin / binary
                stub_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                stub_path.chmod(0o755)
                stubs[binary] = str(stub_path)
            real_is_file = Path.is_file
            def flaky_is_file(path_obj: Path) -> bool:
                if path_obj.parent == blocked_bin:
                    raise PermissionError(13, "Permission denied", str(path_obj))
                return real_is_file(path_obj)
            bad_path = os.pathsep.join(["/" + ("sudopath-" * 600), str(blocked_bin), str(valid_bin)])
            env_vars = {"PATH": bad_path, "HTTPS_PROXY": "http://proxy.example:8443", "NO_PROXY": "localhost,127.0.0.1"}
            with mock.patch.dict(os.environ, env_vars, clear=True), \
                    mock.patch.object(self.mod, "_is_root", return_value=False), \
                    mock.patch.object(Path, "is_file", autospec=True, side_effect=flaky_is_file):
                cmd = self.mod.sudo_command(["dnf", "install", "-y", "nodejs"])
        self.assertEqual(cmd[:2], [stubs["sudo"], stubs["env"]], "sudo_command() must resolve sudo and env past blocked PATH entries")
        self.assertIn("HTTPS_PROXY=http://proxy.example:8443", cmd)
        self.assertIn("NO_PROXY=localhost,127.0.0.1", cmd)
        self.assertEqual(cmd[-4:], [stubs["dnf"], "install", "-y", "nodejs"])

    def test_sudo_command_exits_cleanly_when_all_sudo_probes_raise_oserror(self) -> None:
        """All-OSError sudo discovery must raise the friendly SystemExit instead of an unhandled PermissionError."""
        with mock.patch.dict(os.environ, {"PATH": "/blocked-sudo-dir"}, clear=True), \
                mock.patch.object(self.mod, "_is_root", return_value=False), \
                mock.patch.object(Path, "is_file", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(SystemExit) as ctx:
                self.mod.sudo_command(["dnf", "install", "-y", "nodejs"])
        self.assertEqual(str(ctx.exception), "sudo is required for package installation.")


if __name__ == "__main__":
    unittest.main()
