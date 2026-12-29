# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1] / "assets" / "scripts"


def _write_host(runs_root: Path, target_usage: dict) -> None:
    repeat = runs_root / "host1" / "out" / "repeat-1"
    repeat.mkdir(parents=True)
    (repeat / "sweep-summary.txt").write_text(
        "[sweep] sweep repeat=1 arms=a,b instances=1\n"
        "[sweep] --- arm a ---\n[sweep] runner rc=0\n"
        "[sweep] --- arm b ---\n[sweep] runner rc=0\n"
        "[sweep] all arms produced evidence-backed results\n",
        encoding="utf-8",
    )
    for arm in ("a", "b"):
        arm_root = repeat / f"arm-{arm}"
        (arm_root / "run" / "results").mkdir(parents=True)
        (arm_root / "run" / "results" / "good.json").write_text(
            json.dumps(
                {
                    "instance_id": "good",
                    "status": "completed",
                    "patch_produced": True,
                    "success": True,
                    "openclaw_returncode": 0,
                    "duration_seconds": 12.0,
                }
            ),
            encoding="utf-8",
        )
        (arm_root / "run" / "run_metadata.json").write_text(
            json.dumps(
                {
                    "started_at": "2026-12-28T00:00:00Z",
                    "ended_at": "2026-12-28T00:01:00Z",
                }
            ),
            encoding="utf-8",
        )
        instance = {
            "requests": 1,
            "prompt_tokens": 100,
            "input_tokens": 100,
            "cache_read_tokens": 0,
            "output_tokens": 10,
            "aggregate_agrees": True,
        }
        if arm == "b":
            for key, value in target_usage.items():
                if value is None:
                    instance.pop(key, None)
                else:
                    instance[key] = value
        (arm_root / "report.json").write_text(
            json.dumps(
                {
                    "instances": {"good": instance},
                    "totals": {
                        "instances": 1,
                        "requests": 1,
                        "prompt_tokens": 50,
                        "input_tokens": 50,
                        "cache_read_tokens": 0,
                        "output_tokens": 10,
                        "instances_with_disagreeing_aggregate": [],
                    },
                }
            ),
            encoding="utf-8",
        )


def _run_analyze(runs_root: Path, out_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "analyze_runs.py"),
            "--runs",
            str(runs_root),
            "-o",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "target_usage, expected_n, expected_prompt, expected_requests",
    [
        ({"prompt_tokens": None}, 0, None, None),
        ({"prompt_tokens": None, "requests": None}, 0, None, None),
        ({"prompt_tokens": 50, "requests": None}, 1, 0.5, None),
        ({"prompt_tokens": 50, "requests": 0}, 1, 0.5, 0.0),
        ({"prompt_tokens": 0, "requests": 1}, 1, 0.0, 1.0),
        ({"prompt_tokens": -5}, 0, None, None),
        ({"prompt_tokens": float("nan")}, 0, None, None),
        ({"prompt_tokens": float("inf")}, 0, None, None),
        ({"prompt_tokens": "50"}, 0, None, None),
        ({"prompt_tokens": True}, 0, None, None),
    ],
)
def test_unknown_target_usage_is_skipped_in_pairing(
    tmp_path: Path,
    target_usage: dict,
    expected_n: int,
    expected_prompt: float | None,
    expected_requests: float | None,
) -> None:
    runs = tmp_path / "runs"
    _write_host(runs, target_usage)
    out = tmp_path / "out.json"
    result = _run_analyze(runs, out)
    assert result.returncode == 0, result.stderr
    report = json.loads(out.read_text(encoding="utf-8"))
    paired = report["paired_prompt_tokens"]["guard_clean_pool"]["b"]
    assert paired["n"] == expected_n
    assert paired["prompt_token_ratio_median"] == expected_prompt
    assert paired["requests_ratio_median"] == expected_requests
    assert report["totals_by_arm"]["b"]["prompt_tokens"] == 50


def test_known_target_usage_still_pairs(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _write_host(runs, {"prompt_tokens": 50, "requests": 2})
    out = tmp_path / "out.json"
    result = _run_analyze(runs, out)
    assert result.returncode == 0, result.stderr
    paired = json.loads(out.read_text(encoding="utf-8"))["paired_prompt_tokens"][
        "guard_clean_pool"
    ]["b"]
    assert paired["n"] == 1
    assert paired["prompt_token_ratio_median"] == 0.5
    assert paired["requests_ratio_median"] == 2.0
