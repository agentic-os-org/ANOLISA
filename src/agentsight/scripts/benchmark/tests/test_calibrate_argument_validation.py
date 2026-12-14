"""Reject invalid calibration limits before opening the input database."""

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "calibrate-triage.py"


@pytest.mark.parametrize("option", ["--samples", "--max-agent-len"])
def test_negative_limits_are_argparse_errors(option: str, tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(tmp_path / "missing.db"), option, "-1"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "must be non-negative" in result.stderr
    assert "cannot read" not in result.stderr
