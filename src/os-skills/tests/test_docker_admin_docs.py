#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Keep docker-admin's prune guidance aligned with Docker CLI behavior.

Docker CLI rejects `docker system prune --filter until=... --volumes` with
`ERROR: The "until" filter is not supported with "--volumes"` before pruning
anything. The skill and its cleanup checklist must document the two-step
sequence instead of claiming the time window simply skips volumes.
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1] / "devops" / "docker-admin"
SKILL = SKILL_DIR / "SKILL.md"
CHECKLIST = SKILL_DIR / "references" / "cleanup-safety-checklist.md"
PLANNER = SKILL_DIR / "scripts" / "docker_prune_plan.py"


class DockerAdminPruneDocsTests(unittest.TestCase):
    def test_skill_no_longer_claims_time_window_skips_volumes(self) -> None:
        text = SKILL.read_text(encoding="utf-8")
        self.assertNotIn("does\nnot apply to volumes", text)
        self.assertNotIn("does not apply to volumes", text)

    def test_skill_documents_rejected_combination_and_two_step_sequence(self) -> None:
        text = SKILL.read_text(encoding="utf-8")
        self.assertIn(
            'ERROR: The "until" filter is not supported with "--volumes"', text
        )
        self.assertIn("docker system prune --filter until=24h", text)
        self.assertIn("docker volume prune", text)
        self.assertIn("scripts/docker_prune_plan.py", text)

    def test_skill_keeps_existing_prune_table_entries(self) -> None:
        text = SKILL.read_text(encoding="utf-8")
        self.assertIn(
            "| `docker volume prune` | unused **anonymous** volumes only "
            "(named volumes survive) | high (anonymous volumes can still hold data) |",
            text,
        )
        self.assertIn(
            "| `docker system prune -a --volumes` | all of the above, plus "
            "unreferenced images and anonymous volumes | **extreme** |",
            text,
        )

    def test_checklist_documents_rejected_combination(self) -> None:
        text = CHECKLIST.read_text(encoding="utf-8")
        self.assertIn("docker system prune --filter until=... --volumes", text)
        self.assertIn("docker volume prune", text)

    def test_checklist_allows_plain_volume_prune_with_confirmation(self) -> None:
        text = CHECKLIST.read_text(encoding="utf-8")
        self.assertNotIn("No `docker volume prune [-a]`", text)
        self.assertIn("No `docker volume prune -a`", text)
        self.assertIn("without explicit confirmation", text)

    def test_planner_script_exists_and_is_executable(self) -> None:
        self.assertTrue(PLANNER.is_file())
        self.assertTrue(PLANNER.stat().st_mode & 0o111)

    def test_planner_output_matches_documented_commands(self) -> None:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(PLANNER), "--until", "24h", "--volumes"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        skill_text = SKILL.read_text(encoding="utf-8")
        for command in (
            "docker system prune --filter until=24h",
            "docker volume prune",
        ):
            self.assertIn(command, result.stdout)
            self.assertIn(command, skill_text)


if __name__ == "__main__":
    unittest.main()
