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
    write_json(predictions, [{"instance_id": solved, "model_patch": "diff --git a/f b/f"}])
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
        check=False,
        text=True,
        encoding="utf-8",
        timeout=15,
    )

    assert result.returncode == 1
    assert result.stderr.strip() == f"invalid predictions document: {predictions}"
    assert not output.exists()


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


@pytest.mark.parametrize(
    "ended_at",
    [
        True,
        "   ",
        "not-a-time",
        "2026-12-01",
        "2026-02-30T00:00:00Z",
        "2026-12-01T01:45:00+00:60",
    ],
)
def test_invalid_end_time_keeps_metadata_only_shard_pending(
    tmp_path: Path, ended_at: object
) -> None:
    seed_run_tree(tmp_path, tmp_path, "current")
    write_json(
        tmp_path / "host2/out/repeat-1/arm-a/run/run_metadata.json",
        {"instance_ids": ["waiting"], "ended_at": ended_at},
    )
    cell = solve_rate_cells(tmp_path, str(tmp_path))["repeat1-arma"]
    report = json.loads((tmp_path / "reports/solve_rate.json").read_bytes())
    pooled = report["pooled_by_arm_over_repeats"]["a"]

    assert cell["unscored_ids"] == ["waiting"]
    assert cell["selected"] == pooled["selected"] == 3
    assert cell["resolved"] == pooled["resolved"] == 1
    assert not cell["evaluation_complete"] and not pooled["evaluation_complete"]
    assert cell["solve_rate_pct"] is pooled["solve_rate_pct"] is None


@pytest.mark.parametrize("ended_at", ["2026-12-01T00:00:00Z", "2026-12-01T00:00:00.123456789Z"])
def test_z_end_time_completes_metadata_only_shard(tmp_path: Path, ended_at: str) -> None:
    write_json(
        tmp_path / "host1/out/repeat-1/arm-a/run/run_metadata.json",
        {"instance_ids": ["case-one"], "ended_at": ended_at},
    )
    cell = solve_rate_cells(tmp_path, str(tmp_path))["repeat1-arma"]
    assert cell["evaluation_complete"]
    assert cell["solve_rate_pct"] == 0.0


@pytest.mark.parametrize(
    ("preds_bytes", "expected_error"),
    [
        pytest.param(b"{}", "lack usable submitted patches", id="empty-dict"),
        pytest.param(b"[]", "lack usable submitted patches", id="empty-list"),
        pytest.param(
            b'{"solved":{"instance_id":"solved","model_patch":""}}',
            "lack usable submitted patches",
            id="empty-patch-string",
        ),
        pytest.param(
            b'{"solved":{"instance_id":"solved","model_patch":"   \\n\\t"}}',
            "lack usable submitted patches",
            id="whitespace-only-patch",
        ),
        pytest.param(
            b'{"solved":{"instance_id":"solved","model_patch":null}}',
            "lack usable submitted patches",
            id="null-patch",
        ),
        pytest.param(
            b'{"solved":{"instance_id":"solved"}}',
            "lack usable submitted patches",
            id="missing-model-patch",
        ),
        pytest.param(
            json.dumps(
                [
                    {"instance_id": "solved", "model_patch": "diff --git a/a b/a"},
                    {"instance_id": "solved", "model_patch": ""},
                ]
            ).encode("utf-8"),
            "lack usable submitted patches",
            id="duplicate-list-last-clears-patch",
        ),
        pytest.param(
            json.dumps(
                [
                    {"instance_id": "solved", "model_patch": "diff --git a/a b/a"},
                    {"instance_id": "solved", "model_patch": None},
                ]
            ).encode("utf-8"),
            "lack usable submitted patches",
            id="duplicate-list-last-nulls-patch",
        ),
        pytest.param(
            b'{"solved":{"instance_id":"solved","model_patch":123}}',
            "expected string or null model_patch",
            id="non-string-patch",
        ),
        pytest.param(
            b'{"solved":',
            "invalid predictions document",
            id="truncated-json",
        ),
        pytest.param(
            b'{"solved":"\xff"}',
            "invalid predictions document",
            id="invalid-utf8",
        ),
        pytest.param(
            b"null",
            "expected JSON object or list",
            id="wrong-root-shape",
        ),
        pytest.param(
            b'{"solved":{"model_patch":"diff"},"solved":{"model_patch":""}}',
            "duplicate JSON key",
            id="duplicate-dict-keys",
        ),
        pytest.param(
            b'{"other":{"instance_id":"solved","model_patch":"diff"}}',
            "mismatched instance_id",
            id="mismatched-dict-instance-id",
        ),
        pytest.param(
            b'{"solved":"diff --git a/a b/a"}',
            "lack usable submitted patches",
            id="bare-string-value",
        ),
        pytest.param(
            b'[{"instance_id":"   ","model_patch":"diff"}]',
            "lack usable submitted patches",
            id="blank-instance-id",
        ),
        pytest.param(
            b'{"  ":{"instance_id":"  ","model_patch":"diff"}}',
            "lack usable submitted patches",
            id="blank-dict-key",
        ),
    ],
)
def test_solve_rate_rejects_resolved_without_usable_submitted_patch(
    tmp_path: Path, preds_bytes: bytes, expected_error: str
) -> None:
    run = tmp_path / "host1/out/repeat-1/arm-a/run"
    run.mkdir(parents=True)
    write_json(
        run.parent / "selection.json",
        {"instance_ids": ["solved"], "attempt_complete": True, "attempt_exit": 0},
    )
    preds = run / "preds.json"
    preds.write_bytes(preds_bytes)

    evaluation = tmp_path / "host1/eval/repeat-1-arm-a"
    write_json(
        evaluation / "evaluate/model.run-1.json",
        {
            "submitted_instances": 1,
            "completed_instances": 1,
            "resolved_ids": ["solved"],
        },
    )
    digest = hashlib.sha256(preds_bytes).hexdigest()
    (evaluation / ".eval-complete").write_text(f"{digest} run-1\n", encoding="utf-8")

    output = tmp_path / "reports/solve_rate.json"
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            str(SOLVE_RATE),
            "--evals",
            str(tmp_path),
            "--runs",
            str(tmp_path),
            "--out",
            str(output),
        ],
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
        timeout=15,
    )

    assert result.returncode == 1
    assert expected_error in result.stderr
    assert not output.exists()


def test_solve_rate_accepts_last_valid_duplicate_list_patch_and_zero_resolved(
    tmp_path: Path,
) -> None:
    # Arm A: duplicate list records where the last entry supplies a valid patch.
    arm_a = tmp_path / "host1/out/repeat-1/arm-a"
    write_json(
        arm_a / "selection.json",
        {"instance_ids": ["solved"], "attempt_complete": True, "attempt_exit": 0},
    )
    preds_a = arm_a / "run/preds.json"
    write_json(
        preds_a,
        [
            {"instance_id": "solved", "model_patch": ""},
            {"instance_id": "solved", "model_patch": "diff --git a/a b/a"},
            "junk",
        ],
    )
    eval_a = tmp_path / "host1/eval/repeat-1-arm-a"
    write_json(
        eval_a / "evaluate/model.run-1.json",
        {"submitted_instances": 1, "completed_instances": 1, "resolved_ids": ["solved"]},
    )
    (eval_a / ".eval-complete").write_text(
        f"{hashlib.sha256(preds_a.read_bytes()).hexdigest()} run-1\n", encoding="utf-8"
    )

    # Arm B: empty predictions with zero resolved is a valid 0% cell.
    arm_b = tmp_path / "host1/out/repeat-1/arm-b"
    write_json(
        arm_b / "selection.json",
        {"instance_ids": ["unsolved"], "attempt_complete": True, "attempt_exit": 0},
    )
    preds_b = arm_b / "run/preds.json"
    write_json(preds_b, {})
    eval_b = tmp_path / "host1/eval/repeat-1-arm-b"
    write_json(
        eval_b / "evaluate/model.run-1.json",
        {"submitted_instances": 0, "completed_instances": 0, "resolved_ids": []},
    )
    (eval_b / ".eval-complete").write_text(
        f"{hashlib.sha256(preds_b.read_bytes()).hexdigest()} run-1\n", encoding="utf-8"
    )

    cells = solve_rate_cells(tmp_path, str(tmp_path), str(tmp_path))
    assert cells["repeat1-arma"]["resolved"] == 1
    assert cells["repeat1-arma"]["solve_rate_pct"] == 100.0
    assert cells["repeat1-armb"]["resolved"] == 0
    assert cells["repeat1-armb"]["unresolved_ids"] == ["unsolved"]
    assert cells["repeat1-armb"]["solve_rate_pct"] == 0.0


def test_solve_rate_keeps_unverdicted_blank_patch_entry_unscored(
    tmp_path: Path,
) -> None:
    """A submitted blank-patch entry without a verdict must keep the cell incomplete."""
    arm = tmp_path / "host1/out/repeat-1/arm-a"
    write_json(
        arm / "selection.json",
        {"instance_ids": ["A", "B"], "attempt_complete": True, "attempt_exit": 0},
    )
    preds = arm / "run/preds.json"
    write_json(
        preds,
        {
            "A": {"instance_id": "A", "model_patch": "diff --git a/f b/f"},
            "B": {"instance_id": "B", "model_patch": ""},
        },
    )
    evaluation = tmp_path / "host1/eval/repeat-1-arm-a"
    write_json(
        evaluation / "evaluate/model.run-1.json",
        {"submitted_instances": 2, "completed_instances": 1, "resolved_ids": ["A"]},
    )
    (evaluation / ".eval-complete").write_text(
        f"{hashlib.sha256(preds.read_bytes()).hexdigest()} run-1\n", encoding="utf-8"
    )

    cells = solve_rate_cells(tmp_path, str(tmp_path), str(tmp_path))
    cell = cells["repeat1-arma"]
    assert cell["evaluation_complete"] is False
    assert cell["solve_rate_pct"] is None
    assert cell["hosts_scored"] == 0
    assert cell["unscored_ids"] == ["B"]
    assert cell["unresolved_ids"] == []
    report = json.loads((tmp_path / "reports/solve_rate.json").read_text(encoding="utf-8"))
    assert report["cells"][0]["evaluation_status"] == "incomplete"


def test_bom_predictions_work_for_both_scored_and_pending_cells(
    tmp_path: Path,
) -> None:
    bom_preds = b'\xef\xbb\xbf{"solved":{"instance_id":"solved","model_patch":"diff"}}'
    arm_a = tmp_path / "host1/out/repeat-1/arm-a"
    write_json(arm_a / "selection.json", {"instance_ids": ["solved"], "attempt_complete": True})
    preds_a = arm_a / "run/preds.json"
    preds_a.parent.mkdir(parents=True, exist_ok=True)
    preds_a.write_bytes(bom_preds)
    eval_a = tmp_path / "host1/eval/repeat-1-arm-a"
    write_json(
        eval_a / "evaluate/model.run-1.json",
        {"submitted_instances": 1, "completed_instances": 1, "resolved_ids": ["solved"]},
    )
    (eval_a / ".eval-complete").write_text(
        f"{hashlib.sha256(bom_preds).hexdigest()} run-1\n", encoding="utf-8"
    )

    arm_b = tmp_path / "host1/out/repeat-1/arm-b"
    write_json(arm_b / "selection.json", {"instance_ids": ["solved"], "attempt_complete": True})
    preds_b = arm_b / "run/preds.json"
    preds_b.parent.mkdir(parents=True, exist_ok=True)
    preds_b.write_bytes(bom_preds)

    cells = solve_rate_cells(tmp_path, str(tmp_path), str(tmp_path))
    assert cells["repeat1-arma"]["solve_rate_pct"] == 100.0
    assert cells["repeat1-armb"]["unscored_ids"] == ["solved"]
    assert cells["repeat1-armb"]["solve_rate_pct"] is None
