from __future__ import annotations

import sys
import sysconfig
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from l1_pytest_evidence import CASES, PYTEST_VERSION, Run, run_case, score, verdict

MANIFEST = "ValueError: manifest schema mismatch"
CAPACITY = "RuntimeError: slot capacity exhausted"
PARAM_NODE = "test_case.py::test_pack_total[triple]"
ASSERTION = "assert 21 == 14"


@pytest.mark.parametrize(
    "layout",
    [
        "[FAIL] {node}\n    {reason}",
        "{node} FAILED [ 50%]\n{reason}",
        "| {node} | {reason} |",
        "- {node}: {reason}",
        "rerun selector: {node}\ndiagnostic: {reason}",
    ],
)
def test_visible_parameter_evidence_needs_no_header(layout: str) -> None:
    assert all(
        score("parameter", layout.format(node=PARAM_NODE, reason=ASSERTION)).values()
    )


@pytest.mark.parametrize(
    "not_a_selector",
    [
        f"other/{PARAM_NODE}",
        PARAM_NODE + "extra",
        PARAM_NODE + "::child",
        PARAM_NODE[:-1],
    ],
)
def test_rerun_selector_must_be_literal_and_complete(not_a_selector: str) -> None:
    checks = score(
        "parameter", f"rerun selector: {not_a_selector}\ndiagnostic: {ASSERTION}"
    )
    assert not checks[f"{PARAM_NODE}: full node ID"]
    assert checks[f"{PARAM_NODE}: reason present anywhere: {ASSERTION}"]


def two_failures(first: str, second: str) -> dict[str, bool]:
    return score(
        "independent",
        f"FAILED test_case.py::test_load_manifest - {first}\n"
        f"FAILED test_case.py::test_allocate_slot - {second}\n",
    )


def test_causes_belong_to_their_own_tests() -> None:
    assert all(two_failures(MANIFEST, CAPACITY).values())
    swapped = two_failures(CAPACITY, MANIFEST)
    for name, reason in (
        ("test_load_manifest", MANIFEST),
        ("test_allocate_slot", CAPACITY),
    ):
        assert swapped[f"test_case.py::{name}: reason present anywhere: {reason}"]
        assert not swapped[f"test_case.py::{name}: attributed reason: {reason}"]
    removed = two_failures(MANIFEST, "")
    assert not removed[
        f"test_case.py::test_allocate_slot: reason present anywhere: {CAPACITY}"
    ]
    assert not removed[
        f"test_case.py::test_allocate_slot: attributed reason: {CAPACITY}"
    ]


def test_unattributed_literals_are_distinct_from_missing_evidence() -> None:
    checks = score(
        "independent",
        f"selectors: test_case.py::test_load_manifest, test_case.py::test_allocate_slot\n"
        f"diagnostics: {CAPACITY}; {MANIFEST}",
    )
    for name, reason in (
        ("test_load_manifest", MANIFEST),
        ("test_allocate_slot", CAPACITY),
    ):
        assert checks[f"test_case.py::{name}: full node ID"]
        assert checks[f"test_case.py::{name}: reason present anywhere: {reason}"]
        assert not checks[f"test_case.py::{name}: attributed reason: {reason}"]


def test_node_led_records_switch_owner() -> None:
    first = "test_case.py::test_load_manifest"
    second = "test_case.py::test_allocate_slot"
    assert all(
        score(
            "independent", f"- {first}: {MANIFEST}\n| {second} | {CAPACITY} |"
        ).values()
    )
    mixed = score(
        "independent", f"FAILED {first}\n[FAIL] {second}\n{MANIFEST}\n{CAPACITY}"
    )
    assert not mixed[f"{first}: attributed reason: {MANIFEST}"]


def test_setup_phase_is_not_just_an_error_count() -> None:
    output = (
        "ERROR test_case.py::test_load_catalog - LookupError: catalog revision missing"
    )
    assert not score("setup", output)["test_case.py::test_load_catalog: setup phase"]
    mixed = "1. [FAIL] ERROR at setup of test_load_catalog\n" + output
    checks = score("setup", mixed)
    assert checks["test_case.py::test_load_catalog: setup phase"]
    assert not checks["test_case.py::test_load_catalog: no conflicting failure label"]


@pytest.mark.parametrize(
    "wrong", ["12 passed", "2 passed, 1 error", "2 passed\nFAILED test_x"]
)
def test_passing_control_rejects_false_success(wrong: str) -> None:
    assert not all(score("passing", wrong).values())


def test_exit_status_and_baseline_take_precedence() -> None:
    good = Run(1, None, 30, "sample.log", {"cause": True})
    missing = replace(good, evidence={"cause": False})
    assert verdict(missing, missing, 1) == "invalid-baseline"
    assert verdict(good, missing, 1) == "loss"
    assert verdict(good, replace(good, exit_code=0), 1) == "loss"
    assert verdict(good, replace(good, output_bytes=50), 1) == "retained"
    assert (
        verdict(good, replace(good, error="timeout", exit_code=None), 1) == "run-error"
    )


@pytest.mark.skipif(
    pytest.__version__ != PYTEST_VERSION, reason=f"requires pytest {PYTEST_VERSION}"
)
@pytest.mark.parametrize("case", CASES)
def test_real_native_baseline(case: str, tmp_path: Path) -> None:
    scripts = Path(sysconfig.get_path("scripts"))
    run = run_case(
        case, [sys.executable, "-m", "pytest"], tmp_path / "native.log", scripts, 30
    )
    assert verdict(run, run, int(bool(CASES[case]))) == "retained", run


def test_timeout_and_launch_failure_preserve_logs(tmp_path: Path) -> None:
    scripts = Path(sysconfig.get_path("scripts"))
    log = tmp_path / "timeout.log"
    sleepy = [
        sys.executable,
        "-c",
        "import time; print('partial', flush=True); time.sleep(60)",
    ]
    timeout = run_case("passing", sleepy, log, scripts, 2)
    assert timeout.error == "timeout"
    assert timeout.exit_code is None
    assert b"partial" in log.read_bytes()
    missing = run_case("passing", [str(tmp_path / "absent")], log, scripts, 2)
    assert missing.error and missing.exit_code is None and log.read_bytes() == b""
