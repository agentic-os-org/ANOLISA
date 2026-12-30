# SPDX-License-Identifier: Apache-2.0
"""Check the documented SSH key deployment and sshd settings."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

DOC = Path(__file__).resolve().parents[1] / "system-admin/alinux-admin/references/networking.md"
SSHD = shutil.which("sshd", path=f"{os.environ.get('PATH', '')}:/usr/sbin:/usr/local/sbin")


def section(heading):
    text = DOC.read_text(encoding="utf-8")
    return re.split(r"\n#{2,3} ", text.split(f"\n### {heading}\n", 1)[1])[0]


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class KeyDeploymentTests(unittest.TestCase):
    def deploy(self, home):
        """Run the manual command with an ssh stub that uses umask 002."""
        with tempfile.TemporaryDirectory() as tmp:
            client = Path(tmp)
            (client / ".ssh").mkdir()
            (client / ".ssh/id_ed25519.pub").write_text("ssh-ed25519 AAAA new\n")
            stub = client / "ssh"
            stub.write_text(f"#!/bin/bash\nexport HOME='{home}'; umask 002; shift; exec bash -c \"$*\"\n")
            stub.chmod(0o755)
            block = re.search(r"```bash\n(.*?)```", section("生成和部署密钥"), re.S).group(1)
            command = block[block.index("cat ~/.ssh/id_ed25519.pub"):]
            subprocess.run(
                ["bash", "-c", command], check=True, timeout=30,
                env={"HOME": tmp, "PATH": f"{tmp}:{os.environ['PATH']}"},
            )

    def test_new_and_existing_key_files_are_not_group_writable(self):
        for existing in (False, True):
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as home:
                ssh_dir = Path(home) / ".ssh"
                keys = ssh_dir / "authorized_keys"
                if existing:
                    ssh_dir.mkdir()
                    keys.write_text("ssh-ed25519 AAAA old\n")
                    ssh_dir.chmod(0o775)
                    keys.chmod(0o664)
                self.deploy(home)
                old = ["ssh-ed25519 AAAA old"] if existing else []
                self.assertEqual(keys.read_text().splitlines(), [*old, "ssh-ed25519 AAAA new"])
                for path in (ssh_dir, keys):
                    self.assertEqual(path.stat().st_mode & 0o022, 0, path.name)


class SshdSettingsTests(unittest.TestCase):
    @unittest.skipUnless(SSHD and shutil.which("ssh-keygen"), "needs sshd and ssh-keygen")
    def test_documented_settings_win_over_vendor_drop_ins(self):
        text = section("sshd_config 基本设置")
        path = Path(re.search(r"sudoedit (/etc/ssh/\S+?)`", text).group(1))
        settings = re.search(r"```\n(.*?)```", text, re.S).group(1)
        checks = re.search(r"sshd -T \| grep -E '(.*?)'", section("验证和重启")).group(1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            drop_ins = root / "sshd_config.d"
            drop_ins.mkdir()
            (drop_ins / "50-vendor.conf").write_text(
                "X11Forwarding yes\nPasswordAuthentication yes\nPermitRootLogin yes\n"
            )
            main = root / "sshd_config"
            main.write_text(f"Include {drop_ins}/*.conf\n")
            subprocess.run(["ssh-keygen", "-qt", "ed25519", "-N", "", "-f", root / "key"], check=True, timeout=30)
            target = root / path.relative_to("/etc/ssh")
            with target.open("a") as config:
                config.write(settings)
            result = subprocess.run(
                [SSHD, "-T", "-f", main, "-h", root / "key"],
                capture_output=True, text=True, timeout=30,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        shown = [line for line in result.stdout.splitlines() if re.search(checks, line)]
        effective = " ".join(shown).lower().split()
        for line in settings.splitlines():
            if line and not line.startswith("#"):
                name, *values = line.lower().split()
                with self.subTest(setting=name):
                    self.assertIn(name, effective)
                    for value in values:
                        if name == "allowgroups":
                            self.assertIn(f"allowgroups {value}", shown)
                        else:
                            self.assertIn(f"{name} {value}", shown)

    def test_effective_settings_are_checked_before_restart(self):
        text = section("验证和重启")
        self.assertLess(text.index("sshd -T | grep"), text.index("systemctl restart sshd"))


if __name__ == "__main__":
    unittest.main()
