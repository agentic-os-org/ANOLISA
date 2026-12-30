# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

"""Exercise output paths through the three L4 report commands."""

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ASSETS = Path(__file__).resolve().parents[1] / "assets"


@pytest.fixture
def report_inputs(tmp_path: Path) -> tuple[Path, Path]:
    runs, evals = tmp_path / "runs", tmp_path / "evaluations"
    repeat = runs / "host1" / "out" / "repeat-1"
    run = repeat / "arm-a" / "run"
    (run / "results").mkdir(parents=True)
    (repeat / "sweep-summary.txt").write_text(
        "[sweep] sweep repeat=1 arms=a instances=1\n"
        "[sweep] all arms produced evidence-backed results\n",
        encoding="utf-8",
    )
    (run / "results" / "case.json").write_text(
        '{"instance_id":"case","success":true,"patch_produced":true}',
        encoding="utf-8",
    )
    (run.parent / "report.json").write_text(
        '{"instances":{"case":{"prompt_tokens":12,"requests":1}}}', encoding="utf-8"
    )
    (run / "run_metadata.json").write_text(
        json.dumps(
            {
                "instance_ids": ["case"],
                "started_at": "2025-01-01T23:59:00Z",
                "ended_at": "2025-01-02T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    predictions = b"{}"
    (run / "preds.json").write_bytes(predictions)
    evaluation = evals / "host1" / "repeat-1-arm-a"
    (evaluation / "evaluate").mkdir(parents=True)
    (evaluation / ".eval-complete").write_text(
        f"{hashlib.sha256(predictions).hexdigest()} run-1\n", encoding="utf-8"
    )
    (evaluation / "evaluate" / "model.run-1.json").write_text(
        '{"submitted_instances":1,"resolved_ids":["case"]}', encoding="utf-8"
    )
    return runs, evals


@pytest.mark.parametrize("script", ("analyze_runs", "analyze_reproducibility", "analyze_solve_rate"))
def test_report_accepts_filename_without_parent(
    tmp_path: Path, report_inputs: tuple[Path, Path], script: str
) -> None:
    runs, evals = report_inputs
    command = [sys.executable, str(ASSETS / "scripts" / f"{script}.py"), "--runs", str(runs)]
    if script == "analyze_runs":
        command.extend(("--configs-dir", str(ASSETS / "configs")))
    elif script == "analyze_reproducibility":
        command.extend(("--repeats", "1"))
    else:
        command.extend(("--evals", str(evals)))

    def read_report(output: str) -> dict:
        result = subprocess.run(
            [*command, "--out", output], cwd=tmp_path, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads((tmp_path / output).read_text(encoding="utf-8"))

    nested = read_report("reports/summary.json")
    assert read_report("summary.json") == nested


@pytest.mark.parametrize("script", ("analyze_runs", "analyze_reproducibility", "analyze_solve_rate"))
def test_report_requires_unambiguous_fleet_slots(
    tmp_path: Path, report_inputs: tuple[Path, Path], script: str
) -> None:
    runs, evals = report_inputs
    first = (runs / "host1").rename(runs / "host1-east")
    shutil.move(str(evals / "host1"), first / "eval")
    report = tmp_path / "report.json"
    command = [
        sys.executable, str(ASSETS / "scripts" / f"{script}.py"),
        "--runs", str(runs), "--out", str(report),
    ]
    if script == "analyze_solve_rate":
        command.extend(("--evals", str(runs)))
    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    original = report.read_bytes()

    (runs / "host1-notes.txt").touch()
    (runs / "host-archive").mkdir()
    notes = runs / "host-notes/out/repeat-1"
    notes.mkdir(parents=True)
    (notes / "arm-notes.txt").touch()
    (runs / "host2backup").mkdir()
    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert report.read_bytes() == original

    if script != "analyze_solve_rate":
        legacy = shutil.copytree(first, runs / "hostlegacy-[x]")
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        assert result.returncode != 0
        assert legacy.name in result.stderr and "host<N>" in result.stderr
        assert report.read_bytes() == original
        shutil.rmtree(legacy)

        first.rename(runs / "offline")
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        assert result.returncode != 0
        assert "no numbered host<N>" in result.stderr
        assert "found: host-archive, host-notes, host2backup" in result.stderr
        assert report.read_bytes() == original
        (runs / "offline").rename(first)

    shutil.copytree(first, runs / "host1-west")
    result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=15)
    assert result.returncode != 0
    assert "host1-east" in result.stderr and "host1-west" in result.stderr
    assert "Traceback" not in result.stderr
    assert report.read_bytes() == original

    if script == "analyze_solve_rate":
        # A second machine with only a selection still contributes a denominator.
        second = runs / "host1-west"
        shutil.rmtree(second / "eval")
        (second / "out/repeat-1/arm-a/selection.json").write_text(
            '{"instance_ids":["case-west"]}', encoding="utf-8"
        )
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        assert result.returncode != 0
        assert "host1-east" in result.stderr and "host1-west" in result.stderr
        assert report.read_bytes() == original

        second.rename(runs / "host10-west")
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        assert result.returncode == 0, result.stdout + result.stderr
        cells = json.loads(report.read_bytes())["per_repeat_arm"]["repeat1-arma"]
        assert cells["hosts_attempted"] == 2 and cells["selected"] == 2
        assert cells["unscored_ids"] == ["case-west"]


@pytest.mark.parametrize("script", ("analyze_runs", "analyze_reproducibility"))
def test_one_comparison_per_task_across_shards(tmp_path, report_inputs, script):
    runs, _ = report_inputs
    first = runs / "host1/out/repeat-1"
    report = tmp_path / "report.json"
    command = [
        sys.executable, str(ASSETS / "scripts" / f"{script}.py"),
        "--runs", str(runs), "--out", str(report),
    ]
    if script == "analyze_runs":
        shutil.copytree(first / "arm-a", first / "arm-b")
        (first / "sweep-summary.txt").write_text(
            "[sweep] sweep repeat=1 arms=a,b instances=1\n"
            "[sweep] all arms produced evidence-backed results\n",
            encoding="utf-8",
        )
    else:
        command.extend(("--repeats", "1,2"))
        second = shutil.copytree(first, first.parent / "repeat-2")
        (second / "sweep-summary.txt").write_text(
            "[sweep] sweep repeat=2 arms=a instances=1\n"
            "[sweep] all arms produced evidence-backed results\n",
            encoding="utf-8",
        )

    def compare():
        return subprocess.run(command, capture_output=True, text=True, timeout=15, check=False)

    single = compare()
    assert single.returncode == 0, single.stderr
    original = report.read_bytes()
    other = shutil.copytree(runs / "host1", runs / "host2-west")
    conflict = compare()
    assert conflict.returncode != 0
    assert all(name in conflict.stderr for name in ("case", "host1", "host2-west"))
    assert "Traceback" not in conflict.stderr
    assert report.read_bytes() == original

    # One disputed observation leaves the second shard without a complete comparison.
    cell = "repeat-1/arm-b" if script == "analyze_runs" else "repeat-2/arm-a"
    (other / "out" / cell / "report.json").write_text(
        '{"instances":{"case":{"prompt_tokens":12,"requests":1,"aggregate_agrees":false}}}',
        encoding="utf-8",
    )
    recovered = compare()
    assert recovered.returncode == 0, recovered.stderr
    doc = json.loads(report.read_bytes())
    if script == "analyze_runs":
        assert doc["paired_prompt_tokens"]["guard_clean_pool"]["b"]["n"] == 1
    else:
        assert doc["by_arm"]["a"]["instances_compared"] == 1


@pytest.mark.parametrize(
    ("end_a", "end_b", "durations", "expected_range", "expected_gap", "contiguous"),
    [
        ("11:59:00", "12:03:00", (None, 1.0), [1.0, 1.0], None, None),
        ("11:59:59.900000", "12:03:00", (None, 1.0), [1.0, 1.0], None, None),
        ("12:01:00", "12:01:00", (1.0, None), [1.0, 1.0], None, None),
        ("11:59:00", "12:01:00", (None, None), None, None, None),
        ("12:00:00", "12:03:00", (0.0, 1.0), [0.0, 1.0], 120, True),
        ("12:01:00", "12:03:00", (1.0, 1.0), [1.0, 1.0], 60, True),
    ],
)
def test_run_timing_ignores_reversed_intervals(
    tmp_path: Path,
    report_inputs: tuple[Path, Path],
    end_a: str,
    end_b: str,
    durations: tuple[float | None, float | None],
    expected_range: list[float] | None,
    expected_gap: int | None,
    contiguous: bool | None,
) -> None:
    runs, _ = report_inputs
    repeat = runs / "host1" / "out" / "repeat-1"
    shutil.copytree(repeat / "arm-a", repeat / "arm-b")
    (repeat / "sweep-summary.txt").write_text(
        "[sweep] sweep repeat=1 arms=a,b instances=1\n"
        "[sweep] all arms produced evidence-backed results\n",
        encoding="utf-8",
    )
    for arm, start, end in (
        ("a", "2026-12-01T12:00:00Z", f"2026-12-01T{end_a}Z"),
        ("b", "2026-12-01T12:02:00Z", f"2026-12-01T{end_b}Z"),
    ):
        metadata = repeat / f"arm-{arm}" / "run" / "run_metadata.json"
        metadata.write_text(
            json.dumps({"instance_ids": ["case"], "started_at": start, "ended_at": end}),
            encoding="utf-8",
        )
    report = tmp_path / "analysis.json"
    result = subprocess.run(
        [
            sys.executable,
            str(ASSETS / "scripts" / "analyze_runs.py"),
            "--runs", str(runs), "--out", str(report),
        ],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    doc = json.loads(report.read_bytes())
    integrity = doc["run_integrity"]
    host = integrity["by_host"]["host1"]
    assert host["arms"]["a"]["ended_at"] == f"2026-12-01T{end_a}Z"
    assert host["arms"]["a"]["duration_minutes"] == durations[0]
    assert host["arms"]["b"]["ended_at"] == f"2026-12-01T{end_b}Z"
    assert host["arms"]["b"]["duration_minutes"] == durations[1]
    assert host["inter_arm_gap_seconds"] == [expected_gap]
    assert host["max_gap_seconds"] == expected_gap
    assert host["contiguous"] is contiguous
    assert integrity["arm_duration_minutes_range"] == expected_range
    assert doc["paired_prompt_tokens"]["guard_clean_pool"]["b"]["n"] == 1


@pytest.mark.parametrize(("start_c", "known_gap", "contiguous"), [
    ("12:04:00", 60, None),
    ("12:02:59.900000", 0, False),
    ("12:33:01", 1801, False),
])
def test_run_timing_preserves_known_gaps(
    tmp_path: Path,
    report_inputs: tuple[Path, Path],
    start_c: str,
    known_gap: int,
    contiguous: bool | None,
) -> None:
    runs, _ = report_inputs
    repeat = runs / "host1" / "out" / "repeat-1"
    for arm in ("b", "c"):
        shutil.copytree(repeat / "arm-a", repeat / f"arm-{arm}")
    (repeat / "sweep-summary.txt").write_text(
        "[sweep] sweep repeat=1 arms=a,b,c instances=1\n"
        "[sweep] all arms produced evidence-backed results\n",
        encoding="utf-8",
    )
    for arm, start, end in (
        ("a", "12:00:00", "11:59:00"),
        ("b", "12:02:00", "12:03:00"),
        ("c", start_c, "12:34:00"),
    ):
        metadata = repeat / f"arm-{arm}" / "run" / "run_metadata.json"
        metadata.write_text(
            json.dumps({
                "instance_ids": ["case"],
                "started_at": f"2026-12-01T{start}Z",
                "ended_at": f"2026-12-01T{end}Z",
            }),
            encoding="utf-8",
        )
    report = tmp_path / "analysis.json"
    result = subprocess.run(
        [sys.executable, str(ASSETS / "scripts" / "analyze_runs.py"),
         "--runs", str(runs), "--out", str(report)],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    host = json.loads(report.read_bytes())["run_integrity"]["by_host"]["host1"]
    assert host["inter_arm_gap_seconds"] == [None, known_gap]
    assert host["max_gap_seconds"] is None
    assert host["contiguous"] is contiguous
