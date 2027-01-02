# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import errno
import hashlib
import json
import os
import runpy
import shutil
import subprocess
import sys
from contextlib import closing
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


@pytest.mark.parametrize("denied", ["evals", "runs", "host12-west"])
def test_unreadable_archive_preserves_solve_rate(tmp_path, monkeypatch, denied):
    evals, runs = tmp_path / "evals", tmp_path / "runs"
    seed_run_tree(evals, runs, "current")
    host = runs / "host12-west"
    write_json(
        host / "out/repeat-1/arm-a/selection.json",
        {"instance_ids": ["pending"]},
    )
    report = tmp_path / "solve.json"
    report.write_bytes(b"previous report")
    blocked = host if denied == host.name else tmp_path / denied
    scan = os.scandir

    def deny_scan(path):
        if isinstance(path, (str, os.PathLike)) and Path(path) == blocked:
            raise PermissionError(13, "permission denied", str(blocked))
        return scan(path)

    monkeypatch.setattr(os, "scandir", deny_scan)
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SOLVE_RATE), "--evals", str(evals), "--runs", str(runs), "--out", str(report)],
    )
    with pytest.raises(SystemExit, match="cannot scan.*" + denied):
        runpy.run_path(str(SOLVE_RATE), run_name="__main__")
    assert report.read_bytes() == b"previous report"


def test_partial_host_scan_preserves_solve_rate(tmp_path, monkeypatch):
    evals, runs = tmp_path / "evals", tmp_path / "runs"
    seed_run_tree(evals, runs, "current")
    host = evals / "host1"
    (host / "notes").mkdir()
    report = tmp_path / "solve.json"
    args = [str(SOLVE_RATE), "--evals", str(evals), "--runs", str(runs)]
    monkeypatch.setattr(sys, "argv", [*args, "--out", str(report)])
    runpy.run_path(str(SOLVE_RATE), run_name="__main__")
    previous = report.read_bytes()
    assert json.loads(previous)["per_repeat_arm"]["repeat1-arma"]["hosts_scored"] == 1
    scan = os.scandir

    def partial():
        with scan(host) as entries:
            yield next(entry for entry in entries if entry.name == "notes")
            raise OSError(errno.EIO, "incomplete directory listing", str(host))

    def interrupted_scan(path):
        if isinstance(path, (str, os.PathLike)) and Path(path) == host:
            return closing(partial())
        return scan(path)

    monkeypatch.setattr(os, "scandir", interrupted_scan)
    with pytest.raises(SystemExit, match="cannot scan.*host1"):
        runpy.run_path(str(SOLVE_RATE), run_name="__main__")
    assert report.read_bytes() == previous


@pytest.mark.parametrize("layout", ["collected", "runs", "evals"])
@pytest.mark.parametrize("replacement", ["missing", "file"])
def test_missing_host_archive_preserves_solve_rate(
    replacement: str,
    tmp_path: Path, layout: str, link_host_archive
) -> None:
    evals = tmp_path / "evals [ab]"
    runs = evals if layout == "collected" else tmp_path / "runs [ab]"
    seed_run_tree(evals, runs, "current")
    pending = runs / "host12-west"
    write_json(
        pending / "out/repeat-1/arm-a/selection.json",
        {"instance_ids": ["pending"]},
    )
    link = evals / "host1" if layout == "evals" else pending
    archive = link.rename(tmp_path / "archive")
    link_host_archive(link, archive)
    # A stale backup link is not a numbered fleet slot.
    backup = tmp_path / "backup"
    backup.mkdir()
    link_host_archive(runs / "host2backup", backup)
    backup.rmdir()

    report = tmp_path / "solve.json"
    command = [sys.executable, str(SOLVE_RATE), "--evals", str(evals), "--out", str(report)]
    if runs != evals:
        command.extend(("--runs", str(runs)))
    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    original = report.read_bytes()
    arm = json.loads(original)["per_repeat_arm"]["repeat1-arma"]
    assert (arm["hosts_attempted"], arm["hosts_scored"]) == (2, 1)
    assert arm["unscored_ids"] == ["pending"]
    assert arm["solve_rate_pct"] is None

    # Losing the pending host must not turn a partial run into a scored one.
    archive.rename(tmp_path / "offline")
    if replacement == "file":
        archive.write_text("archive moved", encoding="utf-8")
    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    assert result.returncode == 1, result.stderr
    assert link.name in result.stderr and "symlink" in result.stderr
    assert "Traceback" not in result.stderr
    assert report.read_bytes() == original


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
