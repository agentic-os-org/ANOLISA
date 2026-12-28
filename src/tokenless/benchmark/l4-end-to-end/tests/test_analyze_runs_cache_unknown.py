import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "assets" / "scripts" / "analyze_runs.py"


def _write_run(tmp_path: Path, cache_value) -> Path:
    runs = tmp_path / "runs"
    repeat = runs / "host1" / "out" / "repeat-1"
    repeat.mkdir(parents=True)
    (repeat / "sweep-summary.txt").write_text(
        "[sweep] sweep repeat=1 arms=a instances=1\n"
        "[sweep] --- arm a ---\n"
        "[sweep] runner rc=0\n"
        "[sweep] all arms produced evidence-backed results\n",
        encoding="utf-8",
    )
    arm = repeat / "arm-a"
    run = arm / "run"
    (run / "results").mkdir(parents=True)
    usage = {
        "requests": 1,
        "prompt_tokens": 100,
        "input_tokens": 100,
        "output_tokens": 10,
    }
    if cache_value is not None:
        usage["cache_read_tokens"] = cache_value
    report = {
        "totals": {
            "instances": 1,
            "requests": 1,
            "prompt_tokens": 100,
            "input_tokens": 100,
            "output_tokens": 10,
        },
        "instances": {"good": dict(usage)},
    }
    if cache_value is not None:
        report["totals"]["cache_read_tokens"] = cache_value
    (arm / "report.json").write_text(json.dumps(report), encoding="utf-8")
    (run / "results" / "good.json").write_text(
        json.dumps({"instance_id": "good", "success": True, "patch_produced": True}),
        encoding="utf-8",
    )
    (run / "run_metadata.json").write_text(
        '{"started_at":"2026-01-01T00:00:00Z","ended_at":"2026-01-01T00:01:00Z"}',
        encoding="utf-8",
    )
    return runs


@pytest.mark.parametrize("cache_value", [None, "missing"], ids=["null", "missing"])
def test_missing_or_null_cache_read_tokens_is_unknown(tmp_path: Path, cache_value) -> None:
    runs = _write_run(tmp_path, cache_value)
    output = tmp_path / "analysis.json"
    configs = SCRIPT.parent.parent / "configs"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--runs",
            str(runs),
            "--configs-dir",
            str(configs),
            "--out",
            str(output),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    measured = json.loads(output.read_text(encoding="utf-8"))["totals_by_arm"]["a"]
    assert measured["cache_read_tokens"] is None
    assert measured["cache_read_share"] is None
    assert measured["prompt_tokens"] == 100
    assert measured["fresh_input_share"] == 1.0
