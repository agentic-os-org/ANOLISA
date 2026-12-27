"""Keep SSH reachable after every command of the documented iptables setup."""

import re
import shlex
import unittest
from pathlib import Path

GUIDE = (
    Path(__file__).resolve().parents[1]
    / "system-admin/alinux-admin/references/iptables-guide.md"
)
LOCKED_DOWN = [
    "iptables -A INPUT -p tcp --dport 22 -j ACCEPT",
    "iptables -P INPUT DROP",
]


def commands(heading):
    """Return the iptables commands of the first block below a heading."""
    section = GUIDE.read_text(encoding="utf-8").split(f"### {heading}\n", 1)[1]
    block = re.search(r"```bash\n(.*?)```", section, re.S).group(1)
    lines = (line.strip() for line in block.splitlines())
    return [line.replace("sudo ", "", 1) for line in lines if "iptables " in line and line[0] != "#"]


class InputChain:
    """Model the INPUT policy and the rules that match an SSH packet."""

    def __init__(self):
        self.policy = "ACCEPT"
        self.rules = []

    def run(self, command):
        args = shlex.split(command)[1:]
        if "-t" in args:
            return
        if args[:2] == ["-P", "INPUT"]:
            self.policy = args[2]
        elif args == ["-F"]:
            self.rules = []
        elif args[:2] == ["-A", "INPUT"]:
            self.rules.append((args[2:-2], args[-1] if args[-2] == "-j" else "LOG"))

    def ssh_verdict(self, state):
        for match, target in self.rules:
            hit = (
                not match
                or match == ["-p", "tcp", "--dport", "22"]
                or ("--ctstate" in match and state in match[-1].split(","))
            )
            if hit and target in ("ACCEPT", "DROP"):
                return target
        return self.policy


class IptablesOrderDocsTests(unittest.TestCase):
    def check(self, heading, setup=()):
        chain = InputChain()
        for command in setup:
            chain.run(command)
        for command in commands(heading):
            chain.run(command)
            for state in ("ESTABLISHED", "NEW"):
                self.assertEqual(chain.ssh_verdict(state), "ACCEPT", f"{state} after {command}")
        return chain

    def test_basic_config_keeps_ssh_open_and_ends_locked_down(self):
        for setup in ((), LOCKED_DOWN):
            with self.subTest(setup=setup):
                chain = self.check("基础服务器配置", setup)
                self.assertEqual(chain.policy, "DROP")
                self.assertEqual(chain.rules[-1], ([], "DROP"))

    def test_default_policy_keeps_ssh_open(self):
        self.assertEqual(self.check("设置默认策略").policy, "DROP")

    def test_flush_keeps_ssh_open(self):
        self.assertEqual(self.check("清空规则", LOCKED_DOWN).rules, [])


if __name__ == "__main__":
    unittest.main()
