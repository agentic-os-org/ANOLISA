#!/usr/bin/env python3
"""Regression tests for ktuner version metadata in check-component-versions.py."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import re
import shutil
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECKER_PATH = REPO_ROOT / "scripts" / "check-component-versions.py"
KTUNER_CARGO = "src/ktuner/Cargo.toml"
KTUNER_CONTRACT = "src/ktuner/component.toml"
KTUNER_SPEC = "src/ktuner/ktuner.spec.in"
AGENT_MEMORY_LOCK = "src/agent-memory/adapters/agent-memory/openclaw/package-lock.json"
RELEASE_LINE = "Release:        1%{?dist}"
SPEC_TEMPLATE = (
    "Name:           ktuner\n"
    "Version:        @VERSION@\n"
    f"{RELEASE_LINE}\n"
    "%changelog\n"
    "* Sat Jul 25 2026 Jiangtian Feng <jiangtianf97@163.com> - 0.1.0-1\n"
)


def load_checker():
    spec = importlib.util.spec_from_file_location("component_versions", CHECKER_PATH)
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    return checker


checker = load_checker()


def write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def add_spec_line(spec: str, line: str) -> str:
    return spec.replace(RELEASE_LINE, f"{RELEASE_LINE}\n{line}")


class FixtureTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        original_root = checker.ROOT
        self.addCleanup(setattr, checker, "ROOT", original_root)
        checker.ROOT = self.root

    def check(self, fn: Callable[..., None], *args: str) -> list[str]:
        errors: list[str] = []
        fn(errors, *args)
        return errors


class KtunerMetadataTest(FixtureTestCase):
    def write_ktuner(self, cargo_version: str, contract_version: str, spec: str) -> None:
        write(self.root, KTUNER_CARGO, f'[package]\nversion = "{cargo_version}"\n')
        write(self.root, KTUNER_CONTRACT, f'[component]\nversion = "{contract_version}"\n')
        write(self.root, KTUNER_SPEC, spec)

    def test_ktuner_contract_is_registered(self) -> None:
        pairs = [(s, t) for s, t in checker.TOML_CONTRACTS if s == KTUNER_CARGO]
        self.assertEqual(pairs, [(KTUNER_CARGO, KTUNER_CONTRACT)])

    def test_ktuner_spec_template_is_registered(self) -> None:
        pairs = [(s, t) for s, t in checker.SPEC_TEMPLATES if s == KTUNER_CARGO]
        self.assertEqual(pairs, [(KTUNER_CARGO, KTUNER_SPEC)])

    def test_ktuner_contract_drift_is_reported(self) -> None:
        cases = [("0.2.0", "0.1.0"), ("0.1.0", "0.2.0"), ("1.0.0-rc.1", "1.0.0")]
        for cargo_version, contract_version in cases:
            with self.subTest(cargo=cargo_version, contract=contract_version):
                self.write_ktuner(cargo_version, contract_version, SPEC_TEMPLATE)
                errors = self.check(checker.check_equal, KTUNER_CARGO, KTUNER_CONTRACT)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(KTUNER_CONTRACT, errors[0])
                self.assertIn(f"expected {cargo_version}, found {contract_version}", errors[0])

    def test_ktuner_contract_synchronized_passes(self) -> None:
        for version in ("0.1.0", "1.2.3", "2.0.0-rc.1"):
            with self.subTest(version=version):
                self.write_ktuner(version, version, SPEC_TEMPLATE)
                errors = self.check(checker.check_equal, KTUNER_CARGO, KTUNER_CONTRACT)
                self.assertEqual(errors, [])

    def test_ktuner_spec_template_renders_cargo_version(self) -> None:
        for version in ("0.1.0", "1.2.3", "2.0.0-rc.1"):
            with self.subTest(version=version):
                self.write_ktuner(version, version, SPEC_TEMPLATE)
                errors = self.check(checker.check_spec_template, KTUNER_CARGO, KTUNER_SPEC)
                self.assertEqual(errors, [])

    def test_ktuner_spec_template_requires_one_placeholder(self) -> None:
        cases = [
            SPEC_TEMPLATE.replace("@VERSION@", "0.2.0"),
            add_spec_line(SPEC_TEMPLATE, "# build @VERSION@"),
        ]
        for spec in cases:
            with self.subTest(spec=spec):
                self.write_ktuner("0.2.0", "0.2.0", spec)
                errors = self.check(checker.check_spec_template, KTUNER_CARGO, KTUNER_SPEC)
                self.assertEqual(
                    errors, [f"{KTUNER_SPEC}: expected exactly one @VERSION@ placeholder"]
                )

    def test_ktuner_spec_template_rejects_hardcoded_version(self) -> None:
        spec = SPEC_TEMPLATE.replace("Version:        @VERSION@", "Version:        0.1.0")
        spec = add_spec_line(spec, "# template @VERSION@")
        self.write_ktuner("0.2.0", "0.2.0", spec)
        errors = self.check(checker.check_spec_template, KTUNER_CARGO, KTUNER_SPEC)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("does not render spec Version=0.2.0 (found 0.1.0)", errors[0])

    def test_ktuner_spec_template_rejects_missing_version_line(self) -> None:
        spec = SPEC_TEMPLATE.replace("Version:        @VERSION@\n", "")
        spec = add_spec_line(spec, "# template @VERSION@")
        self.write_ktuner("0.2.0", "0.2.0", spec)
        errors = self.check(checker.check_spec_template, KTUNER_CARGO, KTUNER_SPEC)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("does not render spec Version=0.2.0 (found no Version: line)", errors[0])

    def test_ktuner_spec_template_rejects_duplicate_version_lines(self) -> None:
        spec = add_spec_line(SPEC_TEMPLATE, "Version:        0.1.0")
        self.write_ktuner("0.2.0", "0.2.0", spec)
        errors = self.check(checker.check_spec_template, KTUNER_CARGO, KTUNER_SPEC)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("found 0.2.0, 0.1.0", errors[0])

    def test_ktuner_spec_template_ignores_other_version_fields(self) -> None:
        spec = add_spec_line(SPEC_TEMPLATE, "Provides:       ktuner = 0.1.0")
        self.write_ktuner("0.2.0", "0.2.0", spec)
        errors = self.check(checker.check_spec_template, KTUNER_CARGO, KTUNER_SPEC)
        self.assertEqual(errors, [])


class RealRepositoryTest(unittest.TestCase):
    def test_real_ktuner_metadata_is_synchronized(self) -> None:
        errors: list[str] = []
        checker.check_equal(errors, KTUNER_CARGO, KTUNER_CONTRACT)
        checker.check_spec_template(errors, KTUNER_CARGO, KTUNER_SPEC)
        self.assertEqual(errors, [])

    def test_real_ktuner_spec_uses_version_placeholder(self) -> None:
        content = (REPO_ROOT / KTUNER_SPEC).read_text()
        self.assertEqual(checker.SPEC_VERSION_RE.findall(content), ["@VERSION@"])
        self.assertEqual(content.count("@VERSION@"), 1)


class MainEntryPointTest(FixtureTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.copy_contract_files()

    def copy_contract_files(self) -> None:
        paths = {p for pair in checker.TOML_CONTRACTS for p in pair}
        paths |= {p for pair in checker.VERSION_TEMPLATES + checker.SPEC_TEMPLATES for p in pair}
        paths |= set(checker.AGENT_MEMORY_JSON) | {AGENT_MEMORY_LOCK}
        for relative in sorted(paths):
            destination = self.root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_ROOT / relative, destination)

    def run_main(self) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = checker.main()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_main_passes_on_synchronized_fixture(self) -> None:
        code, stdout, stderr = self.run_main()
        self.assertEqual(code, 0, stderr)
        self.assertIn("Component version metadata is synchronized.", stdout)

    def test_main_reports_ktuner_contract_drift(self) -> None:
        contract = self.root / KTUNER_CONTRACT
        text = contract.read_text()
        drifted = re.sub(r'(?m)^version = "[^"]+"$', 'version = "99.99.99"', text, count=1)
        self.assertNotEqual(text, drifted)
        contract.write_text(drifted)
        code, _, stderr = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn(KTUNER_CONTRACT, stderr)
        self.assertIn("found 99.99.99", stderr)

    def test_main_reports_ktuner_spec_template_drift(self) -> None:
        spec = self.root / KTUNER_SPEC
        text = spec.read_text()
        drifted = re.sub(r"(?m)^Version:.*$", "Version:        99.99.99", text, count=1)
        self.assertNotEqual(text, drifted)
        spec.write_text(drifted)
        code, _, stderr = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn(KTUNER_SPEC, stderr)
        self.assertIn("expected exactly one @VERSION@ placeholder", stderr)

    def test_main_still_reports_existing_contract_drift(self) -> None:
        source = "src/os-skills/component.toml"
        target = "src/os-skills/cosh-extension.json"
        self.assertIn((source, target), checker.TOML_CONTRACTS)
        extension = self.root / target
        payload = json.loads(extension.read_text())
        payload["version"] = "99.99.99"
        extension.write_text(json.dumps(payload))
        code, _, stderr = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn(target, stderr)

    def test_main_passes_on_the_real_repository(self) -> None:
        checker.ROOT = REPO_ROOT
        code, stdout, stderr = self.run_main()
        self.assertEqual(code, 0, stderr)
        self.assertIn("Component version metadata is synchronized.", stdout)


if __name__ == "__main__":
    unittest.main()
