#!/usr/bin/env python3
"""Offline regression tests for Docker volume inventory planning."""

import importlib.util
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "docker-admin"
    / "scripts"
    / "docker_prune_plan.py"
)
SKILL_PATH = SCRIPT_PATH.parent.parent / "SKILL.md"


def load_planner():
    spec = importlib.util.spec_from_file_location("docker_prune_plan", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("unable to load docker_prune_plan.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_inventory(command, output="", status=0):
    """Run one planned command against a deterministic fake Docker CLI."""
    with tempfile.TemporaryDirectory() as directory:
        fake_docker = Path(directory) / "docker"
        fake_docker.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = volume ] && [ \"$2\" = ls ]; then\n"
            "  printf '%s' \"$FAKE_VOLUME_OUTPUT\"\n"
            "  exit \"$FAKE_VOLUME_STATUS\"\n"
            "fi\n"
            "exit 99\n",
            encoding="utf-8",
        )
        fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)
        environment = os.environ.copy()
        environment["PATH"] = directory + os.pathsep + environment["PATH"]
        environment["FAKE_VOLUME_OUTPUT"] = output
        environment["FAKE_VOLUME_STATUS"] = str(status)
        shell = f"set -eu\n{command}\nprintf 'inventory-finished\\n'\n"
        return subprocess.run(
            ["/bin/sh", "-ec", shell],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )


class EmptyVolumeInventoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.planner = load_planner()

    def test_inventory_commands_are_direct_and_include_driver_context(self):
        commands = self.planner._volume_inventory_commands()

        self.assertEqual(len(commands), 2)
        self.assertTrue(all(command.startswith("docker volume ls ") for command in commands))
        self.assertTrue(all("grep" not in command for command in commands))
        self.assertTrue(all("{{.Name}}" in command for command in commands))
        self.assertTrue(all("{{.Driver}}" in command for command in commands))
        self.assertIn("--filter dangling=true", commands[1])

    def test_volume_plan_contains_both_inventories_without_name_regex(self):
        plan = self.planner.build_plan(until="24h", volumes=True)

        inventory = plan["inventory"]
        self.assertEqual(inventory[-2:], list(self.planner._volume_inventory_commands()))
        self.assertFalse(any("grep -E '^[0-9a-f]" in command for command in inventory))
        self.assertTrue(plan["volumes"])

    def test_empty_full_inventory_is_successful(self):
        command = self.planner._volume_inventory_commands()[0]

        result = run_inventory(command)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "inventory-finished\n")

    def test_empty_dangling_inventory_is_successful(self):
        command = self.planner._volume_inventory_commands()[1]

        result = run_inventory(command)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "inventory-finished\n")

    def test_named_volume_output_is_preserved_for_review(self):
        command = self.planner._volume_inventory_commands()[0]
        fixture = "reports\tlocal\n"

        result = run_inventory(command, fixture)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, fixture + "inventory-finished\n")

    def test_hash_shaped_name_is_not_classified_by_the_inventory(self):
        command = self.planner._volume_inventory_commands()[0]
        fixture = "0123456789abcdef" * 4 + "\tlocal\n"

        result = run_inventory(command, fixture)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, fixture + "inventory-finished\n")

    def test_dangling_candidates_are_preserved_for_review(self):
        command = self.planner._volume_inventory_commands()[1]
        fixture = "anonymous\tlocal\ncache-copy\tlocal\n"

        result = run_inventory(command, fixture)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, fixture + "inventory-finished\n")

    def test_docker_listing_failure_remains_visible(self):
        command = self.planner._volume_inventory_commands()[0]

        result = run_inventory(command, status=7)

        self.assertEqual(result.returncode, 7)
        self.assertNotIn("inventory-finished", result.stdout)

    def test_no_volume_plan_has_no_volume_inventory(self):
        plan = self.planner.build_plan(until="24h", volumes=False)

        self.assertFalse(any(command.startswith("docker volume ls ") for command in plan["inventory"]))

    def test_review_notes_explain_empty_and_reference_checks(self):
        notes = self.planner._volume_review_notes()
        text = "\n".join(notes).lower()

        self.assertIn("empty", text)
        self.assertIn("named", text)
        self.assertIn("container", text)
        self.assertIn("mount", text)

    def test_rendered_plan_places_volume_review_after_inventory(self):
        plan = self.planner.build_plan(until="24h", volumes=True)

        rendered = self.planner.render_plan(plan)

        self.assertLess(rendered.index("docker volume ls"), rendered.index("docker system prune"))
        self.assertIn("Volume review", rendered)
        self.assertIn("docker ps -a", rendered)


class DockerVolumeInventoryDocumentationTests(unittest.TestCase):
    def test_documentation_does_not_use_name_shape_as_volume_type(self):
        text = SKILL_PATH.read_text(encoding="utf-8")

        self.assertIn("--filter dangling=true", text)
        self.assertIn("{{.Driver}}", text)
        self.assertIn("named volume", text.lower())
        self.assertNotIn("grep -E '^[0-9a-f]{64}$'", text)
        self.assertNotIn("grep -vE '^[0-9a-f]{64}$'", text)


if __name__ == "__main__":
    unittest.main()
