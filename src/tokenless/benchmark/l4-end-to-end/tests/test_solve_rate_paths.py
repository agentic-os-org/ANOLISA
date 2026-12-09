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


@pytest.mark.parametrize("scored_hosts", [2, 1, 0])
def test_reject_overlapping_shards(tmp_path: Path, scored_hosts: int) -> None:
    for index, (host, other) in enumerate((("host1", "b"), ("host2", "c"))):
        arm = tmp_path / host / "out/repeat-1/arm-a"
        write_json(arm / "selection.json", {"instance_ids": ["a", other]})
        if index >= scored_hosts:
            continue
        preds = arm / "run/preds.json"
        write_json(preds, [{"instance_id": "a"}])
        evaluation = tmp_path / host / "eval/repeat-1-arm-a"
        write_json(
            evaluation / "evaluate/model.run.json",
            {"resolved_ids": ["a"], "submitted_instances": 1, "completed_instances": 1},
        )
        digest = hashlib.sha256(preds.read_bytes()).hexdigest()
        (evaluation / ".eval-complete").write_text(f"{digest} run\n", encoding="utf-8")

    output = tmp_path / "rates.json"
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(SOLVE_RATE), "--evals", str(tmp_path), "--out", str(output)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert result.returncode == 1, result.stderr
    assert "overlapping task 'a' in repeat 1 arm a:" in result.stderr
    for host in ("host1", "host2"):
        assert str(tmp_path / host) in result.stderr
    assert not output.exists()


def test_legacy_outcomes_without_selection_do_not_imply_overlap(tmp_path: Path) -> None:
    write_json(
        tmp_path / "host1/eval/repeat-1-arm-a/evaluate/model.run.json",
        {"resolved_ids": ["x"], "unresolved_ids": ["x"], "submitted_instances": 1},
    )
    output = tmp_path / "rates.json"
    result = subprocess.run(
        [
            sys.executable, "-X", "utf8", str(SOLVE_RATE), "--allow-legacy",
            "--evals", str(tmp_path), "--out", str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert result.returncode == 1, result.stderr
    assert "legacy evaluation has no selected-task denominator" in result.stderr
    assert "overlapping task" not in result.stderr
    assert not output.exists()


def test_task_can_recur_across_repeats_and_arms(tmp_path: Path) -> None:
    for host, cell in (("host1", "1/arm-a"), ("host2", "1/arm-b"), ("host2", "2/arm-a")):
        write_json(
            tmp_path / host / f"out/repeat-{cell}/selection.json",
            {"instance_ids": ["a"]},
        )
    cells = solve_rate_cells(tmp_path, str(tmp_path))
    assert set(cells) == {"repeat1-arma", "repeat1-armb", "repeat2-arma"}
    for cell in cells.values():
        assert cell["selected"] == 1
        assert cell["unscored_ids"] == ["a"]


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
    "evals_path",
    [
        pytest.param(Path("logs"), id="logs-root"),
        pytest.param(Path("logs") / "collected [ab]", id="logs-ancestor"),
    ],
)
@pytest.mark.parametrize("explicit_runs", [False, True], ids=["inferred", "explicit"])
def test_solve_rate_skips_only_logs_inside_the_requested_tree(
    tmp_path: Path, evals_path: Path, explicit_runs: bool
) -> None:
    evals = tmp_path / evals_path
    runs = tmp_path / "separate runs" if explicit_runs else evals
    seed_run_tree(evals, runs, "target")

    # A stale report under the collected host logs must never be evaluated.
    copied_report = (
        evals / "host1" / "logs" / "repeat-9-arm-a" / "evaluate" / "log-copy.json"
    )
    write_json(copied_report, {"resolved_ids": ["copied-instance-result"]})

    cells = solve_rate_cells(tmp_path, str(evals), str(runs) if explicit_runs else None)
    assert_target_cells(cells)


@pytest.mark.parametrize("explicit_runs", [False, True], ids=["inferred", "explicit"])
@pytest.mark.parametrize("log_name", ["logs", "Logs"])
def test_nested_archive_respects_platform_log_names(
    tmp_path: Path, explicit_runs: bool, log_name: str
) -> None:
    evals = tmp_path / "logs" / "collected [ab]"
    runs = tmp_path / "separate runs" / "logs" if explicit_runs else evals
    seed_run_tree(evals, runs, "target")
    copied_evals = evals / "host1" / log_name
    copied_runs = runs / "host1" / log_name
    seed_run_tree(copied_evals, copied_runs, "copy")

    # An explicitly selected archive always scores in its own right.
    copy = solve_rate_cells(
        tmp_path, str(copied_evals), str(copied_runs) if explicit_runs else None
    )
    assert copy["repeat1-arma"]["hosts_scored"] == 1
    assert copy["repeat1-arma"]["unresolved_ids"] == ["copy-timeout"]
    assert copy["repeat1-armb"]["unscored_ids"] == ["copy-pending"]

    outer = solve_rate_cells(tmp_path, str(evals), str(runs) if explicit_runs else None)
    if log_name == "Logs" and sys.platform != "win32":
        # On POSIX this is a distinct collection. Both its reports and
        # its pending selections belong in the outer result.
        assert outer["repeat1-arma"]["selected"] == 4
        assert outer["repeat1-arma"]["hosts_scored"] == 2
        assert outer["repeat1-armb"]["unscored_ids"] == [
            "copy-pending",
            "target-pending",
        ]
    else:
        assert_target_cells(outer)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows path aliases")
def test_mixed_case_eval_keeps_the_host_and_pending_arm(tmp_path: Path) -> None:
    seed_run_tree(tmp_path, tmp_path, "target")
    host = tmp_path / "host1"
    (host / "eval").rename(host / "Eval")

    # The root can come from a CLI argument or a directory scan.
    for evals, runs in [("host1/Eval", None), (".", ".")]:
        assert_target_cells(solve_rate_cells(tmp_path, evals, runs))
        report = json.loads((tmp_path / "reports/solve_rate.json").read_text("utf-8"))
        assert [cell["host"] for cell in report["cells"]] == ["host1", "host1"]


@pytest.mark.parametrize("relative", [None, ".", "../eval"])
def test_host_eval_uses_only_its_sibling_out(
    tmp_path: Path, relative: str | None
) -> None:
    collection = tmp_path / "logs" / "collected [ab]"
    seed_run_tree(collection, collection, "target")
    host = collection / "host1"
    evals = host / "eval"
    archive = host / "older"
    seed_run_tree(archive, archive, "other")

    cells = solve_rate_cells(evals, relative or str(evals))
    assert_target_cells(cells)
    report = json.loads((evals / "reports/solve_rate.json").read_text("utf-8"))
    assert [cell["host"] for cell in report["cells"]] == ["host1", "host1"]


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
        "2026-12-01T24:00:00Z",
        "2026-12-01T24:00:00.500Z",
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
