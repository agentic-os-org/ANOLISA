#!/usr/bin/env python3
"""Audit source tests against the test-necessity registry."""

from __future__ import annotations

import argparse
import csv
import pathlib
import re
import sys
from dataclasses import dataclass

ROOT = pathlib.Path(__file__).resolve().parent.parent
REGISTRY = ROOT / "scripts" / "test-necessity-registry.tsv"
TEST_ANNOTATION = re.compile(r"^\s*#\[(?:tokio::)?test[\](]")
IGNORE_ANNOTATION = re.compile(r"^\s*#\[ignore")
TEST_FUNCTION = re.compile(
    r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)"
)
PROVISIONED_UID_TESTS = (
    'crates/cosh-core/src/logging.rs::foreign_uid_expired_log_preserves_content',
    'crates/cosh-core/src/logging.rs::foreign_uid_current_log_refuses_append',
    'crates/cosh-shell/src/runtime/logging_tests.rs::foreign_uid_expired_log_preserves_content',
    'crates/cosh-shell/src/runtime/logging_tests.rs::foreign_uid_current_log_refuses_append',
)
SUBPROCESS_ENTRIES = (
    'crates/cosh-shell/src/diagnostics/health/runtime/worker/tests.rs::private_worker_child',
    'crates/cosh-shell/src/diagnostics/health/runtime/job/tests.rs::deadline_job_child',
    'crates/cosh-shell/src/diagnostics/health/collectors/command/tests.rs::controlling_terminal_child',
    'crates/cosh-core/src/oauth_login/task/subprocess_tests.rs::private_subprocess_child',
    'crates/cosh-core/src/tool/save_memory/tests/subprocess.rs::memory_subprocess_fixture',
)
PROVISIONED_HEALTH_MATRIX = (
    'crates/cosh-shell/src/diagnostics/health/runtime/acceptance_tests.rs::live_report_matrix'
)
FIELDS = (
    "rule",
    "pattern",
    "owner",
    "layer",
    "contract",
    "failure",
    "observable",
    "minimum_layer",
    "unique_dimension",
    "evidence",
    "cost",
    "reliability",
    "gate",
    "disposition",
)


@dataclass(frozen=True)
class Rule:
    values: tuple[str, ...]

    @property
    def data(self) -> dict[str, str]:
        return dict(zip(FIELDS, self.values))

    @property
    def is_wildcard(self) -> bool:
        return self.data["pattern"].endswith("*")

    @property
    def prefix(self) -> str:
        return self.data["pattern"].removesuffix("*")


def load_rules() -> tuple[list[Rule], list[str]]:
    failures: list[str] = []
    if not REGISTRY.is_file():
        return [], [f"missing test necessity registry: {REGISTRY}"]
    try:
        with REGISTRY.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.reader(stream, delimiter="\t"))
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        return [], [f"unreadable test necessity registry: {REGISTRY}: {error}"]
    if not rows or tuple(rows[0]) != FIELDS:
        failures.append("registry header does not match the required fields")
        return [], failures
    rules: list[Rule] = []
    seen: set[str] = set()
    for row in rows[1:]:
        if len(row) != len(FIELDS) or any(not value.strip() for value in row):
            failures.append(
                f"registry row has missing or extra fields: {chr(9).join(row)}"
            )
            continue
        rule = Rule(tuple(row))
        name = rule.data["rule"]
        pattern = rule.data["pattern"]
        if name != name.strip() or pattern != pattern.strip():
            failures.append(
                f"registry rule or pattern has leading/trailing whitespace: "
                f"{name!r} -> {pattern!r}"
            )
            continue
        if pattern == "*" or "*" in pattern[:-1]:
            failures.append(
                f"unsupported wildcard position in registry pattern: {pattern}"
            )
            continue
        if name in seen:
            failures.append(f"duplicate registry rule: {name}")
            continue
        seen.add(name)
        rules.append(rule)
    if not rules:
        failures.append("test necessity registry is empty")
    return rules, failures


def source_files() -> list[pathlib.Path]:
    return sorted((ROOT / "crates").rglob("*.rs"))


def source_test_ids(path: pathlib.Path) -> list[str]:
    relative = path.relative_to(ROOT).as_posix()
    annotations = 0
    names: list[str] = []
    pending = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if TEST_ANNOTATION.match(line):
            annotations += 1
            pending = True
            continue
        if pending and (match := TEST_FUNCTION.match(line)):
            names.append(f"{relative}::{match.group(1)}")
            pending = False
    if annotations != len(names):
        raise ValueError(f"parse-error:{relative}:{annotations}:{len(names)}")
    return names


def matching_rule(test_id: str, rules: list[Rule]) -> tuple[Rule | None, bool]:
    exact = [
        rule
        for rule in rules
        if not rule.is_wildcard and test_id == rule.data["pattern"]
    ]
    if exact:
        return exact[0], len(exact) > 1
    matches = [
        rule for rule in rules if rule.is_wildcard and test_id.startswith(rule.prefix)
    ]
    if not matches:
        return None, False
    longest = max(len(rule.prefix) for rule in matches)
    best = [rule for rule in matches if len(rule.prefix) == longest]
    return best[0], len(best) > 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args(argv)
    rules, failures = load_rules()
    if not rules:
        for failure in failures:
            print(f"violation: {failure}", file=sys.stderr)
        print(
            f"test necessity registry failed with {len(failures)} violation(s)",
            file=sys.stderr,
        )
        return 1
    rule_hits = {rule.data["rule"]: 0 for rule in rules}
    seen_ids: set[str] = set()
    test_count = 0
    ignored_count = 0

    for path in source_files():
        lines = path.read_text(encoding="utf-8").splitlines()
        ignored_count += sum(bool(IGNORE_ANNOTATION.match(line)) for line in lines)
        try:
            test_ids = source_test_ids(path)
        except ValueError as error:
            failures.append(str(error))
            continue
        for test_id in test_ids:
            rule, ambiguous = matching_rule(test_id, rules)
            if rule is None:
                failures.append(f"{test_id} has no necessity registry rule")
                continue
            if ambiguous:
                failures.append(f"{test_id} matches equally specific registry rules")
            data = rule.data
            rule_hits[data["rule"]] += 1
            if test_id in seen_ids:
                failures.append(f"duplicate stable source test id: {test_id}")
            seen_ids.add(test_id)
            test_count += 1
            if args.report:
                print(
                    "\t".join(
                        (
                            test_id,
                            data["owner"],
                            data["layer"],
                            data["contract"],
                            data["failure"],
                            data["gate"],
                            data["disposition"],
                            data["unique_dimension"],
                        )
                    )
                )

    for rule, hits in rule_hits.items():
        if hits == 0:
            failures.append(f"stale necessity registry rule matches no test file: {rule}")
    heavy_count = sum(
        rule_hits[rule.data["rule"]]
        for rule in rules
        if rule.data["disposition"] == "explicit-heavy"
    )
    provisioned_count = sum(
        rule_hits[rule.data["rule"]]
        for rule in rules
        if rule.data["pattern"] in PROVISIONED_UID_TESTS
        and rule.data["disposition"] == "explicit-heavy"
    )
    if provisioned_count not in (0, 4):
        failures.append("provisioned foreign-UID regressions must be registered as a complete group of four")
    helper_count = sum(
        rule_hits[rule.data["rule"]]
        for rule in rules
        if rule.data["pattern"] in SUBPROCESS_ENTRIES
        and rule.data["disposition"] == "subprocess-entry"
    )
    if helper_count != len(SUBPROCESS_ENTRIES):
        failures.append("supervised subprocess entries must match their exact registry set")
    health_matrix_count = sum(
        rule_hits[rule.data["rule"]]
        for rule in rules
        if rule.data["pattern"] == PROVISIONED_HEALTH_MATRIX
        and rule.data["disposition"] == "provisioned-health-matrix"
    )
    if health_matrix_count != 1:
        failures.append("the provisioned health report matrix must match its exact registry entry")
    oauth_acceptance_count = sum(
        rule_hits[rule.data["rule"]]
        for rule in rules
        if rule.data["disposition"] == "provisioned-oauth-acceptance"
    )
    if oauth_acceptance_count != 8:
        failures.append(
            "the provisioned pre-release OAuth acceptance tests must match their exact registry set of eight"
        )
    ordinary_ignored_count = (
        ignored_count
        - provisioned_count
        - helper_count
        - health_matrix_count
        - oauth_acceptance_count
    )
    if ordinary_ignored_count != 3 or heavy_count - provisioned_count != 3:
        failures.append(
            f"ordinary ignored tests ({ordinary_ignored_count}) and explicit-heavy registry tests "
            f"({heavy_count - provisioned_count}) must both remain 3"
        )

    for failure in failures:
        print(f"violation: {failure}", file=sys.stderr)
    if failures:
        print(
            f"test necessity registry failed with {len(failures)} violation(s)",
            file=sys.stderr,
        )
        return 1
    print(
        f"test necessity registry passed: {test_count} stable source IDs, "
        f"{len(rule_hits)} contract rules"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
