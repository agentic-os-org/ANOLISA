#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Offline regression tests for the all-image and volume prune split."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "docker-admin"
    / "scripts"
    / "docker_prune_plan.py"
)
SKILL = SCRIPT.parent.parent / "SKILL.md"


def load_planner():
    spec = importlib.util.spec_from_file_location("docker_prune_plan", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load docker prune planner")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SplitPrunePlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.planner = load_planner()

    def test_all_images_and_volumes_without_cutoff_are_split(self):
        plan = self.planner.build_plan(all_images=True, volumes=True)
        self.assertEqual(
            plan["steps"], ["docker system prune -a", "docker volume prune"]
        )
        self.assertTrue(plan["split_volumes"])

    def test_all_images_and_volumes_with_cutoff_are_split(self):
        plan = self.planner.build_plan(
            until="24h", all_images=True, volumes=True
        )
        self.assertEqual(
            plan["steps"],
            [
                "docker system prune -a --filter until=24h",
                "docker volume prune",
            ],
        )
        self.assertTrue(plan["split_volumes"])

    def test_volume_only_keeps_existing_combined_system_step(self):
        plan = self.planner.build_plan(volumes=True)
        self.assertEqual(plan["steps"], ["docker system prune --volumes"])
        self.assertFalse(plan["split_volumes"])

    def test_cache_stays_after_split_volume_steps(self):
        for until, expected in (
            (None, ["docker system prune -a", "docker volume prune", "docker builder prune"]),
            ("12h", ["docker system prune -a --filter until=12h", "docker volume prune", "docker builder prune --filter until=12h"]),
        ):
            with self.subTest(until=until):
                plan = self.planner.build_plan(
                    until=until, all_images=True, volumes=True, build_cache=True
                )
                self.assertEqual(plan["steps"], expected)

    def test_matrix_never_emits_a_forbidden_combination(self):
        for until in (None, "24h"):
            for all_images in (False, True):
                for volumes in (False, True):
                    with self.subTest(until=until, all_images=all_images):
                        plan = self.planner.build_plan(
                            until=until,
                            all_images=all_images,
                            volumes=volumes,
                        )
                        for step in plan["steps"]:
                            if all_images and volumes:
                                self.assertNotIn(
                                    "docker system prune -a --volumes", step
                                )
                            self.assertFalse(
                                "--filter until=" in step and "--volumes" in step
                            )

    def test_metadata_and_rendered_plan_match_split(self):
        for until in (None, "24h"):
            with self.subTest(until=until):
                plan = self.planner.build_plan(
                    until=until, all_images=True, volumes=True
                )
                self.assertTrue(plan["split_volumes"])
                rendered = self.planner.render_plan(
                    plan
                )
                system = rendered.index("docker system prune -a")
                volume = rendered.index("docker volume prune")
                self.assertLess(system, volume)
                self.assertGreater(rendered.find("docker system df", system), system)
                self.assertNotIn("docker system prune -a --volumes", rendered)
        self.assertIn("has no time filter", rendered)


class SplitPruneCliTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-I", str(SCRIPT), *args],
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_cli_without_cutoff_prints_two_commands(self):
        result = self.run_cli("--all", "--volumes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("docker system prune -a", result.stdout)
        self.assertIn("docker volume prune", result.stdout)
        self.assertNotIn("docker system prune -a --volumes", result.stdout)

    def test_cli_with_cutoff_filters_only_system_step(self):
        result = self.run_cli("--all", "--volumes", "--until", "24h")
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = [line for line in result.stdout.splitlines() if line.startswith("docker ")]
        self.assertIn("docker system prune -a --filter until=24h", commands)
        self.assertIn("docker volume prune", commands)
        self.assertNotIn("docker volume prune --filter until=24h", commands)

    def test_cli_never_executes_docker(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "docker-called"
            fake = Path(directory) / "docker"
            fake.write_text("#!/bin/sh\necho called > " + str(marker) + "\n")
            fake.chmod(0o755)
            env = dict(os.environ)
            env["PATH"] = str(directory) + os.pathsep + env.get("PATH", "")
            result = subprocess.run(
                [sys.executable, "-B", "-I", str(SCRIPT), "--all", "--volumes"],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(marker.exists())


class SplitPruneDocumentationTests(unittest.TestCase):
    def test_skill_documents_split(self):
        text = SKILL.read_text(encoding="utf-8")
        for expected in (
            "docker system prune -a",
            "docker volume prune",
            "--all --volumes",
        ):
            self.assertIn(expected, text)

    def test_skill_rejects_single_all_volume_wipe(self):
        text = SKILL.read_text(encoding="utf-8")
        self.assertIn("one `docker system prune -a --volumes` wipe", text)


if __name__ == "__main__":
    unittest.main()
