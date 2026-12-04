import json
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "assets/scripts/analyze_reproducibility.py"


def run_report(tmp_path, selection):
    (tmp_path / "runs/host1/out/repeat-1/arm-a").mkdir(parents=True)
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--runs", "runs", "--repeats", selection, "--out", "report.json"],
        cwd=tmp_path, capture_output=True, text=True, timeout=15,
    )


@pytest.mark.parametrize("selection", ["", "  ", "1,", "1,,2", "two"])
def test_malformed_selection_preserves_report(tmp_path, selection):
    report = tmp_path / "report.json"
    report.write_text("previous report\n")
    result = run_report(tmp_path, selection)
    assert result.returncode == 2
    assert "--repeats" in result.stderr and "Traceback" not in result.stderr
    assert report.read_text() == "previous report\n"


@pytest.mark.parametrize("selection,expected", [("1", [1]), ("1, 2", [1, 2])])
def test_valid_repeat_indices(tmp_path, selection, expected):
    result = run_report(tmp_path, selection)
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / "report.json").read_text())["repeats_requested"] == expected
