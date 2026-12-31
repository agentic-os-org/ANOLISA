# SPDX-License-Identifier: Apache-2.0
"""Check that the documented NAT examples also allow the forwarded traffic."""

import ipaddress
import re
import shlex
import unittest
from pathlib import Path

GUIDE = (
    Path(__file__).resolve().parents[1]
    / "system-admin/alinux-admin/references/iptables-guide.md"
)
# Packets as the FORWARD chain sees them, after DNAT and before SNAT.
DNAT_NEW = {"-i": "eth0", "-o": "eth1", "-s": "203.0.113.2", "-d": "192.168.1.100",
            "--dport": "80", "--ctstate": "NEW"}
DNAT_REPLY = {"-i": "eth1", "-o": "eth0", "-s": "192.168.1.100", "-d": "203.0.113.2",
              "--dport": "50000", "--ctstate": "ESTABLISHED"}
SNAT_NEW = {"-i": "eth1", "-o": "eth0", "-s": "192.168.1.7", "-d": "203.0.113.2",
            "--dport": "443", "--ctstate": "NEW"}
SNAT_REPLY = {"-i": "eth0", "-o": "eth1", "-s": "203.0.113.2", "-d": "192.168.1.7",
              "--dport": "50000", "--ctstate": "ESTABLISHED"}
UNRELATED = {**DNAT_NEW, "--dport": "22"}


def section(heading):
    text = GUIDE.read_text(encoding="utf-8").split(f"### {heading}", 1)[1]
    return re.split(r"\n#{2,3} ", text, maxsplit=1)[0]


def matches(options, packet):
    for option, value in zip(options[::2], options[1::2]):
        if option in ("-m", "-p"):
            continue
        if option in ("-s", "-d"):
            hit = ipaddress.ip_address(packet[option]) in ipaddress.ip_network(value)
        else:
            hit = packet[option] in value.split(",")
        if not hit:
            return False
    return True


class IptablesForwardDocsTests(unittest.TestCase):
    def setUp(self):
        # A chain that ends with a reject rule, as iptables-services ships it.
        self.rules = [([], "REJECT")]

    def apply(self, text):
        for line in text.splitlines():
            args = shlex.split(line, comments=True)
            if args and args[0] == "iptables":
                args = args[1:]
            if args[:2] == ["-I", "FORWARD"]:
                index = int(args[2]) - 1
                self.assertLessEqual(index, len(self.rules), line)
                self.rules.insert(index, (args[3:-2], args[-1]))
            elif args[:2] == ["-A", "FORWARD"]:
                self.rules.append((args[2:-2], args[-1]))

    def verdict(self, packet):
        return next((target for match, target in self.rules if matches(match, packet)), "DROP")

    def test_port_forwarding(self):
        self.apply(section("放行转发流量"))
        self.apply(section("DNAT"))
        self.assertEqual(self.verdict(DNAT_NEW), "ACCEPT")
        self.assertEqual(self.verdict(DNAT_REPLY), "ACCEPT")
        self.assertEqual(self.verdict(UNRELATED), "REJECT")

    def test_port_forwarding_applies_to_the_external_interface(self):
        rule = next(line for line in section("DNAT").splitlines() if "PREROUTING -" in line)
        self.assertIn("-i eth0", rule)

    def test_outbound_access(self):
        self.apply(section("放行转发流量"))
        self.apply(section("SNAT"))
        self.assertEqual(self.verdict(SNAT_NEW), "ACCEPT")
        self.assertEqual(self.verdict(SNAT_REPLY), "ACCEPT")
        self.assertEqual(self.verdict(DNAT_NEW), "REJECT")

    def test_rule_file_example(self):
        self.rules = []
        self.apply(section("规则文件格式"))
        self.assertEqual(self.verdict(SNAT_NEW), "ACCEPT")
        self.assertEqual(self.verdict(SNAT_REPLY), "ACCEPT")
        self.assertEqual(self.verdict(DNAT_NEW), "DROP")


if __name__ == "__main__":
    unittest.main()
