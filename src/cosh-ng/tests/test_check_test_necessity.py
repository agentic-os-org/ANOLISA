#!/usr/bin/env python3
"""Exercise the test-necessity checker offline; scripts/check-test-inventory.sh runs this."""

import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_test_necessity.py"
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("check_test_necessity", SCRIPT)
checker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = checker
spec.loader.exec_module(checker)


def row(name: str, pattern: str, **changes: str) -> str:
    values = {field: "x" for field in checker.FIELDS}
    values.update(rule=name, pattern=pattern, disposition="keep")
    values.update(changes)
    return "\t".join(values[field] for field in checker.FIELDS)


HEADER = "\t".join(checker.FIELDS)
VALID = row("unit", "crates/a/*")


class CheckerTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.registry = self.root / "registry.tsv"
        for name, value in (("ROOT", self.root), ("REGISTRY", self.registry)):
            patcher = mock.patch.object(checker, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, *rows: str, header: str = HEADER) -> None:
        self.registry.write_text("\n".join((header, *rows)) + "\n", encoding="utf-8")

    def load(self, *rows: str) -> list:
        self.write(*rows)
        rules, failures = checker.load_rules()
        self.assertEqual(failures, [])
        return rules

    def run_main(self, *args: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = checker.main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def assert_rejected(self, *expected: str) -> None:
        """The registry problems are the only output, and no source file is read."""
        with mock.patch.object(checker, "source_files") as source_files:
            code, stdout, stderr = self.run_main()
        self.assertEqual((code, stdout), (1, ""))
        source_files.assert_not_called()
        lines = stderr.splitlines()
        self.assertEqual(len(lines), len(expected) + 1, stderr)
        for line, text in zip(lines, expected):
            self.assertTrue(line.startswith("violation: "), line)
            self.assertIn(text, line)
        self.assertEqual(
            lines[-1], f"test necessity registry failed with {len(expected)} violation(s)"
        )


class MatchingTest(CheckerTest):
    def match(self, test_id: str, rules: list) -> str | None:
        rule = checker.matching_rule(test_id, rules)
        return rule and rule.data["rule"]

    def test_exact_pattern_needs_the_whole_test_id(self) -> None:
        rules = self.load(row("exact", "crates/a/x.rs::foo"))
        self.assertEqual(self.match("crates/a/x.rs::foo", rules), "exact")
        for test_id in ("crates/a/x.rs::foo_extra", "crates/a/x.rs::fo", "crates/a/x.rs::"):
            self.assertIsNone(self.match(test_id, rules), test_id)

    def test_exact_then_longest_wildcard_in_any_order(self) -> None:
        rows = [
            row("crate", "crates/a/*"),
            row("exact", "crates/a/x.rs::foo"),
            row("same-text", "crates/a/x.rs::foo*"),
            row("file", "crates/a/x.rs::*"),
        ]
        expected = {
            "crates/a/x.rs::foo": "exact",
            "crates/a/x.rs::foo_extra": "same-text",
            "crates/a/x.rs::bar": "file",
            "crates/a/y.rs::foo": "crate",
            "crates/b/x.rs::foo": None,
        }
        for order in (rows, rows[::-1]):
            rules = self.load(*order)
            for test_id, name in expected.items():
                self.assertEqual(self.match(test_id, rules), name, test_id)


class RegistryTest(CheckerTest):
    def test_unusable_registry_is_one_violation(self) -> None:
        self.assert_rejected("missing test necessity registry")
        self.registry.mkdir()
        self.assert_rejected("missing test necessity registry")
        self.registry.rmdir()

        header = "registry header does not match the required fields"
        cases = {
            "empty file": (b"", header),
            "wrong header": (f"{HEADER}x\n{VALID}\n{VALID}\n".encode(), header),
            "header only": (f"{HEADER}\n".encode(), "registry is empty"),
            "not UTF-8": (f"{HEADER}\n{VALID}\n".encode() + b"\xff", "cannot read"),
            "oversized field": (
                f"{HEADER}\n{row('big', 'x' * (checker.csv.field_size_limit() + 1))}\n".encode(),
                "cannot read",
            ),
        }
        for label, (content, expected) in cases.items():
            with self.subTest(label):
                self.registry.write_bytes(content)
                self.assert_rejected(expected)

    def test_unreadable_registry_is_one_violation(self) -> None:
        self.write(VALID)
        with mock.patch.object(Path, "open", side_effect=PermissionError("denied")):
            self.assert_rejected("cannot read")

    def test_invalid_rows_name_the_line_and_stop_the_audit(self) -> None:
        cases = {
            "missing field": ("only\ttwo", "has 2 fields instead of 14"),
            "extra field": (VALID + "\tmore", "has 15 fields instead of 14"),
            "empty line": ("", "has 0 fields instead of 14"),
            "empty cell": (row("r", "crates/b/*", owner=""), "has blank fields: owner"),
            "blank cell": (row("r", "crates/b/*", gate="  "), "has blank fields: gate"),
            "padded rule": (row(" r", "crates/b/*"), "has spaces around its rule: ' r'"),
            "padded pattern": (row("r", "crates/b/* "), "has spaces around its pattern"),
            "padded star": (row("r", " *"), "has spaces around its pattern"),
            "bare star": (row("r", "*"), "may only use '*' once, after a prefix: '*'"),
            "inner star": (row("r", "crates/*/b.rs"), "may only use '*' once"),
            "double star": (row("r", "crates/b/**"), "may only use '*' once"),
            "repeated rule": (row("unit", "crates/b/*"), "repeats rule unit"),
            "repeated pattern": (row("r", "crates/a/*"), "rule r has the same pattern as unit: crates/a/*"),
        }
        for label, (bad, expected) in cases.items():
            with self.subTest(label):
                self.write(VALID, bad)
                self.assert_rejected(f"registry line 3 {expected}")

    def test_all_invalid_rows_are_reported_together(self) -> None:
        self.write(row("a", "*"), VALID, row("unit", "crates/b/*"))
        self.assert_rejected("registry line 2", "registry line 4")


class AuditTest(CheckerTest):
    def setUp(self) -> None:
        super().setUp()
        source = self.root / "crates/a/x.rs"
        source.parent.mkdir(parents=True)
        source.write_text("#[test]\nfn foo() {}\n#[test]\nfn foo_extra() {}\n", encoding="utf-8")

    def test_similar_name_does_not_inherit_an_exact_rule(self) -> None:
        self.write(row("exact", "crates/a/x.rs::foo"))
        code, stdout, stderr = self.run_main("--report")
        self.assertEqual(code, 1)
        self.assertIn("crates/a/x.rs::foo_extra has no necessity registry rule", stderr)
        self.assertEqual([line.split("\t")[0] for line in stdout.splitlines()], ["crates/a/x.rs::foo"])

    def test_unused_rule_is_still_reported(self) -> None:
        self.write(row("file", "crates/a/x.rs::*"), row("gone", "crates/a/x.rs::fo"))
        _, _, stderr = self.run_main()
        stale = [line for line in stderr.splitlines() if "stale" in line]
        self.assertEqual(
            stale, ["violation: stale necessity registry rule matches no test file: gone"]
        )


class RepositoryTest(unittest.TestCase):
    def test_real_registry_loads_and_exact_rules_stay_exact(self) -> None:
        rules, failures = checker.load_rules()
        self.assertEqual(failures, [])
        exact = [rule for rule in rules if not rule.is_wildcard]
        self.assertTrue(exact)
        for rule in exact:
            pattern = rule.data["pattern"]
            self.assertIs(checker.matching_rule(pattern, rules), rule)
            self.assertIsNot(checker.matching_rule(f"{pattern}_extra", rules), rule)


if __name__ == "__main__":
    unittest.main()
