#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Pin the qwenpaw-usage Docker and migration docs to QwenPaw's runtime.

Reference values come from QwenPaw's deploy/Dockerfile, docker-compose.yml
and API routers: QWENPAW_ENABLED_CHANNELS defaults to empty,
QWENPAW_DISABLED_CHANNELS defaults to imessage, backups live in
/app/working.backups, readiness is /api/healthz (there is no
/api/agent/status route), uploads are unlimited unless
QWENPAW_UPLOAD_MAX_SIZE_MB is set, and provider credentials live in
~/.qwenpaw.secret/ outside the working directory.
"""

from __future__ import annotations

import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "ai" / "qwenpaw-usage" / "SKILL.md"


def _text() -> str:
    return SKILL.read_text(encoding="utf-8")


def _code_blocks(text: str, lang: str) -> list[str]:
    blocks, current, fence = [], [], None
    for line in text.splitlines():
        if line.startswith("```"):
            if fence is None:
                fence, current = line[3:].strip(), []
            else:
                if fence == lang:
                    blocks.append("\n".join(current))
                fence = None
            continue
        if fence is not None:
            current.append(line)
    return blocks


def _env_table(text: str) -> dict[str, tuple[str, str]]:
    rows = {}
    for line in text.splitlines():
        if not line.startswith("| `QWENPAW_"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        rows[cells[0].strip("`")] = (cells[1].strip("`"), cells[2])
    return rows


class DockerDocsTests(unittest.TestCase):
    def test_env_table_matches_image_defaults(self):
        rows = _env_table(_text())
        self.assertEqual(rows["QWENPAW_WORKING_DIR"][0], "/app/working")
        self.assertEqual(rows["QWENPAW_SECRET_DIR"][0], "/app/working.secret")
        self.assertEqual(rows["QWENPAW_BACKUP_DIR"][0], "/app/working.backups")
        self.assertEqual(rows["QWENPAW_PORT"][0], "8088")
        enabled_default = rows["QWENPAW_ENABLED_CHANNELS"][0]
        self.assertTrue(enabled_default)
        for channel in ("discord", "telegram", "dingtalk", "feishu", "qq", "console"):
            self.assertNotIn(channel, enabled_default)
        self.assertTrue(rows["QWENPAW_DISABLED_CHANNELS"][0].startswith("imessage"))

    def test_compose_and_run_mount_backups_volume(self):
        text = _text()
        compose = next(b for b in _code_blocks(text, "yaml") if "qwenpaw-backups:" in b)
        self.assertRegex(compose, r"qwenpaw-backups:\s*\n\s*name: qwenpaw-backups")
        self.assertIn("qwenpaw-backups:/app/working.backups", compose)
        self.assertIn("qwenpaw-data:/app/working", compose)
        self.assertIn("qwenpaw-secrets:/app/working.secret", compose)
        self.assertIn("init: true", compose)
        run = next(
            b for b in _code_blocks(text, "bash")
            if "docker run -d" in b and "qwenpaw-backups:/app/working.backups" in b
        )
        self.assertIn("-v qwenpaw-backups:/app/working.backups", run)
        self.assertIn("-v qwenpaw-data:/app/working", run)
        self.assertIn("-v qwenpaw-secrets:/app/working.secret", run)

    def test_status_check_and_upload_limit_match_runtime(self):
        text = _text()
        self.assertNotIn("/api/agent/status", text)
        self.assertRegex(text, r"(?:localhost|127\.0\.0\.1):8088/api/healthz")
        self.assertNotIn("最大 100 MB", text)
        self.assertIn("QWENPAW_UPLOAD_MAX_SIZE_MB", text)

    def test_migration_documents_and_restores_secret_volume(self):
        text = _text()
        self.assertIn("~/.qwenpaw.secret/", text)
        self.assertIn("providers.json", text)
        self.assertIn("envs.json", text)
        self.assertRegex(text, r"docker volume inspect[^\n]*qwenpaw-secrets")
        self.assertIn("--strip-components=1", text)
        self.assertRegex(text, r"tar[^\n]*czf[^\n]*\.tar\.gz")
        self.assertIn("config.json", text)
        self.assertIn("workspaces/", text)

    def test_cron_reference_remains_valid(self):
        text = _text()
        cli = next(b for b in _code_blocks(text, "bash") if "qwenpaw cron create" in b)
        for flag in ("--type", "--name", "--cron", "--channel",
                     "--target-user", "--target-session", "--text"):
            self.assertIn(flag, cli)
        for command in ("cron list", "cron get", "cron state", "cron pause",
                        "cron resume", "cron run", "cron delete"):
            self.assertIn(command, cli)
        table = next(b for b in _code_blocks(text, "") if "30 8 * * 1-5" in b)
        for expr in ("0 9 * * *", "0 */2 * * *", "30 8 * * 1-5",
                     "*/15 * * * *", "0 0 * * 0"):
            self.assertIn(expr, table)


if __name__ == "__main__":
    unittest.main()
