# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""Offline L4 fixtures. No provider calls or generated code execution."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "assets" / "scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    from analyze_paired_outcomes import Observation, analyze, summarize, valid_usage
finally:
    sys.path.pop(0)

TASKS = ("private-1", "private-2", "private-3")


def write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def fixture(
    tmp_path: Path,
    swapped: bool = True,
    *,
    slot: int = 1,
    tasks: tuple[str, ...] = TASKS,
) -> Path:
    host = tmp_path / f"host{slot}-private"
    sweep = host / "out" / "repeat-1"
    sweep.mkdir(parents=True)
    (sweep / "sweep-summary.txt").write_text(
        f"[sweep] sweep repeat=1 arms=a,b instances={len(tasks)} temperature=0\n"
        "[sweep] revision=abc123\n[sweep] model_alias=snapshot\n"
        "[sweep] all arms produced evidence-backed results\n"
    )
    for when in ("before", "after"):
        write(
            sweep / f"model-created.{when}.json",
            {"data": [{"id": "snapshot", "created": 12345}]},
        )
    for side in ["a", "b"]:
        arm = sweep / f"arm-{side}"
        run = arm / "run"
        write(
            arm / "selection.json",
            {"instance_ids": tasks, "attempt_complete": True, "attempt_exit": 0},
        )
        write(run / "run_metadata.json", {"instance_ids": tasks})
        instances = {}
        for i, task in enumerate(tasks):
            n = 100 if side == "a" else (120, 20, 70)[i]
            if side == "b":
                write(
                    run / "openclaw-tokenless-evidence" / f"{task}.json",
                    {"instance_id": task, "strong": True},
                )
            instances[task] = {
                "prompt_tokens": n,
                "input_tokens": n - 5,
                "cache_read_tokens": 5,
                "output_tokens": 8,
                "requests": 1,
                "aggregate_agrees": True,
            }
        write(arm / "report.json", {"arm": side, "instances": instances})
        preds = run / "preds.json"
        predictions = [
            {"instance_id": task, "model_patch": "fixture"} for task in tasks
        ]
        # The current runner writes an ID-keyed map. Exercise list input too.
        write(
            preds,
            {p["instance_id"]: p for p in predictions} if side == "a" else predictions,
        )
        evaluation = host / "eval" / f"repeat-1-arm-{side}"
        digest = hashlib.sha256(preds.read_bytes()).hexdigest()
        tag = f"l4r1{side}-0123456789ab-{digest[:12]}"
        resolved = tasks[::2] if side == "b" and swapped else tasks[:2]
        write(
            evaluation / "evaluate" / f"model.{tag}.json",
            {
                "resolved_ids": resolved,
                "unresolved_ids": sorted(set(tasks) - set(resolved)),
                "error_ids": [],
                "submitted_instances": len(tasks),
            },
        )
        (evaluation / ".eval-complete").write_text(f"{digest} {tag}\n")
    return host


def test_identical_aggregates_can_hide_a_regression(tmp_path: Path) -> None:
    fixture(tmp_path / "first", False)
    fixture(tmp_path / "second", True)
    left, right = [analyze(tmp_path / name, 1) for name in ("first", "second")]
    for doc in (left, right):
        assert doc["a_correct"] == doc["b_correct"] == 2
        assert doc["scored"] == 3 and doc["delta_pp"] == 0
        assert sum(doc["counts"].values()) == doc["selected_union"] == 3
        assert doc["usage"]["all_scored"]["input_tokens"]["b"] == 195
        assert doc["usage"]["all_scored"]["prompt_tokens"] == {
            "a": 300,
            "b": 210,
            "savings_pct": 30,
        }
        assert "private" not in json.dumps(doc)
    assert left["counts"]["regressed"] == 0
    assert right["counts"]["improved"] == right["counts"]["regressed"] == 1
    assert left["usage"]["both_correct"]["prompt_tokens"]["savings_pct"] == 30
    assert right["usage"]["both_correct"]["prompt_tokens"]["savings_pct"] == -20


def test_misplaced_or_disputed_usage_keeps_verdicts(tmp_path: Path) -> None:
    sweep = fixture(tmp_path) / "out/repeat-1"
    path = sweep / "arm-b/report.json"
    report = json.loads(path.read_text())
    report["totals"] = {"instances_with_disagreeing_aggregate": [TASKS[0]]}
    write(path, report)
    partial = analyze(tmp_path, 1)
    assert partial["usage"]["all_scored"]["measured_pairs"] == 2
    assert partial["usage"]["both_correct"]["missing_pairs"] == 1

    path.write_bytes((sweep / "arm-a/report.json").read_bytes())
    misplaced = analyze(tmp_path, 1)
    assert misplaced["counts"] == partial["counts"]
    assert misplaced["scored"] == 3
    assert misplaced["usage"]["all_scored"]["missing_pairs"] == 3
    assert misplaced["usage"]["all_scored"]["prompt_tokens"]["b"] is None


@pytest.mark.parametrize("side", ["a", "b"])
@pytest.mark.parametrize("damage", ["duplicate_dispute", "truncated"])
def test_cli_keeps_verdicts_when_usage_fails(
    tmp_path: Path, side: str, damage: str
) -> None:
    host = fixture(tmp_path)
    expected = analyze(tmp_path, 1)
    original_usage = expected.pop("usage")
    report = host / f"out/repeat-1/arm-{side}/report.json"
    if damage == "duplicate_dispute":
        data = json.loads(report.read_text())
        data["totals"] = {"instances_with_disagreeing_aggregate": [TASKS[0], TASKS[0]]}
        write(report, data)
    else:
        report.write_text('{"instances":')

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "analyze_paired_outcomes.py"),
            "--runs",
            str(tmp_path),
            "--repeat",
            "1",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    actual = json.loads(result.stdout)
    usage = actual.pop("usage")
    assert actual == expected
    assert actual["scored"] == 3
    assert usage["both_correct"]["missing_pairs"] == 1
    assert usage["both_correct"]["prompt_tokens"]["savings_pct"] is None
    all_scored = usage["all_scored"]
    if damage == "duplicate_dispute":
        assert all_scored["measured_pairs"] == 2 and all_scored["missing_pairs"] == 1
        assert usage["regressed"] == original_usage["regressed"]
        assert usage["improved"] == original_usage["improved"]
    else:
        assert all_scored["measured_pairs"] == 0 and all_scored["missing_pairs"] == 3
        assert all_scored["prompt_tokens"] == {
            "a": None,
            "b": None,
            "savings_pct": None,
        }


@pytest.mark.parametrize(
    "bad_fields",
    [
        {"instances": ["bad"]},
        {"totals": ["bad"]},
        {"totals": {"instances_with_disagreeing_aggregate": "bad"}},
        {"totals": {"instances_with_disagreeing_aggregate": [None]}},
    ],
)
def test_unusable_usage_metadata_withholds_counters_only(
    tmp_path: Path, bad_fields: dict
) -> None:
    path = fixture(tmp_path) / "out/repeat-1/arm-a/report.json"
    write(path, {**json.loads(path.read_text()), **bad_fields})
    doc = analyze(tmp_path, 1)
    assert doc["scored"] == doc["usage"]["all_scored"]["missing_pairs"] == 3
    assert doc["counts"]["regressed"] == doc["counts"]["improved"] == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("requests", False),
        ("prompt_tokens", 0.1),
        ("cache_read_tokens", 101),
        ("output_tokens", -1),
        ("input_tokens", 7),
        ("aggregate_agrees", False),
        ("aggregate_agrees", 0),
        ("aggregate_agrees", "false"),
    ],
)
def test_bad_counts_do_not_remove_outcomes(
    tmp_path: Path, field: str, value: object
) -> None:
    path = fixture(tmp_path) / "out/repeat-1/arm-a/report.json"
    doc = json.loads(path.read_text())
    doc["instances"]["private-1"][field] = value
    write(path, doc)
    out = analyze(tmp_path, 1)
    assert out["scored"] == 3
    assert out["usage"]["all_scored"]["measured_pairs"] == 2
    assert out["usage"]["both_correct"]["missing_pairs"] == 1
    assert out["usage"]["both_correct"]["prompt_tokens"]["savings_pct"] is None


@pytest.mark.parametrize(
    "kind",
    [
        "empty",
        "stale",
        "missing",
        "missing_activation",
        "harness",
        "different_repeat",
        "unfinished",
        "failed",
        "no_verdict",
        "pending",
        "old_selection",
    ],
)
def test_invalid_evidence_never_becomes_a_regression(tmp_path: Path, kind: str) -> None:
    host = fixture(tmp_path)
    sweep = host / "out/repeat-1"
    arm = sweep / "arm-b"
    pred = arm / "run/preds.json"
    ev = host / "eval/repeat-1-arm-b"
    report = next((ev / "evaluate").glob("*.json"))
    marker = ev / ".eval-complete"
    if kind == "empty":
        write(pred, [])
    elif kind == "stale":
        pred.write_text(pred.read_text() + "\n")
    elif kind == "missing":
        pred.unlink()
    elif kind == "pending":
        marker.write_text("pending")
    elif kind == "different_repeat":
        marker.write_text(marker.read_text().replace("l4r1b", "l4r2b"))
        report.rename(report.with_name(report.name.replace("l4r1b", "l4r2b")))
    elif kind == "missing_activation":
        (arm / "run/openclaw-tokenless-evidence/private-1.json").unlink()
    elif kind == "harness" or kind == "no_verdict":
        data = json.loads(report.read_text())
        data["resolved_ids"] = ["private-3"]
        data["error_ids"] = ["private-1"] if kind == "harness" else []
        write(report, data)
    elif kind == "old_selection":
        write(arm / "run/run_metadata.json", {"instance_ids": ["old"]})
    else:
        write(
            arm / "selection.json",
            {
                "instance_ids": TASKS,
                "attempt_complete": kind != "unfinished",
                "attempt_exit": int(kind == "failed"),
            },
        )
    out = analyze(tmp_path, 1)
    reasons = out["unknown_reasons"]
    assert sum(reasons.values()) == out["counts"]["unknown"]
    if kind == "empty":
        assert (
            out["scored"] == 3
            and out["b_correct"] == 0
            and out["counts"]["regressed"] == 2
        )
    elif kind in ("missing_activation", "harness", "no_verdict"):
        assert out["scored"] == 2 and out["counts"]["unknown"] == 1
        reason = (
            "activation_missing" if kind == "missing_activation" else "verdict_missing"
        )
        assert reasons[reason] == 1
    else:
        assert out["counts"]["unknown"] == 3 and out["scored"] == 0
        assert out["delta_pp"] is None
        incomplete = kind in ("unfinished", "failed", "old_selection")
        assert reasons["attempt_incomplete" if incomplete else "verdict_missing"] == 3


@pytest.mark.parametrize(
    "reason", ["ambiguous_sweep", "missing_model_snapshot", "snapshot_drift"]
)
def test_excluded_host_is_visible_and_cannot_stand_alone(
    tmp_path: Path, reason: str
) -> None:
    sweep = fixture(tmp_path, slot=2, tasks=TASKS[2:]) / "out/repeat-1"
    snapshot = sweep / "model-created.after.json"
    if reason == "ambiguous_sweep":
        summary = sweep / "sweep-summary.txt"
        summary.write_text(summary.read_text() * 2)
    elif reason == "missing_model_snapshot":
        snapshot.unlink()
    else:
        write(snapshot, {"data": [{"id": "snapshot", "created": 111}]})
    with pytest.raises(ValueError, match=f"no verified hosts.*{reason}"):
        analyze(tmp_path, 1)

    fixture(tmp_path, tasks=TASKS[:2])
    doc = analyze(tmp_path, 1)
    assert doc["hosts_total"] == 2 and doc["hosts_verified"] == 1
    assert doc["excluded_hosts"] == [{"reason": reason, "selected_union": 1}]
    assert doc["selected_union"] == 3 and doc["scored"] == 2
    assert (doc["a_rate_pct"], doc["b_rate_pct"]) == (100, 50)
    assert doc["unknown_reasons"]["sweep_unverified"] == doc["counts"]["unknown"] == 1
    assert doc["delta_pp"] == -50 and "activation" in doc["caveat"]
    assert "host2" not in json.dumps(doc) and "private" not in json.dumps(doc)


def test_pool_disjoint_shards_and_ignore_archives(tmp_path: Path) -> None:
    fixture(tmp_path, tasks=TASKS[:2])
    host = fixture(tmp_path, slot=2, tasks=TASKS[2:])
    (tmp_path / "archive-2025/out/repeat-1").mkdir(parents=True)
    summary = host / "out/repeat-1/sweep-summary.txt"
    summary.write_text(
        summary.read_text().replace("temperature=0", "temperature=unset")
    )
    doc = analyze(tmp_path, 1)
    assert doc["hosts_verified"] == doc["hosts_total"] == 2
    assert doc["excluded_hosts"] == []
    assert doc["scored"] == 3 and doc["counts"]["regressed"] == 1
    assert doc["usage"]["all_scored"]["prompt_tokens"]["a"] == 300
    summary.write_text(
        summary.read_text().replace("temperature=unset", "temperature=1")
    )
    with pytest.raises(ValueError, match="incompatible"):
        analyze(tmp_path, 1)


@pytest.mark.parametrize(
    "kind", ["truncated", "non_object", "bad_id", "duplicate", "weak"]
)
def test_bad_activation_only_withholds_its_own_pair(tmp_path: Path, kind: str) -> None:
    evidence = fixture(tmp_path) / "out/repeat-1/arm-b/run/openclaw-tokenless-evidence"
    path = evidence / "private-1.json"
    if kind == "truncated":
        path.write_text("{")
    elif kind == "non_object":
        write(path, [])
    elif kind == "bad_id":
        write(path, {"instance_id": [], "strong": True})
    elif kind == "weak":
        write(path, {"strong": False})
    else:
        shutil.copy(path, evidence / "other.json")
    doc = analyze(tmp_path, 1)
    assert doc["scored"] == 2 and doc["counts"]["both_correct"] == 0
    assert doc["counts"]["unknown"] == doc["unknown_reasons"]["activation_missing"] == 1
    assert doc["usage"]["all_scored"]["measured_pairs"] == 2


def test_optional_null_fields_and_missing_usage(tmp_path: Path) -> None:
    host = fixture(tmp_path)
    arm = host / "out/repeat-1/arm-b"
    write(
        arm / "run/openclaw-tokenless-evidence/private-1.json",
        {"instance_id": None, "strong": True},
    )
    usage = arm / "report.json"
    write(usage, {**json.loads(usage.read_text()), "totals": None})
    report = next((host / "eval/repeat-1-arm-b/evaluate").glob("*.json"))
    data = json.loads(report.read_text())
    data.update(error_ids=None, empty_patch_ids=None, unresolved_ids=None)
    write(report, data)
    doc = analyze(tmp_path, 1)
    assert doc["scored"] == doc["usage"]["all_scored"]["measured_pairs"] == 2
    assert doc["unknown_reasons"]["verdict_missing"] == 1
    usage.unlink()
    assert analyze(tmp_path, 1)["usage"]["all_scored"]["missing_pairs"] == 2


def test_missing_verdict_list_and_submission_count(tmp_path: Path) -> None:
    host = fixture(tmp_path)
    report = next((host / "eval/repeat-1-arm-b/evaluate").glob("*.json"))
    write(report, {"submitted_instances": 3, "unresolved_ids": [TASKS[0]]})
    doc = analyze(tmp_path, 1)
    assert doc["unknown_reasons"]["verdict_missing"] == 2
    assert doc["counts"]["regressed"] == 1
    write(report, {"resolved_ids": [TASKS[0]]})
    with pytest.raises(ValueError, match="submitted_instances"):
        analyze(tmp_path, 1)


def test_missing_arm_is_unmatched(tmp_path: Path) -> None:
    host = fixture(tmp_path)
    shutil.rmtree(host / "out/repeat-1/arm-b")
    doc = analyze(tmp_path, 1)
    assert doc["counts"]["unmatched"] == doc["selected_union"] == 3
    assert not doc["scored"] and not sum(doc["unknown_reasons"].values())
    assert doc["a_rate_pct"] is doc["b_rate_pct"] is doc["delta_pp"] is None


def test_multiple_gaps_count_once_per_pair(tmp_path: Path) -> None:
    sweep = fixture(tmp_path) / "out/repeat-1"
    (sweep / "arm-a/run/preds.json").unlink()
    (sweep / "arm-b/run/openclaw-tokenless-evidence/private-1.json").unlink()
    doc = analyze(tmp_path, 1)
    assert doc["unknown_reasons"]["activation_missing"] == 1
    assert doc["unknown_reasons"]["verdict_missing"] == 2
    assert sum(doc["unknown_reasons"].values()) == doc["counts"]["unknown"] == 3


def test_zero_unmatched_and_missing_are_distinct() -> None:
    zero = valid_usage(
        {
            "prompt_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "requests": 0,
            "aggregate_agrees": None,
        }
    )
    obs = Observation(False, zero)
    doc = summarize([(obs, obs), (None, obs), (Observation(None, None), obs)])
    assert (
        doc["counts"]["unknown"]
        == doc["counts"]["unmatched"]
        == doc["counts"]["both_wrong"]
        == 1
    )
    assert doc["usage"]["both_wrong"]["prompt_tokens"] == {
        "a": 0,
        "b": 0,
        "savings_pct": None,
    }


def test_refuse_duplicate_selection_or_contradictory_results(tmp_path: Path) -> None:
    host = fixture(tmp_path)
    shutil.copytree(host, tmp_path / "host2")
    with pytest.raises(ValueError, match="overlapping"):
        analyze(tmp_path, 1)
    report = next((host / "eval/repeat-1-arm-a/evaluate").glob("*.json"))
    write(
        report,
        {"submitted_instances": 3, "resolved_ids": [TASKS[0]], "error_ids": [TASKS[0]]},
    )
    with pytest.raises(ValueError, match="contradictory"):
        analyze(tmp_path, 1)


@pytest.mark.parametrize(
    "kind, message",
    [
        ("absent", "--runs"),
        ("empty", "no numbered host"),
        ("missing_repeat", "repeat 2"),
        ("unverified", "no verified hosts"),
        ("duplicate", "ambiguous fleet slot"),
    ],
)
def test_cli_input_errors(tmp_path: Path, kind: str, message: str) -> None:
    runs = tmp_path / "runs"
    if kind != "absent":
        runs.mkdir()
    if kind not in ("absent", "empty"):
        host = fixture(runs)
        if kind == "unverified":
            (host / "out/repeat-1/sweep-summary.txt").unlink()
        elif kind == "duplicate":
            (runs / "host1-copy").mkdir()
    cmd = [
        sys.executable,
        str(SCRIPTS / "analyze_paired_outcomes.py"),
        "--runs",
        str(runs),
    ]
    if kind == "missing_repeat":
        cmd.extend(["--repeat", "2"])
    result = subprocess.run(cmd, check=False, capture_output=True, text=True)
    assert result.returncode == 1 and not result.stdout
    assert message in result.stderr and "usage:" not in result.stderr
    assert "Traceback" not in result.stderr


def test_cli_refuses_overwrite_and_exports_no_identifiers(tmp_path: Path) -> None:
    fixture(tmp_path)
    output = tmp_path / "summary.json"
    command = [
        sys.executable,
        str(SCRIPTS / "analyze_paired_outcomes.py"),
        "--runs",
        str(tmp_path),
        "--out",
        str(output),
    ]
    subprocess.run(command, check=True)
    before = output.read_bytes()
    assert json.loads(before)["scored"] == 3
    assert b"private" not in before and b"host1" not in before
    collision = subprocess.run(command, check=False, capture_output=True, text=True)
    assert collision.returncode == 1 and "--out" in collision.stderr
    assert "evidence" not in collision.stderr
    assert output.read_bytes() == before
