#!/usr/bin/env python3
"""Unit tests for check_test_necessity.py matching and registry validation."""

from __future__ import annotations

import csv
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_test_necessity.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("check_test_necessity", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


MOD = _load_module()


def _make_row(
    rule: str,
    pattern: str,
    disposition: str = "keep",
) -> tuple[str, ...]:
    return (
        rule,
        pattern,
        "cosh-core",
        "unit",
        "contract",
        "failure",
        "observable",
        "unit",
        "unique-dim",
        "assertions",
        "low",
        "deterministic",
        "fast",
        disposition,
    )


def _write_registry(path: Path, rows: list[tuple[str, ...]], *, header=None) -> None:
    lines = ["\t".join(MOD.FIELDS if header is None else header)]
    lines.extend("\t".join(row) for row in rows)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class MatchingRuleTests(unittest.TestCase):
    def test_exact_rule_does_not_match_prefix_sharing_test(self) -> None:
        exact = MOD.Rule(_make_row("exact-rule", "crates/cosh-core/src/a.rs::foo"))
        matched, ambiguous = MOD.matching_rule(
            "crates/cosh-core/src/a.rs::foo", [exact]
        )
        self.assertEqual(matched, exact)
        self.assertFalse(ambiguous)

        unmatched, ambiguous = MOD.matching_rule(
            "crates/cosh-core/src/a.rs::foo_extra", [exact]
        )
        self.assertIsNone(unmatched)
        self.assertFalse(ambiguous)

    def test_exact_rule_takes_precedence_over_matching_wildcard(self) -> None:
        exact = MOD.Rule(_make_row("exact-rule", "crates/cosh-core/src/a.rs::foo"))
        wildcard = MOD.Rule(_make_row("wild-rule", "crates/cosh-core/src/a.rs::foo*"))
        rules = [wildcard, exact]

        matched, ambiguous = MOD.matching_rule("crates/cosh-core/src/a.rs::foo", rules)
        self.assertEqual(matched, exact)
        self.assertFalse(ambiguous)

        matched_extra, ambiguous_extra = MOD.matching_rule(
            "crates/cosh-core/src/a.rs::foo_extra", rules
        )
        self.assertEqual(matched_extra, wildcard)
        self.assertFalse(ambiguous_extra)

    def test_duplicate_exact_and_equal_wildcard_rules_report_ambiguous(self) -> None:
        exact_a = MOD.Rule(_make_row("exact-a", "crates/cosh-core/src/a.rs::foo"))
        exact_b = MOD.Rule(_make_row("exact-b", "crates/cosh-core/src/a.rs::foo"))
        matched, ambiguous = MOD.matching_rule(
            "crates/cosh-core/src/a.rs::foo", [exact_a, exact_b]
        )
        self.assertEqual(matched, exact_a)
        self.assertTrue(ambiguous)

        wild_short = MOD.Rule(_make_row("wild-short", "crates/cosh-core/src/*"))
        wild_a = MOD.Rule(_make_row("wild-a", "crates/cosh-core/src/a.rs::foo*"))
        wild_b = MOD.Rule(_make_row("wild-b", "crates/cosh-core/src/a.rs::foo*"))
        matched_w, ambiguous_w = MOD.matching_rule(
            "crates/cosh-core/src/a.rs::foo_extra", [wild_short, wild_a, wild_b]
        )
        self.assertEqual(matched_w, wild_a)
        self.assertTrue(ambiguous_w)

        matched_unique, ambiguous_unique = MOD.matching_rule(
            "crates/cosh-core/src/a.rs::foo_extra", [wild_short, wild_a]
        )
        self.assertEqual(matched_unique, wild_a)
        self.assertFalse(ambiguous_unique)


class LoadRulesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.registry = self.root / "registry.tsv"

    def test_missing_unreadable_and_csv_error_registry(self) -> None:
        with mock.patch.object(MOD, "REGISTRY", self.registry):
            rules, failures = MOD.load_rules()
        self.assertEqual(rules, [])
        self.assertEqual(len(failures), 1)
        self.assertIn("missing test necessity registry", failures[0])

        self.registry.write_bytes(b"\xff\xfe\xfd")
        with mock.patch.object(MOD, "REGISTRY", self.registry):
            rules, failures = MOD.load_rules()
        self.assertEqual(rules, [])
        self.assertEqual(len(failures), 1)
        self.assertIn("unreadable test necessity registry", failures[0])

        oversized = "x" * (csv.field_size_limit() + 10)
        _write_registry(self.registry, [_make_row("huge", oversized)])
        with mock.patch.object(MOD, "REGISTRY", self.registry):
            rules, failures = MOD.load_rules()
        self.assertEqual(rules, [])
        self.assertEqual(len(failures), 1)
        self.assertIn("unreadable test necessity registry", failures[0])

    def test_bad_header_returns_immediately_without_parsing_rows(self) -> None:
        _write_registry(
            self.registry,
            [_make_row("r1", "crates/a/src/*")],
            header=("wrong", "header"),
        )
        with mock.patch.object(MOD, "REGISTRY", self.registry):
            rules, failures = MOD.load_rules()
        self.assertEqual(rules, [])
        self.assertEqual(
            failures, ["registry header does not match the required fields"]
        )

        self.registry.write_text("", encoding="utf-8")
        with mock.patch.object(MOD, "REGISTRY", self.registry):
            rules, failures = MOD.load_rules()
        self.assertEqual(rules, [])
        self.assertEqual(
            failures, ["registry header does not match the required fields"]
        )

    def test_rejects_whitespace_cells_wildcards_padding_and_duplicates(self) -> None:
        blank_row = list(_make_row("blank-cell", "crates/a/src/*"))
        blank_row[2] = "   "
        rows = [
            tuple(blank_row),
            _make_row("padded-star", " *"),
            _make_row("padded-wild", "crates/a/src/* "),
            _make_row(" padded-name", "crates/a/src/a.rs::t1"),
            _make_row("mid-star", "crates/*/src/foo.rs"),
            _make_row("bare-star", "*"),
            _make_row("valid-rule", "crates/a/src/*"),
            _make_row("valid-rule", "crates/b/src/*"),
        ]
        _write_registry(self.registry, rows)
        with mock.patch.object(MOD, "REGISTRY", self.registry):
            rules, failures = MOD.load_rules()

        self.assertEqual([r.data["rule"] for r in rules], ["valid-rule"])
        self.assertEqual(len(failures), 7)
        self.assertEqual(sum("missing or extra fields" in msg for msg in failures), 1)
        self.assertEqual(
            sum("leading/trailing whitespace" in msg for msg in failures), 3
        )
        self.assertEqual(
            sum("unsupported wildcard position" in msg for msg in failures), 2
        )
        self.assertEqual(
            sum("duplicate registry rule: valid-rule" in msg for msg in failures), 1
        )

    def test_empty_registry_reports_empty_failure(self) -> None:
        _write_registry(self.registry, [])
        with mock.patch.object(MOD, "REGISTRY", self.registry):
            rules, failures = MOD.load_rules()
        self.assertEqual(rules, [])
        self.assertEqual(failures, ["test necessity registry is empty"])

    def test_real_repository_registry_loads_cleanly(self) -> None:
        rules, failures = MOD.load_rules()
        self.assertEqual(failures, [])
        self.assertGreaterEqual(len(rules), 50)


class MainFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.registry = self.root / "registry.tsv"
        (self.root / "crates" / "demo" / "src").mkdir(parents=True)
        (self.root / "crates" / "demo" / "src" / "lib.rs").write_text(
            "#[test]\nfn exact_only() {}\n\n#[test]\nfn exact_only_extra() {}\n",
            encoding="utf-8",
        )

    def test_main_short_circuits_on_missing_bad_header_and_all_invalid_rows(
        self,
    ) -> None:
        # 1. Missing registry file
        stderr = io.StringIO()
        with (
            mock.patch.object(MOD, "ROOT", self.root),
            mock.patch.object(MOD, "REGISTRY", self.registry),
            mock.patch("sys.stderr", stderr),
        ):
            code = MOD.main([])
        self.assertEqual(code, 1)
        output = stderr.getvalue()
        self.assertIn("missing test necessity registry", output)
        self.assertNotIn("has no necessity registry rule", output)
        self.assertIn("failed with 1 violation(s)", output)

        # 2. Bad header
        _write_registry(
            self.registry,
            [_make_row("demo", "crates/demo/src/*")],
            header=("bad", "header"),
        )
        stderr = io.StringIO()
        with (
            mock.patch.object(MOD, "ROOT", self.root),
            mock.patch.object(MOD, "REGISTRY", self.registry),
            mock.patch("sys.stderr", stderr),
        ):
            code = MOD.main([])
        self.assertEqual(code, 1)
        output = stderr.getvalue()
        self.assertIn("registry header does not match", output)
        self.assertNotIn("has no necessity registry rule", output)

        # 3. All rows invalid -> empty rules -> short-circuit without per-test cascade
        _write_registry(self.registry, [_make_row("bad-star", " *")])
        stderr = io.StringIO()
        with (
            mock.patch.object(MOD, "ROOT", self.root),
            mock.patch.object(MOD, "REGISTRY", self.registry),
            mock.patch("sys.stderr", stderr),
        ):
            code = MOD.main([])
        self.assertEqual(code, 1)
        output = stderr.getvalue()
        self.assertIn("leading/trailing whitespace", output)
        self.assertIn("test necessity registry is empty", output)
        self.assertNotIn("has no necessity registry rule", output)

    def test_main_rejects_unregistered_prefix_sibling_of_exact_rule(self) -> None:
        _write_registry(
            self.registry,
            [_make_row("demo-exact", "crates/demo/src/lib.rs::exact_only")],
        )
        stderr = io.StringIO()
        with (
            mock.patch.object(MOD, "ROOT", self.root),
            mock.patch.object(MOD, "REGISTRY", self.registry),
            mock.patch("sys.stderr", stderr),
        ):
            code = MOD.main([])
        self.assertEqual(code, 1)
        self.assertIn(
            "crates/demo/src/lib.rs::exact_only_extra has no necessity registry rule",
            stderr.getvalue(),
        )

    def test_main_reports_ambiguous_exact_rules_stale_rule_and_report_columns(
        self,
    ) -> None:
        _write_registry(
            self.registry,
            [
                _make_row("exact-1", "crates/demo/src/lib.rs::exact_only"),
                _make_row("exact-2", "crates/demo/src/lib.rs::exact_only"),
                _make_row("wild-rest", "crates/demo/src/*"),
                _make_row("unused-rule", "crates/other/src/*"),
            ],
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(MOD, "ROOT", self.root),
            mock.patch.object(MOD, "REGISTRY", self.registry),
            mock.patch("sys.stdout", stdout),
            mock.patch("sys.stderr", stderr),
        ):
            code = MOD.main(["--report"])
        self.assertEqual(code, 1)
        err = stderr.getvalue()
        self.assertIn(
            "crates/demo/src/lib.rs::exact_only matches equally specific registry rules",
            err,
        )
        self.assertIn(
            "stale necessity registry rule matches no test file: unused-rule", err
        )
        report_lines = [line.split("\t") for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(report_lines), 2)
        for cols in report_lines:
            self.assertEqual(len(cols), 8)
        self.assertEqual(report_lines[0][0], "crates/demo/src/lib.rs::exact_only")
        self.assertEqual(report_lines[1][0], "crates/demo/src/lib.rs::exact_only_extra")

    def test_main_keeps_valid_rule_active_when_duplicate_rule_is_skipped(self) -> None:
        _write_registry(
            self.registry,
            [
                _make_row("demo-wild", "crates/demo/src/*"),
                _make_row("demo-wild", "crates/demo/src/*"),
            ],
        )
        stderr = io.StringIO()
        with (
            mock.patch.object(MOD, "ROOT", self.root),
            mock.patch.object(MOD, "REGISTRY", self.registry),
            mock.patch("sys.stderr", stderr),
        ):
            code = MOD.main([])
        self.assertEqual(code, 1)
        output = stderr.getvalue()
        self.assertIn("duplicate registry rule: demo-wild", output)
        self.assertNotIn("equally specific registry rules", output)
        self.assertNotIn("has no necessity registry rule", output)


if __name__ == "__main__":
    unittest.main()
