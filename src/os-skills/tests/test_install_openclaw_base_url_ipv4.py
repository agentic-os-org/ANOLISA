#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for invalid IPv4 hosts in OpenClaw --base-url."""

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

# Checked against `new URL()` in Node.js 24.
INVALID_HOSTS = (
    "192.168.1.300",
    "192.168.1.10.8080",
    "192.168.1.008",
    "256.1.1.1",
    "1.2.3.4.5",
    "1..2",
    "127.16777216",
    "4294967296",
    "99999999999999999999",
    "0x100000000",
    "0x1g.1",
    "example.8080",
    "localhost.8080",
    "192.168.1.300.",
    "192.168.1.%3300",
    "１９２.１６８.１.３００",
    "192.168.1.３００",
    "１２７.０.０.２５６",
    "１.２.３.４.５",
    "０x１００００００００",
    "𝟏𝟐𝟕.𝟎.𝟎.𝟐𝟓𝟔",
    "¹²⁷.⁰.⁰.²⁵⁶",
    "₁₂₇.₀.₀.₂₅₆",
    "127.0.0.256。",
    ".１２７.０.０.２５６",
    "127..０.２５６",
    "１" * 64,
)
VALID_HOSTS = (
    "192.168.1.10",
    "192.168.1.10.",
    "127.1",
    "192.168.0.01",
    "0300.0250.1.10",
    "0xC0.0xA8.1.10",
    "2130706433",
    "4294967295",
    "0x",
    "localhost",
    "gateway.example.invalid",
    "1.example.invalid",
    "192.168.1.300.example.invalid",
    "example.8080a",
    "192.168.1.%31",
    "[::1]",
    "[::ffff:192.168.1.10]",
    "１９２.１６８.１.１０",
    "１２７.１",
    "①②③④",
    "example。com",
    "１２７.０.０.１。",
    "１" * 64 + ".com",
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_base_url_ipv4", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class OpenClawBaseUrlIpv4Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    def test_rejects_invalid_ipv4_hosts_and_hides_credentials(self) -> None:
        for host in INVALID_HOSTS:
            for template in (
                "https://{}/v1",
                "http://{}:8443/v1?x=1#y",
                "https://gwuser:s3cr3tpass@{}/v1",
            ):
                url = template.format(host)
                with self.subTest(url=url):
                    with self.assertRaises(SystemExit) as raised:
                        self.installer.validate_base_url(url)
                    msg = str(raised.exception)
                    self.assertIn("--base-url", msg)
                    self.assertIn("invalid IPv4 address in host", msg)
                    self.assertNotIn("gwuser", msg)
                    self.assertNotIn("s3cr3tpass", msg)

    def test_keeps_valid_hosts_as_written(self) -> None:
        for host in VALID_HOSTS:
            for template in ("https://{}/v1", "https://user:300.1@{}:8443/1.2.3.300"):
                url = template.format(host)
                with self.subTest(url=url):
                    self.assertEqual(self.installer.validate_base_url(url), url)

    def test_cli_keeps_config_and_backup_for_both_provider_apis(self) -> None:
        for provider_api in ("anthropic-messages", "openai-completions"):
            for host, accepted in (
                ("192.168.1.300", False),
                ("192.168.1.10.8080", False),
                ("192.168.1.008", False),
                ("127.1", True),
                ("１２７.０.０.２５６", False),
                ("１２７.０.０.１", True),
            ):
                with self.subTest(provider_api=provider_api, host=host), \
                        tempfile.TemporaryDirectory(prefix="openclaw-url-ipv4-") as td:
                    root = Path(td)
                    config = root / "openclaw.json"
                    backup = root / "openclaw.json.bak"
                    config.write_text('{"gateway": {"port": 18789}}\n', encoding="utf-8")
                    backup.write_text('{"older": true}\n', encoding="utf-8")
                    before = {p.name: p.read_bytes() for p in root.iterdir()}
                    url = f"http://{host}/v1"
                    proc = subprocess.run(
                        [
                            sys.executable, "-B", str(SCRIPT),
                            "--config", str(config),
                            "--api-key", "test-placeholder-key",
                            "--provider-api", provider_api,
                            "--base-url", url,
                            "--skip-install-openclaw", "--skip-gateway",
                            "--skip-tokenless", "--skip-preflight",
                        ],
                        env={"HOME": str(root), "PATH": os.defpath, "PYTHONUTF8": "1"},
                        capture_output=True, text=True, check=False, timeout=30,
                    )
                    self.assertNotIn("Traceback", proc.stderr)
                    if accepted:
                        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                        saved = json.loads(config.read_text(encoding="utf-8"))
                        providers = saved["models"]["providers"].values()
                        self.assertIn(url, [p["baseUrl"] for p in providers])
                    else:
                        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                        self.assertIn("invalid IPv4 address in host", proc.stderr)
                        after = {p.name: p.read_bytes() for p in root.iterdir()}
                        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
