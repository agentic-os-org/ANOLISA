#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Offline regression tests for the Docker network prune preflight."""

from __future__ import annotations

import importlib.util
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


def load_planner():
    spec = importlib.util.spec_from_file_location("docker_prune_plan_dk", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError("unable to load docker prune planner")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NetworkCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.planner = load_planner()

    def test_inventory_lists_custom_network_identity_fields(self) -> None:
        commands = self.planner._network_inventory_commands()
        self.assertEqual(commands[0], self.planner.NETWORK_INVENTORY)
        self.assertIn("docker network ls", commands[0])
        self.assertIn("--filter type=custom", commands[0])
        for field in ("{{.ID}}", "{{.Name}}", "{{.Driver}}", "{{.Scope}}"):
            self.assertIn(field, commands[0])

    def test_inspect_command_reports_read_only_network_details(self) -> None:
        command = self.planner._network_inspect_command()
        self.assertIn("docker network inspect", command)
        self.assertIn("--format", command)
        for field in (
            "{{.Name}}",
            "{{.Created}}",
            "{{.Driver}}",
            "{{.Scope}}",
            "{{.Internal}}",
            "{{.Attachable}}",
            "{{len .Containers}}",
        ):
            self.assertIn(field, command)
        self.assertNotIn("docker network rm", command)
        self.assertNotIn("docker network prune", command)

    def _run_inspect(self, **env: str) -> subprocess.CompletedProcess[str]:
        command = self.planner._network_inspect_command()
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "docker"
            fake.write_text(
                "#!/bin/sh\n"
                "if [ \"$2\" = ls ]; then\n"
                "  [ \"$FAIL_LS\" = 1 ] && exit 5\n"
                "  if [ \"$3\" = -q ]; then\n"
                "    [ \"$5\" = \"id=$FAIL_ID\" ] || exit 9\n"
                "    [ \"$FAIL_RECHECK\" = 1 ] && exit 8\n"
                "    [ \"$FAIL_ID\" = net-gone ] && exit 0\n"
                "    echo \"$FAIL_ID\"; exit 0\n"
                "  fi\n"
                "  printf '%s\\n' \"$NETWORK_IDS\"; exit 0\n"
                "fi\n"
                "if [ \"$2\" = inspect ]; then\n"
                "  [ \"$5\" = \"$FAIL_ID\" ] && exit 7\n"
                "  printf 'inspected %s\\n' \"$5\"\n"
                "fi\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            return subprocess.run(
                ["/bin/sh", "-ec", command + "\necho continued"],
                env={"PATH": directory, **env},
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )

    def test_empty_and_disappearing_networks_allow_inventory_to_continue(self) -> None:
        empty = self._run_inspect()
        self.assertEqual(empty.returncode, 0)
        self.assertEqual(empty.stdout, "continued\n")
        mixed = self._run_inspect(NETWORK_IDS="net-gone\nnet-good", FAIL_ID="net-gone")
        self.assertEqual(mixed.returncode, 0)
        self.assertEqual(mixed.stdout, "inspected net-good\ncontinued\n")
        self.assertIn("network net-gone disappeared before inspection", mixed.stderr)

    def test_failed_inspect_survives_a_later_success(self) -> None:
        result = self._run_inspect(NETWORK_IDS="net-bad\nnet-good", FAIL_ID="net-bad")
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, "inspected net-good\n")
        self.assertIn("cannot inspect network net-bad", result.stderr)
        self.assertNotIn("disappeared", result.stderr)

    def test_failed_list_or_recheck_stops_inventory(self) -> None:
        failed = self._run_inspect(FAIL_LS="1")
        self.assertEqual(failed.returncode, 5)
        self.assertEqual(failed.stdout, "")
        recheck = self._run_inspect(
            NETWORK_IDS="net-bad", FAIL_ID="net-bad", FAIL_RECHECK="1"
        )
        self.assertEqual(recheck.returncode, 8)
        self.assertEqual(recheck.stdout, "")
        self.assertNotIn("disappeared", recheck.stderr)

    def test_representative_plans_include_network_preflight(self) -> None:
        cases = (
            {},
            {"until": "24h", "volumes": True},
            {"all_images": True, "build_cache": True},
        )
        for flags in cases:
            with self.subTest(**flags):
                plan = self.planner.build_plan(**flags)
                network_index = plan["inventory"].index(self.planner.NETWORK_INVENTORY)
                self.assertLess(network_index, len(plan["inventory"]))
                self.assertNotIn("prune", plan["inventory"][network_index])
                self.assertEqual(
                    plan["steps"][0].split()[0:3], ["docker", "system", "prune"]
                )

    def test_rendered_preflight_precedes_every_system_prune(self) -> None:
        plan = self.planner.build_plan(until="24h", volumes=True, build_cache=True)
        rendered = self.planner.render_plan(plan)
        first_prune = rendered.index("docker system prune")
        self.assertLess(rendered.index("docker network ls"), first_prune)
        self.assertLess(rendered.index("docker network inspect"), first_prune)
        self.assertLess(rendered.index("Review custom networks"), first_prune)


class NetworkCliTests(unittest.TestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPT), *args],
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_cli_prints_network_inventory_before_prune(self) -> None:
        result = self.run_cli("--until", "24h", "--all", "--volumes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(
            result.stdout.index("docker network ls"),
            result.stdout.index("docker system prune"),
        )
        self.assertIn("docker network inspect", result.stdout)


if __name__ == "__main__":
    unittest.main()
