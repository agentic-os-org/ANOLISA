"""Exercise both documented replica checks against INFO replication output."""

import re
import shutil
import subprocess
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "devops" / "redis-admin"


@unittest.skipUnless(shutil.which("grep"), "requires grep")
class RedisReplicationDocsTests(unittest.TestCase):
    def test_disconnected_replica_reports_downtime_even_without_recent_io(self) -> None:
        fields = [
            "role:slave",
            "master_link_status:down",
            "master_last_io_seconds_ago:-1",
            "master_sync_in_progress:0",
            "master_link_down_since_seconds:73",
        ]
        reply = "# Replication\r\n" + "\r\n".join(fields) + "\r\n"
        for name in ("SKILL.md", "references/diagnostics-quickref.md"):
            with self.subTest(document=name):
                # Markdown tables escape both the pipeline and grep alternation.
                doc = (SKILL / name).read_text(encoding="utf-8").replace(r"\|", "|")
                # The initial health check only displays role and replica count.
                patterns = re.findall(
                    r"redis-cli --raw INFO replication \| grep -E "
                    r"'([^']*master_link_status[^']*)'",
                    doc,
                )
                self.assertEqual(len(patterns), 1)
                result = subprocess.run(
                    ["grep", "-E", patterns[0]],
                    input=reply,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=5,
                )
                self.assertEqual(result.stdout.splitlines(), fields)
