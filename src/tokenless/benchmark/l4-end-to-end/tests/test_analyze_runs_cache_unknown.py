# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "assets/scripts/analyze_runs.py"
ABSENT = object()


def _write_run(
    root: Path,
    *,
    cache_value: Any,
    host_dir: str = "host1",
    disagreeing_instance: bool = False,
    omit_totals_instances: bool = False,
) -> Path:
    base = root / host_dir / "out" / "repeat-1"
    arm_dir = base / "arm-a"
    results_dir = arm_dir / "run" / "results"
    results_dir.mkdir(parents=True, exist_ok=True)

    instance_names = ["good", "bad"] if disagreeing_instance else ["good"]
    (base / "sweep-summary.txt").write_text(
        "\n".join(
            [
                f"[sweep] sweep repeat=1 arms=a instances={len(instance_names)}",
                "[sweep] --- arm a ---",
                "[sweep] runner rc=0",
                "[sweep] all arms produced evidence-backed results",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    input_tokens = (
        100 - cache_value
        if isinstance(cache_value, int)
        and not isinstance(cache_value, bool)
        and 0 <= cache_value <= 100
        else 100
    )
    good_usage: dict[str, Any] = {
        "requests": 2,
        "prompt_tokens": 100,
        "input_tokens": input_tokens,
        "output_tokens": 20,
    }
    if cache_value is not ABSENT:
        good_usage["cache_read_tokens"] = cache_value

    instances_usage: dict[str, Any] = {"good": good_usage}
    totals_block: dict[str, Any] = {
        "requests": 2,
        "prompt_tokens": 100,
        "input_tokens": input_tokens,
        "output_tokens": 20,
    }
    if not omit_totals_instances:
        totals_block["instances"] = len(instance_names)
    if cache_value is not ABSENT:
        totals_block["cache_read_tokens"] = cache_value

    if disagreeing_instance:
        instances_usage["bad"] = {
            "requests": 1,
            "prompt_tokens": 50,
            "input_tokens": 40,
            "cache_read_tokens": 10,
            "output_tokens": 5,
        }
        totals_block["instances_with_disagreeing_aggregate"] = ["bad"]

    report_path = arm_dir / "report.json"
    report_path.write_text(
        json.dumps({"totals": totals_block, "instances": instances_usage}),
        encoding="utf-8",
    )

    for iid in instance_names:
        (results_dir / f"{iid}.json").write_text(
            json.dumps(
                {
                    "instance_id": iid,
                    "status": "completed",
                    "patch_produced": True,
                    "duration_seconds": 12.0,
                }
            ),
            encoding="utf-8",
        )
    (arm_dir / "run" / "run_metadata.json").write_text(
        json.dumps(
            {
                "started_at": "2026-12-28T00:00:00Z",
                "ended_at": "2026-12-28T00:01:00Z",
            }
        ),
        encoding="utf-8",
    )
    return report_path


def _run_analyze(runs: Path, out_path: Path) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--runs", str(runs), "-o", str(out_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    return proc, json.loads(out_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "cache_value",
    [ABSENT, None, "missing", True, -1, 1.5],
    ids=["absent", "null", "string", "bool", "negative", "float"],
)
def test_incomplete_cache_read_tokens_stays_unknown_and_withholds_both_shares(
    tmp_path: Path, cache_value: Any
) -> None:
    runs = tmp_path / "runs"
    report_path = _write_run(runs, cache_value=cache_value)
    raw_report = json.loads(report_path.read_text(encoding="utf-8"))
    if cache_value is ABSENT:
        assert "cache_read_tokens" not in raw_report["totals"]
        assert "cache_read_tokens" not in raw_report["instances"]["good"]
    else:
        assert "cache_read_tokens" in raw_report["totals"]
        assert raw_report["totals"]["cache_read_tokens"] is cache_value or (
            raw_report["totals"]["cache_read_tokens"] == cache_value
        )

    out_path = tmp_path / "out.json"
    proc, data = _run_analyze(runs, out_path)
    arm = data["totals_by_arm"]["a"]

    assert arm["instances"] == 1
    assert arm["requests"] == 2
    assert arm["prompt_tokens"] == 100
    assert arm["input_tokens"] == 100
    assert arm["output_tokens"] == 20
    assert arm["cache_read_tokens"] is None
    assert arm["cache_read_share"] is None
    assert arm["fresh_input_share"] is None
    assert "cache_read_tokens" in proc.stderr


def test_measured_zero_cache_read_tokens_remains_zero_not_null(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _write_run(runs, cache_value=0)
    _, data = _run_analyze(runs, tmp_path / "out.json")
    arm = data["totals_by_arm"]["a"]

    assert arm["cache_read_tokens"] == 0
    assert arm["cache_read_share"] == 0.0
    assert arm["fresh_input_share"] == 1.0


@pytest.mark.parametrize(
    "host_values",
    [(None, 25), (25, None)],
    ids=["null-then-valid", "valid-then-null"],
)
def test_unknown_cache_read_tokens_is_sticky_across_hosts(
    tmp_path: Path, host_values: tuple[Any, Any]
) -> None:
    runs = tmp_path / "runs"
    _write_run(runs, cache_value=host_values[0], host_dir="host1")
    _write_run(runs, cache_value=host_values[1], host_dir="host2")

    proc, data = _run_analyze(runs, tmp_path / "out.json")
    arm = data["totals_by_arm"]["a"]

    assert arm["instances"] == 2
    assert arm["prompt_tokens"] == 200
    assert arm["input_tokens"] == 175
    assert arm["cache_read_tokens"] is None
    assert arm["cache_read_share"] is None
    assert arm["fresh_input_share"] is None
    assert "incomplete usage metric 'cache_read_tokens'" in proc.stderr


@pytest.mark.parametrize("cache_value", [ABSENT, None], ids=["absent", "null"])
def test_retained_recompute_branch_handles_incomplete_cache_without_crashing(
    tmp_path: Path, cache_value: Any
) -> None:
    runs = tmp_path / "runs"
    _write_run(runs, cache_value=cache_value, disagreeing_instance=True)

    _, data = _run_analyze(runs, tmp_path / "out.json")
    arm = data["totals_by_arm"]["a"]

    assert arm["excluded_billing_instances"] == 1
    assert arm["instances"] == 1
    assert arm["prompt_tokens"] == 100
    assert arm["input_tokens"] == 100
    assert arm["cache_read_tokens"] is None
    assert arm["cache_read_share"] is None
    assert arm["fresh_input_share"] is None


def test_omitted_totals_instances_falls_back_to_instance_map_length(
    tmp_path: Path,
) -> None:
    runs = tmp_path / "runs"
    _write_run(runs, cache_value=10, omit_totals_instances=True)

    _, data = _run_analyze(runs, tmp_path / "out.json")
    arm = data["totals_by_arm"]["a"]

    assert arm["instances"] == 1
    assert arm["cache_read_tokens"] == 10
    assert arm["cache_read_share"] == 0.1
    assert arm["fresh_input_share"] == 0.9


def test_unknown_input_tokens_also_withholds_both_cache_shares(
    tmp_path: Path,
) -> None:
    runs = tmp_path / "runs"
    report_path = _write_run(runs, cache_value=20)
    raw = json.loads(report_path.read_text(encoding="utf-8"))
    raw["totals"]["input_tokens"] = None
    raw["instances"]["good"]["input_tokens"] = None
    report_path.write_text(json.dumps(raw), encoding="utf-8")

    proc, data = _run_analyze(runs, tmp_path / "out.json")
    arm = data["totals_by_arm"]["a"]

    assert arm["prompt_tokens"] == 100
    assert arm["input_tokens"] is None
    assert arm["cache_read_tokens"] == 20
    assert arm["fresh_input_share"] is None
    assert arm["cache_read_share"] is None
    assert "incomplete usage metric 'input_tokens'" in proc.stderr


@pytest.mark.parametrize("prompt_value", [ABSENT, None], ids=["absent", "null"])
def test_unknown_prompt_tokens_also_withholds_both_cache_shares(
    tmp_path: Path, prompt_value: Any
) -> None:
    runs = tmp_path / "runs"
    report_path = _write_run(runs, cache_value=20)
    raw = json.loads(report_path.read_text(encoding="utf-8"))
    if prompt_value is ABSENT:
        raw["totals"].pop("prompt_tokens", None)
        raw["instances"]["good"].pop("prompt_tokens", None)
    else:
        raw["totals"]["prompt_tokens"] = None
        raw["instances"]["good"]["prompt_tokens"] = None
    report_path.write_text(json.dumps(raw), encoding="utf-8")

    proc, data = _run_analyze(runs, tmp_path / "out.json")
    arm = data["totals_by_arm"]["a"]

    assert arm["requests"] == 2
    assert arm["output_tokens"] == 20
    assert arm["prompt_tokens"] is None
    assert arm["input_tokens"] == 80
    assert arm["cache_read_tokens"] == 20
    assert arm["fresh_input_share"] is None
    assert arm["cache_read_share"] is None
    assert "incomplete usage metric 'prompt_tokens'" in proc.stderr


@pytest.mark.parametrize(
    "disagreeing_instance",
    [False, True],
    ids=["standard", "retained-recompute"],
)
def test_sparse_report_preserves_non_cache_zero_totals_while_cache_shares_stay_unknown(
    tmp_path: Path, disagreeing_instance: bool
) -> None:
    runs = tmp_path / "runs"
    report_path = _write_run(
        runs, cache_value=ABSENT, disagreeing_instance=disagreeing_instance
    )
    raw = json.loads(report_path.read_text(encoding="utf-8"))
    for key in ("requests", "output_tokens"):
        raw["totals"].pop(key, None)
        raw["instances"]["good"].pop(key, None)
    report_path.write_text(json.dumps(raw), encoding="utf-8")

    proc, data = _run_analyze(runs, tmp_path / "out.json")
    arm = data["totals_by_arm"]["a"]

    assert arm["instances"] == 1
    assert arm["requests"] == 0
    assert arm["output_tokens"] == 0
    assert arm["prompt_tokens"] == 100
    assert arm["input_tokens"] == 100
    assert arm["cache_read_tokens"] is None
    assert arm["cache_read_share"] is None
    assert arm["fresh_input_share"] is None
    assert "cache_read_tokens" in proc.stderr
    assert "'requests'" not in proc.stderr
    assert "'output_tokens'" not in proc.stderr


def test_sparse_host_plus_populated_host_sums_non_cache_totals_and_withholds_cache_shares(
    tmp_path: Path,
) -> None:
    runs = tmp_path / "runs"
    sparse_report = _write_run(runs, cache_value=ABSENT, host_dir="host1")
    raw = json.loads(sparse_report.read_text(encoding="utf-8"))
    for key in ("requests", "output_tokens"):
        raw["totals"].pop(key, None)
        raw["instances"]["good"].pop(key, None)
    sparse_report.write_text(json.dumps(raw), encoding="utf-8")

    _write_run(runs, cache_value=10, host_dir="host2")

    proc, data = _run_analyze(runs, tmp_path / "out.json")
    arm = data["totals_by_arm"]["a"]

    assert arm["instances"] == 2
    assert arm["requests"] == 2
    assert arm["output_tokens"] == 20
    assert arm["prompt_tokens"] == 200
    assert arm["input_tokens"] == 190
    assert arm["cache_read_tokens"] is None
    assert arm["cache_read_share"] is None
    assert arm["fresh_input_share"] is None
    assert "cache_read_tokens" in proc.stderr
    assert "'requests'" not in proc.stderr
    assert "'output_tokens'" not in proc.stderr
