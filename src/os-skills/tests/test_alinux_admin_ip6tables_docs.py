# SPDX-License-Identifier: Apache-2.0
"""Check that the iptables guide also covers IPv6."""

import re
import shlex
import unittest
from pathlib import Path

GUIDE = (
    Path(__file__).resolve().parents[1]
    / "system-admin/alinux-admin/references/iptables-guide.md"
)


def commands(heading):
    """Return the commands of all shell blocks below a heading."""
    section = GUIDE.read_text(encoding="utf-8").split(f"### {heading}\n", 1)[1]
    section = re.split(r"\n#{2,3} ", section, maxsplit=1)[0]
    blocks = "".join(re.findall(r"```bash\n(.*?)```", section, re.S))
    lines = (line.strip().removeprefix("sudo ") for line in blocks.splitlines())
    return [line for line in lines if line and not line.startswith("#")]


class Ip6tablesDocsTests(unittest.TestCase):
    def test_switching_handles_both_services(self):
        for heading, actions in (
            ("切换到 iptables", ("enable", "start")),
            ("切换回 firewalld", ("stop", "disable")),
        ):
            for action in actions:
                with self.subTest(heading=heading, action=action):
                    self.assertIn(
                        f"systemctl {action} iptables ip6tables", commands(heading)
                    )

    def test_packages_are_installed_before_firewalld_stops(self):
        steps = commands("切换到 iptables")
        self.assertLess(
            steps.index("yum install iptables-services"),
            steps.index("systemctl stop firewalld"),
        )

    def test_ipv6_rules_are_saved_and_restored(self):
        self.assertIn("ip6tables-save > /etc/sysconfig/ip6tables", commands("保存规则"))
        self.assertIn("ip6tables-restore < /etc/sysconfig/ip6tables", commands("恢复规则"))

    def test_ipv6_setup_locks_down_without_cutting_off_the_host(self):
        policy, rules = "DROP", []
        for command in commands("IPv6 配置"):
            name, *args = shlex.split(command)
            self.assertEqual(name, "ip6tables")
            if args[:2] == ["-P", "INPUT"]:
                policy = args[2]
            elif args == ["-F"]:
                rules = []
            elif args[:2] == ["-A", "INPUT"]:
                rules.append((" ".join(args[2:-2]), args[-1]))
            accepted = [match for match, target in rules if target == "ACCEPT"]
            if policy == "DROP" or ("", "DROP") in rules:
                with self.subTest(command=command):
                    self.assertIn("-p tcp --dport 22", accepted)
                    self.assertIn("-p ipv6-icmp", accepted)
                    self.assertIn("-m conntrack --ctstate ESTABLISHED,RELATED", accepted)
        self.assertEqual(policy, "DROP")
        self.assertEqual(rules[-1], ("", "DROP"))


if __name__ == "__main__":
    unittest.main()
