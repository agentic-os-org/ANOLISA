#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for docker-admin's prune planner and Docker filter rules.

Docker CLI rejects `docker system prune --filter until=... --volumes` with
`ERROR: The "until" filter is not supported with "--volumes"` before pruning
anything. The planner must keep those two operations in separate steps and
must never execute docker itself.
"""

from __future__ import annotations

import importlib.util
import io
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "docker-admin"
    / "scripts"
    / "docker_prune_plan.py"
)


def _load_planner():
    spec = importlib.util.spec_from_file_location("docker_prune_plan", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PrunePlanUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.planner = _load_planner()

    def test_until_and_volumes_are_split_into_two_steps(self) -> None:
        plan = self.planner.build_plan(until="24h", volumes=True)
        self.assertEqual(
            plan["steps"],
            ["docker system prune --filter until=24h", "docker volume prune"],
        )
        for step in plan["steps"]:
            self.assertFalse("until=" in step and "--volumes" in step, step)

    def test_until_only_keeps_single_time_bounded_step(self) -> None:
        plan = self.planner.build_plan(until="24h")
        self.assertEqual(plan["steps"], ["docker system prune --filter until=24h"])

    def test_volumes_only_uses_system_prune_volumes(self) -> None:
        plan = self.planner.build_plan(volumes=True)
        self.assertEqual(plan["steps"], ["docker system prune --volumes"])

    def test_all_images_combines_with_until_and_volumes(self) -> None:
        plan = self.planner.build_plan(until="24h", all_images=True, volumes=True)
        self.assertEqual(
            plan["steps"],
            ["docker system prune -a --filter until=24h", "docker volume prune"],
        )

    def test_all_images_and_volumes_without_until_splits_volumes(self) -> None:
        plan = self.planner.build_plan(all_images=True, volumes=True)
        self.assertTrue(plan["split_volumes"])
        self.assertEqual(
            plan["steps"],
            ["docker system prune -a", "docker volume prune"],
        )
        for step in plan["steps"]:
            self.assertFalse("-a" in step and "--volumes" in step, step)
        lines = self.planner.render_plan(plan).splitlines()
        start = lines.index("docker system prune -a")
        end = lines.index("docker volume prune")
        checks = [
            line for line in lines if line.startswith("docker volume ls --filter dangling=true")
        ]
        self.assertEqual(len(checks), 2)
        self.assertIn(checks[0], lines[:start])
        self.assertIn(checks[1], lines[start + 1 : end])
        self.assertIn("confirm", "\n".join(lines[start + 1 : end]).lower())

    def test_all_images_volumes_and_build_cache_keeps_builder_last(self) -> None:
        plan = self.planner.build_plan(
            all_images=True, volumes=True, build_cache=True
        )
        self.assertTrue(plan["split_volumes"])
        self.assertEqual(
            plan["steps"],
            [
                "docker system prune -a",
                "docker volume prune",
                "docker builder prune",
            ],
        )

    def test_build_cache_uses_until_filter(self) -> None:
        plan = self.planner.build_plan(until="24h", build_cache=True)
        self.assertEqual(
            plan["steps"],
            [
                "docker system prune --filter until=24h",
                "docker builder prune --filter until=24h",
            ],
        )

    def test_build_cache_rejects_absolute_cutoffs(self) -> None:
        for cutoff in ("2026-12-24", "2024-02-29T23:59:59+08:00", "1700000000"):
            with self.subTest(cutoff=cutoff), self.assertRaisesRegex(
                ValueError, "--build-cache"
            ):
                self.planner.build_plan(until=cutoff, build_cache=True)

    def test_build_cache_without_until(self) -> None:
        plan = self.planner.build_plan(build_cache=True)
        self.assertEqual(
            plan["steps"], ["docker system prune", "docker builder prune"]
        )

    def test_volume_checks_only_run_in_volume_plans(self) -> None:
        without = self.planner.build_plan(until="24h")
        with_volumes = self.planner.build_plan(until="24h", volumes=True)
        self.assertNotIn(self.planner.VOLUME_INVENTORY, without["inventory"])
        self.assertIn(self.planner.VOLUME_INVENTORY, with_volumes["inventory"])
        self.assertNotIn("docker version", self.planner.render_plan(without))
        self.assertNotIn("{{.Mounts}}", self.planner.render_plan(without))

    def test_invalid_until_values_are_rejected(self) -> None:
        for value in (
            "",
            " ",
            "24",
            "7d",
            "2026-02-29",  # non-leap year
            "1900-02-29",
            "2026-00-12",
            "2026-13-01",
            "2026-01-00",
            "2025-04-31T12:00Z",
            "2026-12-24T25:00:00Z",
            "2026-12-24T23:60",
            "2026-12-24T23:59:60+08:00",
            "2026-12-24T23:59:59+25:00",
            "2026-12-24T23:59-08:64",
            "2026-12-2\uff14",
            "1700000000.",
            "1700000000.1234567890",
            "1700000000.\uff11",
            "2024-02-29T23:59:59.Z",
            "2562048h",
            "2562047h47m16.854775808s",
            "2562047h47m16.854775807999999999s",
            "9223372036854775808ns",
            "2562047h47m16.854775807999999999s",
            "9" * 5000 + "h",
            "9" * 5000,
            "24h; rm -rf /",
            "24h\n",
            "1h30m;id",
            "--volumes",
            "24 h",
            "$(id)",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.planner.build_plan(until=value)

    def test_valid_until_values_are_accepted(self) -> None:
        for value in (
            "24h",
            "30m",
            "1h30m",
            "500\u00b5s",
            "500\u03bcs",
            "2562047h47m16.854775807s",
            "2562047h47m16.8547758071s",
            "9223372036854775807ns",
            "0." + "0" * 5000 + "1s",
            "2026-12-24T00:00:00Z",
            "2026-12-24",
            "2000-02-29",
            "2024-02-29T23:59",
            "2024-02-29T23:59:59.123456789+08:00",
            "2024-02-29T23:59:59.1234567890+08:00",
            "2024-02-29T23:59:59.1234567890Z",
            "2024-02-29T00:00-03:30",
            "1700000000",
            "9223372036854775807",
            "1700000000.5",
        ):
            with self.subTest(value=value):
                plan = self.planner.build_plan(until=value)
                self.assertEqual(
                    plan["steps"],
                    ["docker system prune --filter until=" + value],
                )

    def test_cli_preserves_microseconds_on_redirected_output(self) -> None:
        cutoff = "1m2\u00b5s3\u03bcs"
        for encoding, errors, expected in (
            ("ascii", "ignore", "1m2us3us"),
            ("ascii", "replace", "1m2us3us"),
            ("ascii", "strict", "1m2us3us"),
            ("utf-8", "strict", cutoff),
            ("utf-8-sig", "strict", cutoff),
        ):
            with self.subTest(encoding=encoding, errors=errors):
                raw = io.BytesIO()
                with io.TextIOWrapper(raw, encoding=encoding, errors=errors) as stream:
                    with redirect_stdout(stream):
                        code = self.planner.main(["--until", cutoff, "--volumes", "--build-cache"])
                    self.assertEqual(code, 0)
                    stream.flush()
                    lines = raw.getvalue().decode(encoding).splitlines()
                self.assertIn(f"docker system prune --filter until={expected}", lines)
                self.assertIn(f"docker builder prune --filter until={expected}", lines)
                self.assertIn("docker volume prune", lines)

    def test_unknown_output_encoding_only_changes_printed_units(self) -> None:
        class CustomStream(io.StringIO):
            encoding = "unknown-codec"

        for stream in (io.StringIO(), CustomStream()):
            with self.subTest(encoding=stream.encoding), redirect_stdout(stream):
                self.assertEqual(self.planner.main(["--until", "500\u00b5s"]), 0)
                self.assertIn("docker system prune --filter until=500us", stream.getvalue().splitlines())
        plan = self.planner.build_plan(until="500\u00b5s")
        self.assertIn("until=500\u00b5s", self.planner.render_plan(plan))

    def test_render_plan_keeps_inventory_and_steps_ordered(self) -> None:
        plan = self.planner.build_plan(until="24h", volumes=True)
        rendered = self.planner.render_plan(plan)
        self.assertIn("docker system df", rendered)
        self.assertIn(self.planner.VOLUME_INVENTORY, rendered.splitlines())
        self.assertLess(
            rendered.index("docker system prune --filter until=24h"),
            rendered.index("docker volume prune"),
        )
        self.assertIn("has no time filter", rendered)

    def test_review_shows_client_api_and_full_mounts_before_pruning(self) -> None:
        for until in (None, "24h"):
            with self.subTest(until=until):
                plan = self.planner.build_plan(until=until, volumes=True)
                lines = self.planner.render_plan(plan).splitlines()
                review = lines[:lines.index(plan["steps"][0])]
                versions = [line for line in review if line.startswith("docker version ")]
                self.assertEqual(len(versions), 1)
                self.assertIn("{{.Client.APIVersion}}", versions[0])
                self.assertIn("{{.Server.APIVersion}}", versions[0])
                self.assertTrue(any("1.42" in line and "named" in line for line in review))
                mounts = [line for line in review if "{{.Mounts}}" in line]
                self.assertEqual(len(mounts), 1)
                args = shlex.split(mounts[0])
                self.assertEqual(args[:2], ["docker", "ps"])
                self.assertIn("-a", args)
                self.assertIn("--no-trunc", args)
                self.assertNotIn("<name>", mounts[0])

    def test_split_plan_refreshes_unused_volumes_after_container_cleanup(self) -> None:
        plan = self.planner.build_plan(until="24h", volumes=True, build_cache=True)
        lines = self.planner.render_plan(plan).splitlines()
        start = lines.index("docker system prune --filter until=24h")
        end = lines.index("docker volume prune")
        checks = [
            line for line in lines if line.startswith("docker volume ls --filter dangling=true")
        ]
        self.assertEqual(len(checks), 2)
        self.assertIn(checks[0], lines[:start])
        self.assertIn(checks[1], lines[start + 1 : end])
        self.assertIn("confirm", "\n".join(lines[start + 1 : end]).lower())


class PrunePlanCliTests(unittest.TestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPT), *args],
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_cli_until_and_volumes_prints_two_steps(self) -> None:
        result = self.run_cli("--until", "24h", "--volumes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("docker system prune --filter until=24h", result.stdout)
        self.assertIn("docker volume prune", result.stdout)
        for line in result.stdout.splitlines():
            if line.startswith("docker "):
                self.assertFalse("until=" in line and "--volumes" in line, line)

    def test_cli_all_and_volumes_prints_two_steps(self) -> None:
        result = self.run_cli("--all", "--volumes")
        self.assertEqual(result.returncode, 0, result.stderr)
        docker_lines = [
            line
            for line in result.stdout.splitlines()
            if " prune" in line and line.startswith("docker ")
        ]
        self.assertEqual(
            docker_lines,
            ["docker system prune -a", "docker volume prune"],
        )
        self.assertNotIn("docker system prune -a --volumes", result.stdout)

    def test_cli_help_exits_zero(self) -> None:
        result = self.run_cli("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--until", result.stdout)

    def test_cli_rejects_invalid_until(self) -> None:
        result = self.run_cli("--until", "24h;id")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--until", result.stderr)

    def test_invalid_calendar_date_prints_no_volume_plan(self) -> None:
        result = self.run_cli("--until", "2026-02-29", "--volumes")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--until", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_invalid_unix_cutoff_prints_no_prune_steps(self) -> None:
        for cutoff in (
            "170000000\uff10",
            "9223372036854775808",
            "2562048h",
            "9223372036854775808ns",
            "2024-02-29T23:59:59.Z",
        ):
            with self.subTest(cutoff=cutoff):
                result = self.run_cli("--until", cutoff, "--volumes", "--build-cache")
                self.assertEqual(result.returncode, 2)
                self.assertIn("--until", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_absolute_builder_cutoff_prints_no_partial_plan(self) -> None:
        for cutoff in ("2026-12-24T00:00:00Z", "1700000000.000000001"):
            with self.subTest(cutoff=cutoff):
                result = self.run_cli("--until", cutoff, "--volumes", "--build-cache")
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("--build-cache", result.stderr)
                self.assertIn("--until", result.stderr)
                self.assertIn("duration", result.stderr)

    def test_unix_nanoseconds_survive_system_prune_with_volumes(self) -> None:
        cutoff = "1700000000.000000001"
        result = self.run_cli("--until", cutoff, "--volumes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            [
                line
                for line in result.stdout.splitlines()
                if " prune" in line and line.startswith("docker ")
            ],
            [
                f"docker system prune --filter until={cutoff}",
                "docker volume prune",
            ],
        )

    def test_cli_rejects_unknown_option(self) -> None:
        result = self.run_cli("--bogus")
        self.assertEqual(result.returncode, 2)

    def test_cli_never_executes_docker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "docker-called"
            fake = Path(tmp) / "docker"
            fake.write_text(
                "#!/bin/sh\necho called >> " + shlex.quote(str(marker)) + "\nexit 0\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            env = dict(os.environ)
            env["PATH"] = tmp + os.pathsep + env.get("PATH", "")
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(SCRIPT),
                    "--until",
                    "24h",
                    "--volumes",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(marker.exists(), "planner must not execute docker")


class DockerCliFilterBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.docker = shutil.which("docker")
        if not cls.docker:
            raise unittest.SkipTest("docker CLI not installed")
        version = subprocess.run(
            [cls.docker, "--version"], capture_output=True, text=True, timeout=30
        )
        if "Docker version" not in (version.stdout + version.stderr):
            raise unittest.SkipTest("docker CLI is not Docker")
        info = subprocess.run(
            [cls.docker, "info"], capture_output=True, text=True, timeout=30
        )
        if info.returncode == 0:
            raise unittest.SkipTest("docker daemon reachable; skip host-state probe")

    def test_system_prune_rejects_until_with_volumes(self) -> None:
        result = subprocess.run(
            [
                self.docker,
                "system",
                "prune",
                "--filter",
                "until=24h",
                "--volumes",
                "--force",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertNotEqual(result.returncode, 0)
        output = (result.stdout + result.stderr).lower()
        self.assertIn('the "until" filter is not supported with "--volumes"', output)


if __name__ == "__main__":
    unittest.main()
