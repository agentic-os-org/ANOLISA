# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).parents[1] / "assets" / "scripts" / "analyze_reproducibility.py"


def _obs(
    tok: int = 100, req: int = 2, dur: float = 10.0, ok: bool = True, agrees: bool = True
) -> dict[str, Any]:
    return {"tok": tok, "req": req, "dur": dur, "ok": ok, "agrees": agrees}


def _cell(runs: Path, host: str, rep: int, rows: dict[str, dict[str, Any]]) -> None:
    rep_dir = runs / host / "out" / f"repeat-{rep}"
    arm_dir = rep_dir / "arm-a"
    res_dir = arm_dir / "run" / "results"
    res_dir.mkdir(parents=True, exist_ok=True)
    (rep_dir / "sweep-summary.txt").write_text(
        f"[sweep] sweep repeat={rep} arms=a instances={len(rows)}\n"
        "[sweep] all arms produced evidence-backed results\n"
    )
    (arm_dir / "report.json").write_text(json.dumps({
        "instances": {
            k: {"prompt_tokens": v["tok"], "requests": v["req"], "aggregate_agrees": v["agrees"]}
            for k, v in rows.items()
        }
    }))
    for k, v in rows.items():
        (res_dir / f"{k}.json").write_text(json.dumps({
            "instance_id": k, "success": True, "patch_produced": v["ok"], "duration_seconds": v["dur"],
        }))


def _run(runs: Path, repeats: str, out: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--runs", str(runs), "--repeats", repeats, "-o", str(out)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(out.read_text())["by_arm"]["a"]


def test_retains_valid_observations_when_one_repeat_excludes_instance(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _cell(runs, "host1-a", 1, {"stable": _obs(), "flipped": _obs(200, 4, 20.0), "single": _obs(300)})
    _cell(runs, "host1-a", 2, {
        "stable": _obs(),
        "flipped": _obs(200, 4, 20.0, ok=False),
        "single": _obs(350, agrees=False),
    })
    _cell(runs, "host1-a", 3, {
        "stable": _obs(),
        "flipped": _obs(999_999, 999, 9999.0, ok=False, agrees=False),
        "single": _obs(400, agrees=False),
    })
    arm = _run(runs, "1,2,3", tmp_path / "repro.json")
    assert (arm["instances_compared"], arm["verdict_flips"], arm["instances_bit_identical_prompt_tokens"]) == (2, 1, 2)
    assert arm["prompt_tokens_cv_pct"] == {"median": 0.0, "max": 0.0}
    assert arm["requests_cv_pct"] == {"median": 0.0, "max": 0.0}
    assert arm["wall_clock_cv_pct"] == {"median": 0.0, "max": 0.0}


def test_partial_repeat_cv_ignores_excluded_repeat_outliers(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    # Valid {100, 300} -> mean=200, pstdev=100, CV=50.0%; repeat 3 outlier is excluded.
    _cell(runs, "host1-a", 1, {"c": _obs(100, 2, 10.0)})
    _cell(runs, "host1-a", 2, {"c": _obs(300, 6, 30.0)})
    _cell(runs, "host1-a", 3, {"c": _obs(10_000, 500, 5000.0, ok=False, agrees=False)})
    arm = _run(runs, "1,2,3", tmp_path / "repro.json")
    assert (arm["instances_compared"], arm["verdict_flips"], arm["instances_bit_identical_prompt_tokens"]) == (1, 0, 0)
    assert arm["prompt_tokens_cv_pct"] == {"median": 50.0, "max": 50.0}
    assert arm["requests_cv_pct"] == {"median": 50.0, "max": 50.0}
    assert arm["wall_clock_cv_pct"] == {"median": 50.0, "max": 50.0}


def test_disjoint_singletons_remain_excluded(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    for rep in (1, 2, 3):
        _cell(runs, "host1-a", rep, {f"only_{rep}": _obs(100 * rep)})
    assert _run(runs, "1,2,3", tmp_path / "repro.json") == {"instances_compared": 0}


def test_missing_middle_repeat_entry_still_compares_valid_repeats(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _cell(runs, "host1-a", 1, {"gap": _obs(120, 3, 12.0, ok=True)})
    _cell(runs, "host1-a", 2, {"other": _obs(80)})
    _cell(runs, "host1-a", 3, {"gap": _obs(120, 3, 12.0, ok=False)})
    arm = _run(runs, "1,2,3", tmp_path / "repro.json")
    assert (arm["instances_compared"], arm["verdict_flips"], arm["instances_bit_identical_prompt_tokens"]) == (1, 1, 1)


def test_single_repeat_per_host_never_merges_across_hosts(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _cell(runs, "host1-a", 1, {"shared": _obs(100, ok=True)})
    _cell(runs, "host2-a", 2, {"shared": _obs(200, ok=False)})
    assert _run(runs, "1,2", tmp_path / "repro.json") == {"instances_compared": 0}
