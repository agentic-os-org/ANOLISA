# SPDX-License-Identifier: Apache-2.0
"""Exercise the ALinux static-to-DHCP example without touching a live profile."""

from __future__ import annotations

import configparser
import shlex
import shutil
import subprocess
import unittest
from pathlib import Path

GUIDE = (
    Path(__file__).resolve().parents[1]
    / "system-admin/alinux-admin/references/networking.md"
)


def profile_changes():
    text = GUIDE.read_text(encoding="utf-8").replace("\\\n", " ")
    section = text.split("### 配置 IP 地址\n", 1)[1].split("\n### ", 1)[0]
    changes = {}
    for line in section.splitlines():
        if not line.startswith("sudo nmcli connection modify "):
            continue
        args = shlex.split(line, comments=True)
        fields = args[5:]
        if "ipv4.method" in fields:
            changes[fields[fields.index("ipv4.method") + 1]] = (args[4], fields)
    return changes["manual"], changes["auto"]


class NetworkProfileTests(unittest.TestCase):
    def test_dhcp_removes_the_example_address_and_gateway(self) -> None:
        (profile, static), (target, auto) = profile_changes()
        self.assertEqual(profile, target)
        address = static[static.index("ipv4.addresses") + 1]
        self.assertIn("-ipv4.addresses", auto)
        self.assertEqual(auto[auto.index("-ipv4.addresses") + 1], address)
        self.assertNotIn("ipv4.addresses", auto)
        self.assertIn("ipv4.gateway", auto)
        self.assertEqual(auto[auto.index("ipv4.gateway") + 1], "")

    @unittest.skipUnless(shutil.which("nmcli"), "requires nmcli")
    def test_offline_transition_keeps_a_secondary_address(self) -> None:
        cmd = ["nmcli", "--offline"]
        probe = subprocess.run(
            cmd + ["--version"], capture_output=True, timeout=10, check=False
        )
        if probe.returncode:
            self.skipTest("requires nmcli with --offline support")

        def edit(*args: str, data: str = "") -> str:
            return subprocess.run(
                cmd + ["connection", *args],
                input=data,
                text=True,
                capture_output=True,
                check=True,
                timeout=10,
            ).stdout

        (name, static), (_, auto) = profile_changes()
        profile = edit("add", "type", "ethernet", "con-name", name, *static)
        secondary = "192.0.2.42/24"
        profile = edit("modify", "+ipv4.addresses", secondary, data=profile)
        result = configparser.ConfigParser()
        result.read_string(edit("modify", *auto, data=profile))
        self.assertEqual(result["ipv4"]["method"], "auto")
        self.assertNotIn("gateway", result["ipv4"])
        self.assertEqual(result["ipv4"]["address1"], secondary)
        self.assertNotIn("address2", result["ipv4"])


if __name__ == "__main__":
    unittest.main()
