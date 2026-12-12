import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "assets/scripts/analyze_reproducibility.py"


def run_report(tmp_path, selection):
    (tmp_path / "runs/host1/out/repeat-1/arm-a").mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--runs", "runs", "--repeats", selection, "--out", "report.json"],
        cwd=tmp_path, capture_output=True, text=True, timeout=15,
    )


@pytest.mark.parametrize("selection", ["", "  ", "1,", "1,,2", "1,two,3", "two", "1_0", "１０", "+1", "-1"])
def test_malformed_selection_preserves_report(tmp_path, selection):
    report = tmp_path / "report.json"
    previous = b"previous report\r\n"
    report.write_bytes(previous)
    result = run_report(tmp_path, selection)
    assert result.returncode == 2
    position = 2 if "," in selection else 1
    assert f"error: --repeats item {position} must contain only ASCII decimal digits" in result.stderr
    assert "Traceback" not in result.stderr
    assert report.read_bytes() == previous


@pytest.mark.parametrize(
    "selection,expected",
    [("1", [1]), ("1, 2", [1, 2]), ("1, 10", [1, 10]), (" 1 ", [1]), ("1,1", [1, 1]), ("999999999", [999999999])],
)
def test_valid_repeat_indices(tmp_path, selection, expected):
    result = run_report(tmp_path, selection)
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / "report.json").read_text())["repeats_requested"] == expected


@pytest.mark.parametrize("selection,expected", [
    ("0000000001", [1]),
    ("1,1000000000", [1, 1000000000]),
    ("0" * 4301 + "1", [1]),
])
def test_existing_repeats(tmp_path, selection, expected):
    for repeat in expected:
        root = tmp_path / f"runs/host1/out/repeat-{repeat}"
        arm = root / "arm-a"
        (arm / "run/results").mkdir(parents=True)
        (root / "sweep-summary.txt").write_text(
            f"sweep repeat={repeat} arms=a n=1\nall arms produced evidence-backed results\n"
        )
        (arm / "report.json").write_text(json.dumps({"instances": {"x": {"prompt_tokens": 5}}}))
        (arm / "run/results/x.json").write_text(json.dumps({"instance_id": "x"}))
    result = run_report(tmp_path, selection)
    assert result.returncode == 0, result.stderr
    doc = json.loads((tmp_path / "report.json").read_text())
    assert doc["repeats_requested"] == doc["repeats_present_by_arm_host"]["a"]["host1"] == expected
    assert doc["by_arm"]["a"]["instances_compared"] == (1 if len(expected) > 1 else 0)


@pytest.mark.skipif(not hasattr(sys, "get_int_max_str_digits"), reason="no conversion limit")
@pytest.mark.parametrize("padding", ["", "0" * 100])
def test_conversion_limit_preserves_report(tmp_path, monkeypatch, padding):
    monkeypatch.setenv("PYTHONINTMAXSTRDIGITS", "640")
    report = tmp_path / "report.json"
    report.write_bytes(b"previous\r\n")
    result = run_report(tmp_path, "1," + padding + "9" * 641)
    assert result.returncode == 2
    assert "item 2 (641 digits) is too long" in result.stderr
    assert "9" * 641 not in result.stderr
    assert report.read_bytes() == b"previous\r\n"
