#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for forbidden host characters and IPv6 zones in OpenClaw --base-url."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_base_url_host", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class OpenClawBaseUrlHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    def test_rejects_forbidden_host_chars_backslashes_and_ipv6_zones(self) -> None:
        bad_urls = (
            "https://<your-host>/apps/anthropic",
            "https://<your-host>:8443/apps/anthropic",
            "https://gateway.example.invalid|backup/apps/anthropic",
            "https://gateway^example.invalid/apps/anthropic",
            "https://example.invalid\\evil.invalid/apps/anthropic",
            "https://gwuser:s3cr3tpass@example.invalid\\evil.invalid/apps/anthropic",
            "https://gwuser\\s3cr3tpass@gateway.example.invalid/apps/anthropic",
            "https://example%20host/apps/anthropic",
            "https://example%3chost/apps/anthropic",
            "https://example%2fhost/apps/anthropic",
            "https://example%25com/apps/anthropic",
            "https://example%zzhost/apps/anthropic",
            "https://example%ff.invalid/apps/anthropic",
            "https://[fe80::1%25eth0]:8443/apps/anthropic",
            "https://[::1%eth0]:8443/apps/anthropic",
            "https://gwuser:s3cr3tpass@[fe80::1%25eth0]:8443/apps/anthropic",
            "https://gwuser:s3cr3tpass@<your-host>/apps/anthropic",
            "https://exa\uff3bmple.invalid/apps/anthropic",
            "https://exa\uff3cmple.invalid/apps/anthropic",
            "https://exa\uff3dmple.invalid/apps/anthropic",
            "https://exa\uff3emple.invalid/apps/anthropic",
            "https://exa\uff5cmple.invalid/apps/anthropic",
            "https://exa\uff1cmple.invalid/apps/anthropic",
            "https://exa\uff1emple.invalid/apps/anthropic",
            "https://exa\uff05mple.invalid/apps/anthropic",
            "https://exa\ufe64mple.invalid/apps/anthropic",
            "https://exa%EF%BC%BBmple.invalid/apps/anthropic",
            "https://exa\u200emple.invalid/apps/anthropic",
            "https://exa\u202emple.invalid/apps/anthropic",
            "https://exa\u2066mple.invalid/apps/anthropic",
            "https://exa\u061cmple.invalid/apps/anthropic",
            "https://exa\ue000mple.invalid/apps/anthropic",
            "https://exa\u2024mple.invalid/apps/anthropic",
            "https://exa\u2026mple.invalid/apps/anthropic",
            "https://exa\ufe52mple.invalid/apps/anthropic",
            "https://exa%E2%80%8Emple.invalid/apps/anthropic",
            "https://exa%C2%9Fmple.invalid/apps/anthropic",
            "https://exa%E1%9A%80mple.invalid/apps/anthropic",
            "https://exa%E2%80%A8mple.invalid/apps/anthropic",
            "https://exa%E2%80%A4mple.invalid/apps/anthropic",
            "https://exa%EF%B9%92mple.invalid/apps/anthropic",
            "https://\u200b/apps/anthropic",
            "https://\ufeff:8080/apps/anthropic",
            "https://\u00ad/apps/anthropic",
            "https://%e2%80%8b/apps/anthropic",
            "https://xn--/apps/anthropic",
            "https://xn--a/apps/anthropic",
            "https://xn--ascii-only/apps/anthropic",
            "https://xn--example.com/apps/anthropic",
            "https://sub.xn--9999999999999999.example.com/apps/anthropic",
            "https://x\u200bn--a/apps/anthropic",
            "https://\uff58\uff4e--a/apps/anthropic",
            "https://xn--a-qgn.example/apps/anthropic",
            "https://xn--a-ecp.example/apps/anthropic",
            "https://xn--mi7ccd.example/apps/anthropic",
            "https://xn--ab-irw.example/apps/anthropic",
            "https://gwuser:s3cr3tpass@xn--a-ecp.example/apps/anthropic",
            "https://256.0.0.1\u200b/apps/anthropic",
            "https://192.168.1.300\ufeff/apps/anthropic",
            "https://192.168.1.300\u00ad/apps/anthropic",
            "https://256.0.0.1%e2%80%8b/apps/anthropic",
        )
        for bad_url in bad_urls:
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(SystemExit) as raised:
                    self.installer.validate_base_url(bad_url)
                msg = str(raised.exception)
                self.assertIn("--base-url", msg)
                self.assertIn("could not parse URL", msg)
                self.assertNotIn("gwuser", msg)
                self.assertNotIn("s3cr3tpass", msg)
                if "gwuser" in bad_url:
                    self.assertIn("//***@", msg)

    def test_preserves_valid_hosts_and_non_host_delimiters(self) -> None:
        valid_urls = (
            "https://gateway.example.invalid/<path>?a=<foo>&b=c|d#frag^1",
            "https://user:p|s^s@gateway.example.invalid:8443/apps/anthropic",
            "https://example%2einvalid/apps/anthropic",
            "https://%e4%be%8b%e3%81%88.jp/apps/anthropic",
            "https://[::1]:8443/apps/anthropic",
            "http://[2001:db8::1]/apps/anthropic",
            "https://[::ffff:192.168.1.10]:8443/apps/anthropic",
            "https://\uff11\uff12\uff17.\uff10.\uff10.\uff11/apps/anthropic",
            "https://example\u3002invalid/apps/anthropic",
            "https://ex\u00e4mple.invalid/apps/anthropic",
            "https://exa\u00admple.invalid/apps/anthropic",
            "https://exa\u200bmple.invalid/apps/anthropic",
            "https://exa\u2060mple.invalid/apps/anthropic",
            "https://exa\ufeffmple.invalid/apps/anthropic",
            "https://\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645.invalid/apps/anthropic",
            "https://\u0d15\u0d4d\u200d.invalid/apps/anthropic",
            "https://exa\U0001f600mple.invalid/apps/anthropic",
            "https://\u200b127.0.0.1/apps/anthropic",
            "https://127.\u200b0.0.1/apps/anthropic",
            "https://127.0.0.\ufeff1/apps/anthropic",
            "https://xn--bcher-kva.example/apps/anthropic",
            "https://XN--BCHER-KVA.example/apps/anthropic",
            "https://xn--strae-oqa.de/apps/anthropic",
            "https://xn--ls8h.com/apps/anthropic",
            "https://xn--fiqs8s/apps/anthropic",
        )
        for valid_url in valid_urls:
            with self.subTest(valid_url=valid_url):
                self.assertEqual(self.installer.validate_base_url(valid_url), valid_url)

    def test_cli_refuses_invalid_hosts_without_mutating_config(self) -> None:
        with tempfile.TemporaryDirectory(prefix="openclaw-url-host-") as td:
            root = Path(td)
            config_path = root / "openclaw.json"
            backup_path = root / "openclaw.json.bak"
            original = json.dumps({"gateway": {"port": 18789}}, indent=2) + "\n"
            config_path.write_text(original, encoding="utf-8")
            env = {"HOME": str(root), "PATH": os.defpath, "PYTHONUTF8": "1"}
            base_cmd = [
                sys.executable, "-B", str(SCRIPT),
                "--config", str(config_path),
                "--api-key", "test-placeholder-key",
                "--skip-install-openclaw", "--skip-gateway",
            ]
            cases = (
                ("--skip-preflight", "--base-url", "https://<your-host>/apps/anthropic"),
                ("--skip-preflight", "--base-url", "https://example.invalid\\evil/apps/anthropic"),
                ("--skip-preflight", "--base-url", "https://example%20host/apps/anthropic"),
                ("--skip-preflight", "--base-url", "https://[fe80::1%25eth0]:8443/apps/anthropic"),
                ("--provider-api", "openai-completions", "--base-url", "https://bad^host/v1"),
                ("--skip-preflight", "--base-url", "https://exa\uff3bmple.invalid/apps/anthropic"),
                ("--skip-preflight", "--base-url", "https://exa\u200emple.invalid/apps/anthropic"),
                ("--skip-preflight", "--base-url", "https://exa%E1%9A%80mple.invalid/apps/anthropic"),
                ("--skip-preflight", "--base-url", "https://\u200b/apps/anthropic"),
                ("--skip-preflight", "--base-url", "https://xn--a-ecp.example/apps/anthropic"),
                ("--skip-preflight", "--base-url", "https://256.0.0.1\u200b/apps/anthropic"),
            )
            for extra_flags in cases:
                with self.subTest(extra_flags=extra_flags):
                    proc = subprocess.run(
                        [*base_cmd, *extra_flags],
                        env=env, capture_output=True, text=True, check=False, timeout=30,
                    )
                    self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                    self.assertIn("--base-url", proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertEqual(config_path.read_text(encoding="utf-8"), original)
                    self.assertFalse(backup_path.exists())


if __name__ == "__main__":
    unittest.main()
