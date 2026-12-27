#!/usr/bin/env python3
"""Offline regression tests for Go decimal Docker prune cutoffs."""

import importlib.util
import subprocess
import sys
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
    spec = importlib.util.spec_from_file_location("docker_prune_plan_decimal", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load docker prune planner")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GoDecimalDurationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.planner = load_planner()

    def test_go_examples_with_one_missing_side_are_accepted(self):
        for value in (".5s", "5.s", "1h.5m"):
            with self.subTest(value=value):
                self.assertEqual(self.planner.validate_until(value), value)

    def test_each_unit_accepts_a_leading_decimal_point(self):
        values = (".5ns", ".5us", ".5µs", ".5μs", ".5ms", ".5s", ".5m", ".5h")
        for value in values:
            with self.subTest(value=value):
                self.assertEqual(self.planner.validate_until(value), value)

    def test_each_unit_accepts_a_trailing_decimal_point(self):
        values = ("5.ns", "5.us", "5.µs", "5.μs", "5.ms", "5.s", "5.m", "5.h")
        for value in values:
            with self.subTest(value=value):
                self.assertEqual(self.planner.validate_until(value), value)

    def test_compound_components_are_scanned_without_gaps(self):
        values = ("1h.5m", ".5h30.m", "2m.25s", "1.5s.25ms", ".5m.25s")
        for value in values:
            with self.subTest(value=value):
                parts = self.planner._scan_duration_parts(value)
                self.assertTrue(parts)
                self.assertEqual(self.planner.validate_until(value), value)

    def test_decimal_spelling_is_preserved_in_both_time_filters(self):
        value = ".5s"
        plan = self.planner.build_plan(until=value, volumes=True, build_cache=True)
        self.assertEqual(
            plan["steps"],
            [
                "docker system prune --filter until=.5s",
                "docker volume prune",
                "docker builder prune --filter until=.5s",
            ],
        )
        rendered = self.planner.render_plan(plan)
        self.assertEqual(rendered.count("--filter until=.5s"), 2)

    def test_zero_fraction_with_many_digits_remains_valid(self):
        value = "0." + ("0" * 5000) + "1s"
        self.assertEqual(self.planner.validate_until(value), value)

    def test_fractional_nanoseconds_follow_go_float64_semantics(self):
        self.assertEqual(
            self.planner._duration_part_ns("", "5", "s"), 500_000_000
        )
        self.assertEqual(
            self.planner._duration_part_ns("", "0000000001", "h"), 360
        )
        fraction = "52651929030000"
        expected = self.planner._go_fractional_ns(fraction, 60 * 1_000_000_000)
        self.assertEqual(expected, 31_591_157_417)
        self.assertEqual(
            self.planner._duration_part_ns("", fraction, "m"), expected
        )

    def test_int64_upper_boundary_still_accepts_exact_duration(self):
        value = "2562047h47m16.854775807s"
        self.assertTrue(self.planner._duration_fits_go_int64(value))
        self.assertEqual(self.planner.validate_until(value), value)

    def test_component_overflow_and_cumulative_overflow_are_rejected(self):
        values = (
            "2562047h47m16.854775808s",
            "9223372036854775808ns",
            "9223372036854775807ns1ns",
            ("9" * 5000) + "h",
        )
        for value in values:
            with self.subTest(value=value[:32]):
                with self.assertRaises(ValueError):
                    self.planner.validate_until(value)

    def test_missing_digits_and_disconnected_components_are_rejected(self):
        values = (".s", "h", "1h.", "1..5s", "1h..5m", "1h.5", "1h 5m")
        for value in values:
            with self.subTest(value=value):
                self.assertEqual(self.planner._scan_duration_parts(value), ())
                with self.assertRaises(ValueError):
                    self.planner.validate_until(value)

    def test_invalid_decimal_forms_do_not_fall_through_to_timestamps(self):
        values = (".", ".5", "5.", "1.2.3s", "1e3s", "+.5s", "-.5s")
        for value in values:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.planner.validate_until(value)


class GoDecimalDurationCliTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-I", str(SCRIPT)] + list(args),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=30,
        )

    def test_cli_accepts_decimal_forms_and_prints_filters(self):
        for value in (".5s", "5.s", "1h.5m"):
            with self.subTest(value=value):
                result = self.run_cli(
                    "--until", value, "--volumes", "--build-cache"
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(
                    "docker system prune --filter until=" + value, result.stdout
                )
                self.assertIn(
                    "docker builder prune --filter until=" + value, result.stdout
                )
                self.assertIn("docker volume prune", result.stdout)

    def test_cli_rejects_missing_fraction_digits_without_output(self):
        result = self.run_cli("--until", ".s", "--volumes", "--build-cache")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--until", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_cli_keeps_decimal_cutoff_text_exactly(self):
        value = ".0000000001h"
        result = self.run_cli("--until", value)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("until=" + value, result.stdout)


if __name__ == "__main__":
    unittest.main()
