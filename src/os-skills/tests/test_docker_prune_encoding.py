#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Exercise docker-admin's printed cutoffs without a Docker installation."""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "docker-admin"
    / "scripts"
    / "docker_prune_plan.py"
)
SKILL = SCRIPT.parents[1] / "SKILL.md"
EXTRA_STEPS = ("--volumes", "--build-cache")
ENCODINGS = ("utf-8", "ascii:strict", "ascii:ignore", "ascii:replace")


def run_cli(encoding: str, *args: str) -> subprocess.CompletedProcess[bytes]:
    # Fix argv decoding independently of stdout. Python's -I and -E would
    # ignore PYTHONIOENCODING and silently test only the default encoding.
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(SCRIPT), *args],
        cwd=SCRIPT.parent,
        env={"PATH": "", "PYTHONIOENCODING": encoding},
        capture_output=True,
        timeout=10,
    )


class PruneEncodingTests(unittest.TestCase):
    def assert_commands(
        self, encoding: str, args: tuple[str, ...], expected: list[bytes]
    ) -> None:
        result = run_cli(encoding, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        commands = [
            line
            for line in result.stdout.splitlines()
            if line.startswith(b"docker ") and b" prune" in line
        ]
        self.assertEqual(commands, expected)

    def assert_cutoff(self, encoding: str, value: str, expected: str) -> None:
        cutoff = expected.encode("utf-8")
        self.assert_commands(
            encoding,
            ("--until", value, *EXTRA_STEPS),
            [
                b"docker system prune --filter until=" + cutoff,
                b"docker volume prune",
                b"docker builder prune --filter until=" + cutoff,
            ],
        )

    def test_microsecond_spellings_across_console_encodings(self) -> None:
        for encoding in ENCODINGS:
            for value in ("500us", "500\u00b5s", "500\u03bcs"):
                with self.subTest(encoding=encoding, value=value):
                    expected = value if encoding == "utf-8" else "500us"
                    self.assert_cutoff(encoding, value, expected)

    def test_compound_duration_preserves_every_unit_and_decimal(self) -> None:
        value = "1h02m3s4ms5us006.070µs8μs9ns0µs"
        self.assert_cutoff("utf8", value, value)
        for encoding in (*ENCODINGS[1:], "latin-1:ignore"):
            with self.subTest(encoding=encoding):
                self.assert_cutoff(encoding, value, "1h02m3s4ms5us006.070us8us9ns0us")

    def test_duration_limits_and_timestamps(self) -> None:
        for value, expected in (
            ("0μs", "0us"),
            ("9223372036854775.807µs", "9223372036854775.807us"),
            ("9223372036854775807ns", "9223372036854775807ns"),
            ("1700000000.000000001", "1700000000.000000001"),
            ("2024-02-29T23:59:59.123456789Z", "2024-02-29T23:59:59.123456789Z"),
        ):
            with self.subTest(value=value):
                self.assert_cutoff("ascii:ignore", value, expected)

    def test_invalid_cutoffs_print_no_plan(self) -> None:
        for value in (
            "500µ",
            "500?s",
            "500μus",
            "9223372036854775.808μs",
            "9223372036854775808ns",
            "2026-02-29",
            "1700000000.1234567890",
        ):
            with self.subTest(value=value):
                result = run_cli("ascii:ignore", "--until", value, *EXTRA_STEPS)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"error: --until", result.stderr)
                self.assertNotIn(b"Traceback", result.stderr)

    def test_single_step_and_unfiltered_plan(self) -> None:
        self.assert_commands(
            "ascii:strict",
            ("--all", "--until", "500μs"),
            [b"docker system prune -a --filter until=500us"],
        )
        self.assert_commands(
            "ascii:strict",
            EXTRA_STEPS,
            [b"docker system prune --volumes", b"docker builder prune"],
        )

    def test_documented_ascii_example(self) -> None:
        example = "scripts/docker_prune_plan.py --until 500us --volumes --build-cache"
        self.assertIn(f"`{example}`", SKILL.read_text(encoding="utf-8"))
        self.assert_cutoff("ascii:strict", "500us", "500us")


class RenderPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location("docker_prune_plan", SCRIPT)
        cls.planner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.planner)

    def test_ascii_rendering_leaves_plan_and_default_output_intact(self) -> None:
        value = "1m2µs3μs"
        plan = self.planner.build_plan(value, volumes=True, build_cache=True)
        self.assertEqual(plan["until"], value)
        plan["inventory"].append("# sample --filter until=" + value)
        snapshot = deepcopy(plan)
        original = self.planner.render_plan(plan)
        self.assertEqual(original.count("prune --filter until=" + value), 2)
        portable = self.planner.render_plan(plan, ascii_units=True)
        expected = original.replace(
            "prune --filter until=" + value, "prune --filter until=1m2us3us"
        )
        self.assertEqual(portable, expected)
        self.assertEqual(plan, snapshot)
        self.assertEqual(self.planner.render_plan(plan), original)

    def test_missing_or_unknown_stream_encoding_uses_ascii_units(self) -> None:
        class UnknownConsole(io.StringIO):
            encoding = "unknown-console-encoding"

        for stream in (io.StringIO(), UnknownConsole()):
            with self.subTest(encoding=stream.encoding), redirect_stdout(stream):
                self.assertEqual(self.planner.main(["--until", "1µs"]), 0)
                self.assertIn(
                    "docker system prune --filter until=1us\n", stream.getvalue()
                )


if __name__ == "__main__":
    unittest.main()
