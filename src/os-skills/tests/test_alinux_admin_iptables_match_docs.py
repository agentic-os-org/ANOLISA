# SPDX-License-Identifier: Apache-2.0
"""Apply documented iptables rules on top of the documented base setup."""

import ipaddress
import re
import shlex
import unittest
from pathlib import Path

GUIDE = (
    Path(__file__).resolve().parents[1]
    / "system-admin/alinux-admin/references/iptables-guide.md"
)


def blocks(heading):
    section = GUIDE.read_text(encoding="utf-8").split(f"### {heading}\n", 1)[1]
    section = re.split(r"\n#{2,3} ", section, maxsplit=1)[0]
    return re.findall(r"```bash\n(.*?)```", section, re.S)


def matches(options, packet):
    """Return whether a rule matches a new TCP connection."""
    args = iter(options)
    for option in args:
        if option == "--syn":
            continue
        value = next(args)
        if option == "-m":
            continue
        if option == "-s":
            hit = ipaddress.ip_address(packet["src"]) in ipaddress.ip_network(value)
        elif option in ("--dport", "--dports"):
            hit = str(packet["dport"]) in value.split(",")
        elif option == "--connlimit-above":
            hit = packet.get("connections", 1) > int(value)
        elif option == "-p":
            hit = value == "tcp"
        elif option == "-i":
            hit = value != "lo"
        elif option == "--ctstate":
            hit = "NEW" in value.split(",")
        elif option == "--icmp-type":
            hit = False
        else:
            raise AssertionError(f"unknown option {option}")
        if not hit:
            return False
    return True


class IptablesMatchDocsTests(unittest.TestCase):
    def setUp(self):
        self.policy, self.rules = "ACCEPT", []
        self.apply("\n".join(blocks("基础服务器配置")))

    def apply(self, block):
        for line in block.splitlines():
            if not line.startswith("iptables "):
                continue
            action, chain, *args = shlex.split(line)[1:] + [""]
            args = args[:-1]
            if action == "-P" and chain == "INPUT":
                self.policy = args[0]
            elif action == "-F":
                self.rules = []
            elif action in ("-A", "-I") and chain == "INPUT":
                index = len(self.rules)
                if action == "-I":
                    index = int(args.pop(0)) - 1 if args[0].isdigit() else 0
                self.assertLessEqual(index, len(self.rules), line)
                jump = args.index("-j")
                self.rules.insert(index, (args[:jump], args[jump + 1]))

    def verdict(self, src, dport, **extra):
        packet = {"src": src, "dport": dport, **extra}
        for options, target in self.rules:
            if target != "LOG" and matches(options, packet):
                return target
        return self.policy

    def test_address_rules(self):
        self.apply(blocks("限制特定 IP")[0])
        self.assertEqual(self.verdict("10.0.0.100", 80), "DROP")
        self.assertEqual(self.verdict("192.168.1.100", 8080), "ACCEPT")
        self.assertEqual(self.verdict("192.168.1.7", 8080), "ACCEPT")
        self.assertEqual(self.verdict("203.0.113.2", 80), "ACCEPT")
        self.assertEqual(self.verdict("203.0.113.2", 8080), "DROP")

    def test_port_is_open_only_to_the_documented_subnet(self):
        self.apply(blocks("限制特定端口的源 IP")[0])
        self.assertEqual(self.verdict("192.168.1.7", 3306), "ACCEPT")
        self.assertEqual(self.verdict("203.0.113.2", 3306), "DROP")

    def test_connection_limit(self):
        self.apply(blocks("限制连接数")[0])
        self.assertEqual(self.verdict("203.0.113.2", 80, connections=10), "ACCEPT")
        self.assertEqual(self.verdict("203.0.113.2", 80, connections=11), "DROP")


if __name__ == "__main__":
    unittest.main()
