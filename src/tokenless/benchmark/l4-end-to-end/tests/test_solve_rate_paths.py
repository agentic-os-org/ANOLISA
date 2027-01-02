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

OUTPUT = Path("reports") / "solve_rate.json"


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def seed_run_tree(evals_root: Path, runs_root: Path, case_name: str) -> Path:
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
    path = evaluation / "evaluate" / "model.local-run.json"
    write_json(
        path,
        {"resolved_ids": [solved], "submitted_instances": 1, "completed_instances": 1},
    )
    digest = hashlib.sha256(predictions.read_bytes()).hexdigest()
    (evaluation / ".eval-complete").write_text(
        f"{digest} local-run\n", encoding="utf-8"
    )
    return path


def run_solve_rate(
    work: Path, evals: str, runs: str | None = None
) -> subprocess.CompletedProcess[str]:
    command = [
        sys.executable,
        "-X",
        "utf8",
        str(SOLVE_RATE),
        "--evals",
        evals,
        "--out",
        str(OUTPUT),
    ]
    if runs is not None:
        command.extend(("--runs", runs))
    return subprocess.run(
        command,
        cwd=work,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )


def solve_rate_cells(
    work: Path, evals: str, runs: str | None = None
) -> dict[str, dict[str, object]]:
    result = run_solve_rate(work, evals, runs)
    assert result.returncode == 0, result.stderr or result.stdout
    report = json.loads((work / OUTPUT).read_text(encoding="utf-8"))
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


def test_legacy_inspection_still_checks_verdicts_without_selection(
    tmp_path: Path,
) -> None:
    load = runpy.run_path(str(SOLVE_RATE))["load_reports"]
    path = tmp_path / "host1/eval/repeat-1-arm-a/evaluate/model.run.json"
    report = {"resolved_ids": ["x"], "submitted_instances": 1}
    write_json(path, report)
    (cell,) = load(str(tmp_path), allow_legacy=True)
    assert cell["selected"] is None
    assert cell["submitted"] == 1

    write_json(path, {**report, "unresolved_ids": ["x"]})
    with pytest.raises(SystemExit, match="conflicting resolved_ids and unresolved_ids"):
        load(str(tmp_path), allow_legacy=True)


@pytest.mark.parametrize(
    ("report", "diagnostic"),
    [
        ([], "invalid evaluation report object"),
        ({}, "invalid resolved_ids"),
        ({"resolved_ids": None}, "expected an array"),
        ({"resolved_ids": [""]}, "expected an array"),
        ({"resolved_ids": [["target-solved"]]}, "expected an array"),
        ({"resolved_ids": {"target-solved": False}}, "expected an array"),
        ({"resolved_ids": ["target-solved"] * 2}, "duplicate task IDs"),
        (
            {"resolved_ids": ["other-b", "other-a"]},
            "outside the selected task set: ['other-a', 'other-b']",
        ),
        (
            {"resolved_ids": [], "empty_patch_ids": {"target-timeout": False}},
            "invalid empty_patch_ids",
        ),
        ({"resolved_ids": [], "empty_patch_ids": [3, "a"]}, "invalid empty_patch_ids"),
        ({"resolved_ids": [], "unresolved_ids": None}, "invalid unresolved_ids"),
        (
            {"resolved_ids": [], "error_ids": ["target-timeout"] * 2},
            "duplicate task IDs",
        ),
        ({"resolved_ids": [], "error_ids": ["other"]}, "outside the selected task set"),
        *[
            (
                {"resolved_ids": ["target-solved"], field: ["target-solved"]},
                f"conflicting resolved_ids and {field}",
            )
            for field in ("unresolved_ids", "empty_patch_ids", "error_ids")
        ],
        (
            {"resolved_ids": [], "submitted_instances": "1"},
            "invalid submitted_instances",
        ),
        (
            {"resolved_ids": [], "submitted_instances": True},
            "invalid submitted_instances",
        ),
        (
            {"resolved_ids": [], "completed_instances": -1},
            "invalid completed_instances",
        ),
        (
            {"resolved_ids": [], "completed_instances": 1.5},
            "invalid completed_instances",
        ),
        (
            {"resolved_ids": ["target-solved"], "completed_instances": 0},
            "invalid completed_instances",
        ),
        (
            {
                "resolved_ids": [],
                "unresolved_ids": ["target-solved"],
                "completed_instances": 0,
            },
            "invalid completed_instances",
        ),
        (
            {"resolved_ids": [], "completed_instances": 2},
            "completed_instances exceeds submitted_instances",
        ),
    ],
)
def test_solve_rate_preserves_output_for_invalid_verdicts(
    tmp_path: Path, report: object, diagnostic: str
) -> None:
    evals = tmp_path / "collected"
    source = seed_run_tree(evals, evals, "target")
    if isinstance(report, dict):
        report = {"submitted_instances": 1, "completed_instances": 1, **report}
    write_json(source, report)
    output = tmp_path / OUTPUT
    output.parent.mkdir()
    previous = b'{"previous": true}\n'
    output.write_bytes(previous)

    result = run_solve_rate(tmp_path, str(evals))
    assert result.returncode == 1, result.stderr or result.stdout
    assert diagnostic in result.stderr
    assert source.name in result.stderr
    assert "Traceback" not in result.stderr
    assert output.read_bytes() == previous


@pytest.mark.parametrize(
    "payload",
    [
        '{"resolved_ids":["target-solved","target-solved"]}',
        '{"resolved_ids":[],"resolved_ids":["target-solved"]}',
        '{"resolved_ids":["target-solved"],"unresolved_ids":["target-solved"]}',
        '{"resolved_ids":["target-solved"],"submitted_instances":false}',
        '{"resolved_ids":["target-solved"],"completed_instances":0}',
        '{"resolved_ids":["target-solved"],"empty_patch_ids":{}}',
    ],
)
def test_invalid_verdict_cannot_authorize_an_evaluation_skip(
    tmp_path: Path, payload: str
) -> None:
    report = seed_run_tree(tmp_path, tmp_path, "target")
    run = tmp_path / "host1/out/repeat-1/arm-a/run"
    cell = report.parents[1]
    complete = runpy.run_path(str(SOLVE_RATE))["evaluation_complete"]

    assert complete(run, cell, "local-run")
    report.write_text(payload, encoding="utf-8")
    assert not complete(run, cell, "local-run")


@pytest.mark.parametrize("missing", [False, True], ids=["zero", "omitted"])
def test_solve_rate_checks_submission_counts_before_pooling(
    tmp_path: Path, missing: bool
) -> None:
    # A second host's submission can mask an impossible count in the first.
    evals = tmp_path / "collected"
    source = seed_run_tree(evals, evals, "target")
    other = seed_run_tree(tmp_path / "other", tmp_path / "other", "peer")
    write_json(
        other,
        {
            "resolved_ids": [],
            "unresolved_ids": ["peer-solved"],
            "submitted_instances": 1,
        },
    )
    (tmp_path / "other" / "host1").rename(evals / "host2")
    cells = solve_rate_cells(tmp_path, str(evals))
    assert cells["repeat1-arma"]["solve_rate_pct"] == 25.0
    previous = (tmp_path / OUTPUT).read_bytes()

    report: dict[str, object] = {"resolved_ids": ["target-solved"]}
    if not missing:
        report["submitted_instances"] = 0
    write_json(source, report)
    result = run_solve_rate(tmp_path, str(evals))
    assert result.returncode == 1, result.stderr or result.stdout
    reason = "missing" if missing else "invalid"
    assert f"{reason} submitted_instances" in result.stderr
    assert source.name in result.stderr
    assert (tmp_path / OUTPUT).read_bytes() == previous


@pytest.mark.parametrize(
    ("field", "first", "last"),
    [
        ("resolved_ids", '["target-solved"]', "[]"),
        ("resolved_ids", "[]", '["target-solved"]'),
        ("unresolved_ids", "[]", "[]"),
        ("empty_patch_ids", "null", "[]"),
        ("error_ids", "[]", '["target-timeout"]'),
        ("submitted_instances", "0", "1"),
        ("completed_instances", "1", "0"),
    ],
)
def test_solve_rate_rejects_duplicate_fields(
    tmp_path: Path, field: str, first: str, last: str
) -> None:
    root = tmp_path / "collected"
    source = seed_run_tree(root, root, "target")
    doc = json.loads(source.read_text(encoding="utf-8"))
    doc.pop(field, None)
    # A different spelling can decode to the same member name.
    escaped = f"\\u{ord(field[0]):04x}{field[1:]}"
    source.write_text(
        json.dumps(doc)[:-1] + f', "{field}": {first}, "{escaped}": {last}}}',
        encoding="utf-8",
    )
    output = tmp_path / OUTPUT
    output.parent.mkdir()
    output.write_bytes(b"previous report\n")

    result = run_solve_rate(tmp_path, str(root))
    assert result.returncode == 1
    assert field in result.stderr and "duplicate field" in result.stderr
    assert source.name in result.stderr
    assert "Traceback" not in result.stderr
    assert output.read_bytes() == b"previous report\n"


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b'{"resolved_ids":', id="truncated"),
        pytest.param(b'{"resolved_ids":["\xff"]}', id="invalid-utf8"),
        pytest.param(b"[" * 20_000 + b"]" * 20_000, id="deep"),
        pytest.param(None, id="directory"),
    ],
)
def test_solve_rate_preserves_output_for_unreadable_report(
    tmp_path: Path, payload: bytes | None
) -> None:
    root = tmp_path / "collected"
    source = seed_run_tree(root, root, "target")
    # A stale file is irrelevant even when its JSON is incomplete.
    source.with_name("model.old-run.json").write_bytes(b"{")
    assert_target_cells(solve_rate_cells(tmp_path, str(root)))
    previous = (tmp_path / OUTPUT).read_bytes()

    if payload is None:
        source.unlink()
        source.mkdir()
    else:
        source.write_bytes(payload)

    result = run_solve_rate(tmp_path, str(root))
    assert result.returncode == 1
    assert "cannot read evaluation report" in result.stderr
    assert str(source) in result.stderr
    assert "Traceback" not in result.stderr
    assert (tmp_path / OUTPUT).read_bytes() == previous


def test_solve_rate_ignores_duplicate_names_in_metadata(tmp_path: Path) -> None:
    root = tmp_path / "collected"
    source = seed_run_tree(root, root, "target")
    report = source.read_text(encoding="utf-8")
    source.write_text(
        report[:-1] + ', "meta": {"resolved_ids": null, "resolved_ids": []}}',
        encoding="utf-8",
    )
    result = run_solve_rate(tmp_path, str(root))
    assert result.returncode == 0, result.stderr
    cells = json.loads((tmp_path / OUTPUT).read_text())["per_repeat_arm"]
    assert cells["repeat1-arma"]["solve_rate_pct"] == 50.0


@pytest.mark.parametrize("errors", [[], ["target-solved"]], ids=["missing", "error"])
def test_contradictory_regrade_preserves_incomplete_report(
    tmp_path: Path, errors: list[str]
) -> None:
    root = tmp_path / "collected"
    source = seed_run_tree(root, root, "target")
    verdict = {"resolved_ids": [], "submitted_instances": 1, "error_ids": errors}
    write_json(source, verdict)
    cell = solve_rate_cells(tmp_path, str(root))["repeat1-arma"]
    assert cell["unscored_ids"] == ["target-solved"]
    assert cell["unresolved_ids"] == ["target-timeout"]
    assert cell["solve_rate_pct"] is None

    previous = (tmp_path / OUTPUT).read_bytes()
    write_json(
        source,
        {"resolved_ids": ["target-solved"], "empty_patch_ids": ["target-solved"]},
    )
    result = run_solve_rate(tmp_path, str(root))
    assert result.returncode == 1
    assert "conflicting resolved_ids and empty_patch_ids" in result.stderr
    assert (tmp_path / OUTPUT).read_bytes() == previous

    # A clean regrade can explicitly mark the submitted patch unresolved.
    write_json(
        source, {**verdict, "error_ids": [], "unresolved_ids": ["target-solved"]}
    )
    restored = solve_rate_cells(tmp_path, str(root))["repeat1-arma"]
    assert restored["unscored_ids"] == []
    assert restored["solve_rate_pct"] == 0.0


@pytest.mark.parametrize(
    "counts",
    [{"submitted_instances": 1, "completed_instances": 1}, {}],
    ids=["recorded", "omitted"],
)
def test_solve_rate_accepts_an_explicit_empty_verdict_list(
    tmp_path: Path, counts: dict[str, int]
) -> None:
    evals = tmp_path / "collected"
    source = seed_run_tree(evals, evals, "target")
    write_json(
        source,
        {
            **counts,
            "resolved_ids": [],
            "unresolved_ids": ["target-solved"],
            "empty_patch_ids": ["target-timeout"],
            "error_ids": [],
        },
    )

    scored = solve_rate_cells(tmp_path, str(evals))["repeat1-arma"]
    assert scored["selected"] == 2
    assert scored["resolved"] == 0
    assert scored["unresolved_ids"] == ["target-solved", "target-timeout"]
    assert scored["empty_patch_ids"] == ["target-timeout"]
    assert scored["error_ids"] == []
    assert scored["evaluation_complete"] is True
    assert scored["solve_rate_pct"] == 0.0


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
