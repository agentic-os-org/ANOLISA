"""Check the documented systemd services and backup timer."""

import re
import unittest
from pathlib import Path

GUIDE = (
    Path(__file__).resolve().parents[1]
    / "system-admin/alinux-admin/references/systemd-units.md"
)


def unit(name):
    """Return the documented unit file as {section: [(key, value), ...]}."""
    text = GUIDE.read_text(encoding="utf-8")
    body = re.search(
        rf"```ini\n# /etc/systemd/system/{re.escape(name)}\n(.*?)```", text, re.S
    ).group(1)
    sections = {}
    current = None
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("["):
            current = sections.setdefault(line.strip("[]"), [])
        elif line and not line.startswith("#"):
            key, _, value = line.partition("=")
            current.append((key, value))
    return sections


class SystemdTimerDocsTests(unittest.TestCase):
    def test_daemon_gets_writable_state_and_logs_on_first_start(self):
        service = dict(unit("myapp.service")["Service"])
        self.assertEqual(service["ProtectSystem"], "strict")
        for key in ("StateDirectory", "LogsDirectory"):
            self.assertEqual(service.get(key), "myapp")
            self.assertEqual(service[key + "Mode"], "0750")

    def test_backup_directory_is_prepared_before_enabling_timer(self):
        service = dict(unit("db-backup.service")["Service"])
        self.assertEqual(service["ProtectSystem"], "strict")
        path = service["ReadWritePaths"]
        self.assertEqual(path, "/var/backups/db")
        guide = GUIDE.read_text(encoding="utf-8")
        before, _ = guide.split("systemctl enable --now db-backup.timer", 1)
        self.assertIn(f"test ! -e {path}", before)
        self.assertIn(
            f"install -d -o {service['User']} -g {service['Group']} -m 0700 {path}",
            before,
        )
        self.assertRegex(before, rf"sudo -u {service['User']} .*cd {path} && test -w ")

    def test_timer_only_starts_the_service_on_schedule(self):
        timer = unit("db-backup.timer")
        self.assertIn("OnCalendar", dict(timer["Timer"]))
        for key, value in timer["Unit"]:
            self.assertNotIn("db-backup.service", value, f"{key} starts the job early")

    def test_service_is_not_enabled_at_boot(self):
        self.assertNotIn("Install", unit("db-backup.service"))


if __name__ == "__main__":
    unittest.main()
