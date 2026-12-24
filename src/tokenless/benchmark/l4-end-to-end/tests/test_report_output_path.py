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
            '{"instance_ids":["case"]}', encoding="utf-8"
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


def _seed_two_arm_host(
    runs: Path,
    host: str,
    *,
    refuse_b: bool,
    drop_b_report: bool,
) -> None:
    repeat = runs / host / "out" / "repeat-1"
    for arm, tokens in (("a", 100), ("b", 60)):
        run = repeat / f"arm-{arm}" / "run"
        (run / "results").mkdir(parents=True)
        (run / "results" / "case.json").write_text(
            json.dumps(
                {
                    "instance_id": "case",
                    "success": True,
                    "patch_produced": True,
                    "openclaw_returncode": 0,
                    "duration_seconds": 12.0 if arm == "b" else 20.0,
                }
            ),
            encoding="utf-8",
        )
        (run / "run_metadata.json").write_text(
            json.dumps(
                {
                    "instance_ids": ["case"],
                    "started_at": "2026-12-01T00:00:00Z",
                    "ended_at": "2026-12-01T00:01:00Z",
                }
            ),
            encoding="utf-8",
        )
        if arm == "a" or not drop_b_report:
            (run.parent / "report.json").write_text(
                json.dumps(
                    {
                        "totals": {
                            "instances": 1,
                            "requests": 2,
                            "prompt_tokens": tokens,
                            "input_tokens": tokens // 2,
                            "cache_read_tokens": tokens // 2,
                            "output_tokens": 10,
                        },
                        "instances": {
                            "case": {
                                "requests": 2,
                                "prompt_tokens": tokens,
                                "input_tokens": tokens // 2,
                                "cache_read_tokens": tokens // 2,
                                "output_tokens": 10,
                                "aggregate_agrees": True,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
    if refuse_b:
        summary = (
            "[sweep] sweep repeat=1 arms=a,b instances=1\n"
            "[sweep] --- arm a  config=arm-a-baseline.json flags=none port=none\n"
            "[sweep] runner rc=0\n"
            "[sweep] --- arm b  config=arm-b-tokenless.json flags=--tokenless port=none\n"
            "[sweep] token-report refused arm b; see arm-b/report.json\n"
            "[sweep] arms whose evidence did not hold: b\n"
        )
    else:
        summary = (
            "[sweep] sweep repeat=1 arms=a,b instances=1\n"
            "[sweep] --- arm a  config=arm-a-baseline.json flags=none port=none\n"
            "[sweep] runner rc=0\n"
            "[sweep] --- arm b  config=arm-b-tokenless.json flags=--tokenless port=none\n"
            "[sweep] runner rc=0\n"
            "[sweep] all arms produced evidence-backed results\n"
        )
    (repeat / "sweep-summary.txt").write_text(summary, encoding="utf-8")


def test_analyze_runs_handles_refused_arm_without_report_json(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _seed_two_arm_host(runs, "host1", refuse_b=True, drop_b_report=True)
    out = tmp_path / "out.json"
    result = subprocess.run(
        [
            sys.executable,
            str(ASSETS / "scripts" / "analyze_runs.py"),
            "--runs",
            str(runs),
            "--configs-dir",
            str(ASSETS / "configs"),
            "--out",
            str(out),
        ],
        capture_output=True,
        check=False,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["guard_clean_map"] == {"host1": {"a": 1, "b": 0}}
    assert doc["paired_prompt_tokens"]["guard_clean_pool"]["b"]["n"] == 0
    assert doc["paired_prompt_tokens"]["salvage_all_hosts_pool"]["b"]["n"] == 0
    assert doc["totals_by_arm"]["b"]["instances"] == 0
    assert doc["totals_by_arm"]["b"]["prompt_tokens"] == 0
    assert doc["totals_by_arm"]["b"]["median_duration_seconds"] == 12.0
    assert doc["agent_self_report_only_not_solve_rate"]["b"]["instances"] == 1

    # Adding a second clean host still pairs and pools the clean host while keeping
    # host1 excluded.
    _seed_two_arm_host(runs, "host2", refuse_b=False, drop_b_report=False)
    result2 = subprocess.run(
        [
            sys.executable,
            str(ASSETS / "scripts" / "analyze_runs.py"),
            "--runs",
            str(runs),
            "--configs-dir",
            str(ASSETS / "configs"),
            "--out",
            str(out),
        ],
        capture_output=True,
        check=False,
        text=True,
        timeout=15,
    )
    assert result2.returncode == 0, result2.stdout + result2.stderr
    doc2 = json.loads(out.read_text(encoding="utf-8"))
    assert doc2["guard_clean_map"]["host1"] == {"a": 1, "b": 0}
    assert doc2["guard_clean_map"]["host2"] == {"a": 1, "b": 1}
    assert doc2["paired_prompt_tokens"]["guard_clean_pool"]["b"]["n"] == 1
    assert doc2["paired_prompt_tokens"]["salvage_all_hosts_pool"]["b"]["n"] == 1
    assert doc2["totals_by_arm"]["b"]["instances"] == 1
    assert doc2["totals_by_arm"]["b"]["prompt_tokens"] == 60


def test_analyze_runs_rejects_clean_arm_missing_report_json(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _seed_two_arm_host(runs, "host1", refuse_b=False, drop_b_report=True)
    out = tmp_path / "out.json"
    result = subprocess.run(
        [
            sys.executable,
            str(ASSETS / "scripts" / "analyze_runs.py"),
            "--runs",
            str(runs),
            "--configs-dir",
            str(ASSETS / "configs"),
            "--out",
            str(out),
        ],
        capture_output=True,
        check=False,
        text=True,
        timeout=15,
    )
    assert result.returncode == 1
    assert "missing report.json" in result.stderr
    assert "Traceback" not in result.stderr
    assert not out.exists()
