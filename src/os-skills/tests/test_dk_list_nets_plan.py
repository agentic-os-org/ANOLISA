#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Plan, CLI and documentation coverage for the Docker network preflight."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DOCKER_ADMIN = ROOT / "devops" / "docker-admin"
SCRIPT = DOCKER_ADMIN / "scripts" / "docker_prune_plan.py"
SKILL = DOCKER_ADMIN / "SKILL.md"
CHECKLIST = DOCKER_ADMIN / "references" / "network-inventory-checklist.md"


def load_planner():
    spec = importlib.util.spec_from_file_location("docker_prune_plan_plan", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError("unable to load docker prune planner")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NetworkPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.planner = load_planner()

    def test_plan_records_network_review_notes_for_bounded_and_unbounded_plans(self) -> None:
        bounded = "\n".join(self.planner.build_plan(until="24h")["network_review"])
        unbounded = "\n".join(self.planner.build_plan()["network_review"])
        self.assertIn("Created timestamp", bounded)
        self.assertNotIn("Without an until cutoff", bounded)
        self.assertIn("Without an until cutoff", unbounded)
        self.assertNotIn("Created timestamp", unbounded)

    def test_render_plan_orders_network_review_before_volume_review_and_steps(self) -> None:
        plan = self.planner.build_plan(until="24h", volumes=True, build_cache=True)
        rendered = self.planner.render_plan(plan)
        positions = [
            rendered.index("docker network ls"),
            rendered.index("docker network inspect"),
            rendered.index("Review custom networks"),
            rendered.index("# Volume review"),
            rendered.index("docker system prune"),
        ]
        self.assertEqual(positions, sorted(positions))

    def test_render_plan_omits_volume_review_without_volumes(self) -> None:
        rendered = self.planner.render_plan(self.planner.build_plan(until="24h"))
        self.assertIn("Review custom networks", rendered)
        self.assertNotIn("# Volume review", rendered)

    def test_render_plan_never_emits_network_removal_commands(self) -> None:
        for flags in ({}, {"until": "24h", "volumes": True}):
            with self.subTest(**flags):
                rendered = self.planner.render_plan(self.planner.build_plan(**flags))
                self.assertNotIn("docker network rm", rendered)
                self.assertNotIn("docker network prune", rendered)

    def test_plan_inventory_contains_network_commands_once(self) -> None:
        inventory = self.planner.build_plan(until="24h", volumes=True)["inventory"]
        self.assertEqual(inventory.count(self.planner.NETWORK_INVENTORY), 1)
        self.assertEqual(inventory.count(self.planner._network_inspect_command()), 1)


class NetworkPlanCliTests(unittest.TestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPT), *args],
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_cli_accepts_duration_and_timestamp_cutoffs_with_network_preflight(self) -> None:
        for value in ("24h", "2026-12-28T00:00:00Z"):
            with self.subTest(until=value):
                result = self.run_cli("--until", value)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("docker network ls", result.stdout)
                self.assertIn("docker network inspect", result.stdout)
                self.assertLess(
                    result.stdout.index("docker network ls"),
                    result.stdout.index("docker system prune"),
                )
                self.assertIn("until=" + value, result.stdout)

    def test_cli_all_and_build_cache_include_network_preflight(self) -> None:
        result = self.run_cli("--all", "--build-cache")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(
            result.stdout.index("docker network ls"),
            result.stdout.index("docker system prune -a"),
        )
        self.assertIn("docker builder prune", result.stdout)


class NetworkDocumentationTests(unittest.TestCase):
    def test_skill_links_network_checklist_and_commands(self) -> None:
        text = SKILL.read_text(encoding="utf-8")
        self.assertIn("references/network-inventory-checklist.md", text)
        self.assertIn("docker network ls --filter type=custom", text)
        self.assertIn("docker network inspect", text)

    def test_checklist_keeps_planner_commands(self) -> None:
        text = CHECKLIST.read_text(encoding="utf-8")
        self.assertIn("docker network ls --filter type=custom", text)
        self.assertIn("docker network inspect", text)
        self.assertIn("endpoints={{len .Containers}}", text)


if __name__ == "__main__":
    unittest.main()
