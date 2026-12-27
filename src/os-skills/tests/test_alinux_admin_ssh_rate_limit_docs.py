"""Check that no earlier rule bypasses the documented SSH rate limits."""

import re
import shlex
import unittest
from pathlib import Path

REFERENCES = Path(__file__).resolve().parents[1] / "system-admin/alinux-admin/references"
ALLOW_SSH = "-p tcp --dport 22 -j ACCEPT"


def block(name, heading):
    text = (REFERENCES / name).read_text(encoding="utf-8")
    return re.search(r"```bash\n(.*?)```", text.split(f"### {heading}\n", 1)[1], re.S).group(1)


def apply_iptables(script, chain):
    """Apply -A, -I and "-C ... ||" commands for INPUT to a list of rules."""
    script = script.replace("\\\n", " ").replace("||\n", "|| ")
    for line in script.splitlines():
        check, _, fallback = line.partition("||")
        if fallback:
            rule = " ".join(shlex.split(check)[3:]).replace(" 2>/dev/null", "")
            if rule in chain:
                continue
            line = fallback
        args = shlex.split(line, comments=True)
        if args[1:3] == ["-A", "INPUT"]:
            chain.append(" ".join(args[3:]))
        elif args[1:3] == ["-I", "INPUT"]:
            chain.insert(int(args[3]) - 1, " ".join(args[4:]))
    return chain


class SshRateLimitDocsTests(unittest.TestCase):
    def test_iptables_limit_precedes_the_ssh_accept_rule(self):
        basic = block("iptables-guide.md", "基础服务器配置")
        limit = block("iptables-guide.md", "SSH 速率限制（防暴力破解）")
        for name, chain in (("empty", []), ("basic", apply_iptables(basic, []))):
            with self.subTest(chain=name):
                rules = apply_iptables(limit, chain)
                count = next(i for i, rule in enumerate(rules) if "--set" in rule)
                drop = next(i for i, rule in enumerate(rules) if "--hitcount" in rule)
                self.assertLess(count, drop)
                self.assertLess(drop, rules.index(ALLOW_SSH))
                self.assertEqual(rules.count(ALLOW_SSH), 1)

    def test_firewalld_limit_replaces_the_ssh_service(self):
        text = (REFERENCES / "firewalld.md").read_text(encoding="utf-8")
        blocks = [b for b in re.findall(r"```bash\n(.*?)```", text, re.S) if 'name="ssh" limit' in b]
        self.assertEqual(len(blocks), 1)
        self.assertIn("--remove-service=ssh --permanent", blocks[0])
        self.assertTrue(blocks[0].rstrip().endswith("--reload"))


if __name__ == "__main__":
    unittest.main()
