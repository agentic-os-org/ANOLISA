# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import hashlib
import json
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SOLVE_RATE = (
    Path(__file__).resolve().parents[1] / "assets" / "scripts" / "analyze_solve_rate.py"
)


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def seed_run_tree(evals_root: Path, runs_root: Path, case_name: str) -> None:
    repeat = runs_root / "host1" / "out" / "repeat-1"
    solved = f"{case_name}-solved"
    predictions = repeat / "arm-a" / "run" / "preds.json"
    write_json(predictions, [{"instance_id": solved}])
    write_json(
        repeat / "arm-a" / "selection.json",
        {"instance_ids": [solved, f"{case_name}-timeout"]},
    )
    write_json(
        repeat / "arm-b" / "selection.json", {"instance_ids": [f"{case_name}-pending"]}
    )
    evaluation = evals_root / "host1" / "eval" / "repeat-1-arm-a"
    write_json(
        evaluation / "evaluate" / "model.local-run.json",
        {"resolved_ids": [solved], "submitted_instances": 1, "completed_instances": 1},
    )
    digest = hashlib.sha256(predictions.read_bytes()).hexdigest()
    (evaluation / ".eval-complete").write_text(
        f"{digest} local-run\n", encoding="utf-8"
    )


def solve_rate_cells(
    work: Path, evals: str, runs: str | None = None
) -> dict[str, dict[str, object]]:
    output = Path("reports") / "solve_rate.json"
    command = [
        sys.executable,
        "-X",
        "utf8",
        str(SOLVE_RATE),
        "--evals",
        evals,
        "--out",
        str(output),
    ]
    if runs is not None:
        command.extend(("--runs", runs))
    result = subprocess.run(
        command,
        cwd=work,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    report = json.loads((work / output).read_text(encoding="utf-8"))
    return report["per_repeat_arm"]


def assert_target_cells(cells: dict[str, dict[str, object]]) -> None:
    assert set(cells) == {"repeat1-arma", "repeat1-armb"}
    scored = cells["repeat1-arma"]
    assert scored["selected"] == 2
    assert scored["resolved"] == 1
    assert scored["solve_rate_pct"] == 50.0
    assert scored["unresolved_ids"] == ["target-timeout"]
    pending = cells["repeat1-armb"]
    assert pending["selected"] == 1
    assert pending["unscored_ids"] == ["target-pending"]
    assert pending["solve_rate_pct"] is None


@pytest.mark.parametrize(
    ("evals", "runs"),
    [
        pytest.param("evals", "runs", id="plain"),
        pytest.param("evals [ab]", "runs", id="bracketed-evals"),
        pytest.param("evals", "runs [ab]", id="bracketed-runs"),
        pytest.param("evals [ab]", "runs [ab]", id="both-bracketed"),
    ],
)
def test_solve_rate_reads_explicit_literal_roots(
    tmp_path: Path, evals: str, runs: str
) -> None:
    seed_run_tree(tmp_path / evals, tmp_path / runs, "target")

    assert_target_cells(solve_rate_cells(tmp_path, evals, runs))


@pytest.mark.parametrize(
    "evals_suffix",
    [
        pytest.param(Path(), id="collected-root"),
        pytest.param(Path("host1") / "eval", id="per-host-eval"),
    ],
)
def test_solve_rate_infers_the_literal_run_root(
    tmp_path: Path, evals_suffix: Path
) -> None:
    collected = Path("collected [ab]")
    requested = tmp_path / collected
    sibling = tmp_path / "collected a"
    seed_run_tree(requested, requested, "target")
    seed_run_tree(sibling, sibling, "neighbor")

    assert_target_cells(solve_rate_cells(tmp_path, str(collected / evals_suffix)))


@pytest.mark.parametrize("layout", ["collected", "separate"])
@pytest.mark.parametrize("other", ["awaiting-score", "no-predictions", "newer-selection"])
def test_run_metadata_keeps_unscored_shards_in_the_pooled_rate(tmp_path, layout, other):
    # Exercise the real metadata writer without importing the runner's orchestrator.
    metadata_module = (
        SOLVE_RATE.parents[6]
        / "benchmark/swe-runner/src/swe_runner/run/io/run_metadata.py"
    )
    snapshot_type = runpy.run_path(str(metadata_module))["RunMetadataSnapshot"]

    evals = tmp_path / "evals"
    runs = evals if layout == "collected" else tmp_path / "runs"
    seed_run_tree(evals, runs, "current")
    first = runs / "host1/out/repeat-1/arm-a"
    write_json(first / "selection.json", {"instance_ids": ["current-solved"]})
    arm = runs / "host2/out/repeat-1/arm-a"
    ids = ["case-one", "case-two"]
    meta = snapshot_type(
        started_at_ns=1_000_000_000,
        ended_at_ns=2_000_000_000,
        agent_name="openclaw",
        workers=2,
        instance_ids=ids,
        succeeded=int(other == "awaiting-score"),
    )
    write_json(arm / "run/run_metadata.json", meta.to_payload())
    if other == "awaiting-score":
        write_json(
            arm / "run/preds.json", {ids[0]: {"instance_id": ids[0], "model_patch": "patch"}}
        )
    elif other == "newer-selection":
        write_json(
            arm / "selection.json", {"instance_ids": ["retry-task"], "attempt_complete": False}
        )

    cells = solve_rate_cells(tmp_path, str(evals), str(runs) if layout == "separate" else None)
    cell = cells["repeat1-arma"]
    assert cell["hosts_attempted"] == 2
    assert cell["hosts_scored"] == 1
    assert cell["resolved"] == 1
    report = json.loads((tmp_path / "reports/solve_rate.json").read_text(encoding="utf-8"))
    pooled = report["pooled_by_arm_over_repeats"]["a"]
    if other == "no-predictions":
        assert cell["unresolved_ids"] == ids
        assert cell["evaluation_complete"]
        assert cell["selected"] == pooled["selected"] == 3
        assert cell["solve_rate_pct"] == pooled["solve_rate_pct"] == 33.3
    else:
        waiting = ids if other == "awaiting-score" else ["retry-task"]
        assert cell["unscored_ids"] == waiting
        assert cell["selected"] == pooled["selected"] == len(waiting) + 1
        assert not cell["evaluation_complete"]
        assert cell["solve_rate_pct"] is pooled["solve_rate_pct"] is None


@pytest.mark.parametrize(
    "contents",
    [
        pytest.param(b'{"case-one":', id="truncated-json"),
        pytest.param(b'{"case-one":"\xff"}', id="invalid-utf8"),
        pytest.param(b"null", id="wrong-shape"),
    ],
)
def test_metadata_only_shard_reports_invalid_predictions(
    tmp_path: Path, contents: bytes
) -> None:
    run = tmp_path / "host1/out/repeat-1/arm-a/run"
    write_json(
        run / "run_metadata.json",
        {"instance_ids": ["case-one"], "ended_at": "2026-12-01T00:00:00+00:00"},
    )
    predictions = run / "preds.json"
    predictions.write_bytes(contents)
    output = tmp_path / "solve_rate.json"

    result = subprocess.run(
        [
            sys.executable, "-X", "utf8", str(SOLVE_RATE),
            "--evals", str(tmp_path), "--out", str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )

    assert result.returncode == 1
    assert result.stderr.strip() == f"invalid predictions document: {predictions}"
    assert not output.exists()


def test_allow_legacy_does_not_parse_unused_predictions(tmp_path: Path) -> None:
    run = tmp_path / "host1/out/repeat-1/arm-a/run"
    write_json(
        run.parent / "selection.json",
        {"instance_ids": ["solved", "timeout"], "attempt_complete": True},
    )
    run.mkdir(parents=True, exist_ok=True)
    (run / "preds.json").write_bytes(b'{"truncated":')
    evaluation = tmp_path / "host1/eval/repeat-1-arm-a"
    write_json(
        evaluation / "evaluate/model.legacy.json",
        {"resolved_ids": ["solved"], "submitted_instances": 1, "completed_instances": 1},
    )
    output = tmp_path / "solve_rate.json"

    result = subprocess.run(
        [
            sys.executable, "-X", "utf8", str(SOLVE_RATE),
            "--evals", str(tmp_path), "--allow-legacy", "--out", str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(output.read_text(encoding="utf-8"))["per_repeat_arm"]["repeat1-arma"][
        "solve_rate_pct"
    ] == 50.0


@pytest.mark.parametrize("suffix", [".old", ".backup"])
def test_backup_cannot_complete_pending_evaluation(tmp_path: Path, suffix: str) -> None:
    evals, runs = "evals [a]", "runs [a]"
    seed_run_tree(tmp_path / evals, tmp_path / runs, "target")
    repeat = tmp_path / runs / "host1/out/repeat-1"
    write_json(repeat / "arm-a/selection.json", {"instance_ids": ["target-solved"]})
    (repeat / "arm-b/selection.json").unlink()
    current = tmp_path / evals / "host1/eval/repeat-1-arm-a"
    backup = current.with_name(current.name + suffix)
    shutil.copytree(current, backup)
    marker = current / ".eval-complete"
    marker.write_text("pending\n", encoding="utf-8")

    cell = solve_rate_cells(tmp_path, evals, runs)["repeat1-arma"]
    assert cell["selected"] == 1
    assert cell["solve_rate_pct"] is None
    report = json.loads((tmp_path / "reports/solve_rate.json").read_text("utf-8"))
    assert report["prediction_verification"] == "incomplete"

    assert len(report["cells"]) == 1
    assert report["cells"][0]["evaluation_status"] == "unscored"

    shutil.rmtree(current)
    cell = solve_rate_cells(tmp_path, evals, runs)["repeat1-arma"]
    assert cell["solve_rate_pct"] is None
    report = json.loads((tmp_path / "reports/solve_rate.json").read_text("utf-8"))
    assert report["prediction_verification"] == "incomplete"
    assert len(report["cells"]) == 1
    assert report["cells"][0]["evaluation_status"] == "unscored"

    shutil.copytree(backup, current)
    cell = solve_rate_cells(tmp_path, evals, runs)["repeat1-arma"]
    assert (cell["selected"], cell["resolved"], cell["solve_rate_pct"]) == (1, 1, 100)


def test_harness_errors_are_unscored_not_model_failures(tmp_path: Path) -> None:
    selected = ["resolved", "graded-failure", "empty-patch", "harness-error", "timeout"]
    for repeat in (1, 2):
        run = tmp_path / "host1" / "out" / f"repeat-{repeat}" / "arm-a" / "run"
        predictions = {
            iid: {"instance_id": iid, "model_patch": "patch"}
            for iid in selected
            if iid != "timeout"
        }
        write_json(run / "preds.json", predictions)
        write_json(
            run.parent / "selection.json",
            {"instance_ids": selected, "attempt_complete": True},
        )
        evaluation = tmp_path / "host1" / "eval" / f"repeat-{repeat}-arm-a"
        report = {
            "submitted_instances": 4,
            "completed_instances": 3 if repeat == 1 else 4,
            "resolved_ids": ["resolved"],
            "empty_patch_ids": ["empty-patch"],
            "error_ids": ["harness-error"] if repeat == 1 else [],
        }
        report_path = evaluation / "evaluate" / f"model.repeat-{repeat}.json"
        write_json(report_path, report)
        digest = hashlib.sha256((run / "preds.json").read_bytes()).hexdigest()
        (evaluation / ".eval-complete").write_text(
            f"{digest} repeat-{repeat}\n", encoding="utf-8"
        )

    cells = solve_rate_cells(tmp_path, str(tmp_path))
    affected = cells["repeat1-arma"]
    assert affected["solve_rate_pct"] is None
    assert affected["unscored_ids"] == ["harness-error"]
    assert affected["error_ids"] == ["harness-error"]
    assert affected["unresolved_ids"] == ["empty-patch", "graded-failure", "timeout"]
    assert cells["repeat2-arma"]["solve_rate_pct"] == 20.0

    output = tmp_path / "reports" / "solve_rate.json"
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["pooled_by_arm_over_repeats"]["a"]["solve_rate_pct"] is None
    assert report["prediction_verification"] == "current"
    assert (
        next(
            row["failed_cells"]
            for row in report["instances_failing_most_often"]
            if row["instance_id"] == "harness-error"
        )
        == 1
    )
    assert report["instances_erroring_most_often"] == [
        {"instance_id": "harness-error", "errored_cells": 1}
    ]

    # A later successful grade turns the harness error back into a normal
    # unresolved instance and restores the affected repeat's rate.
    regraded = (
        tmp_path
        / "host1"
        / "eval"
        / "repeat-1-arm-a"
        / "evaluate"
        / "model.repeat-1.json"
    )
    write_json(
        regraded,
        {
            "submitted_instances": 4,
            "completed_instances": 4,
            "resolved_ids": ["resolved"],
            "empty_patch_ids": ["empty-patch"],
            "error_ids": [],
        },
    )
    cells = solve_rate_cells(tmp_path, str(tmp_path))
    assert cells["repeat1-arma"]["solve_rate_pct"] == 20.0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["pooled_by_arm_over_repeats"]["a"]["solve_rate_pct"] == 20.0


@pytest.mark.parametrize(
    ("error_ids", "empty_patch_ids", "message"),
    [
        (["outsider"], [], "error IDs are outside the selected task set"),
        ([], ["outsider"], "empty patch IDs are outside the selected task set"),
        (["target-solved"], [], "both resolved and errored"),
        (["target-timeout"], ["target-timeout"], "empty patch as errored"),
    ],
)
def test_solve_rate_rejects_invalid_error_ids(
    tmp_path: Path, error_ids: list[str], empty_patch_ids: list[str], message: str
) -> None:
    evals = tmp_path / "evals"
    runs = tmp_path / "runs"
    seed_run_tree(evals, runs, "target")
    report_path = evals / "host1/eval/repeat-1-arm-a/evaluate/model.local-run.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["error_ids"] = error_ids
    report["empty_patch_ids"] = empty_patch_ids
    write_json(report_path, report)
    output = tmp_path / "solve.json"

    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            str(SOLVE_RATE),
            "--evals",
            str(evals),
            "--runs",
            str(runs),
            "--out",
            str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )

    assert result.returncode == 1
    assert message in result.stderr
    assert not output.exists()


def test_solve_rate_rejects_harness_error_without_submitted_patch(tmp_path: Path) -> None:
    evals = tmp_path / "evals"
    runs = tmp_path / "runs"
    seed_run_tree(evals, runs, "target")
    run = runs / "host1/out/repeat-1/arm-a"
    write_json(run / "selection.json", {"instance_ids": ["x", "y"], "attempt_complete": True})
    write_json(run / "run/preds.json", [])
    evaluation = evals / "host1/eval/repeat-1-arm-a"
    write_json(
        evaluation / "evaluate/model.local-run.json",
        {
            "submitted_instances": 1,
            "completed_instances": 1,
            "resolved_ids": [],
            "error_ids": ["x"],
        },
    )
    digest = hashlib.sha256((run / "run/preds.json").read_bytes()).hexdigest()
    (evaluation / ".eval-complete").write_text(f"{digest} local-run\n", encoding="utf-8")
    output = tmp_path / "solve.json"

    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            str(SOLVE_RATE),
            "--evals",
            str(evals),
            "--runs",
            str(runs),
            "--out",
            str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )

    assert result.returncode == 1
    assert "error IDs are outside the submitted task set" in result.stderr
    assert not output.exists()
