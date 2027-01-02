"""A bad ATIF row must not suppress the calibration report for its neighbors."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "calibrate-triage.py"


@pytest.mark.parametrize(
    "bad_row",
    [
        pytest.param("{", id="invalid-json"),
        pytest.param(b'{"text":"\xff"}', id="invalid-utf8"),
        pytest.param('{"n":' + "1" * 5001 + "}", id="integer-limit"),
        pytest.param("[" * 4000 + "0" + "]" * 4000, id="nesting-limit"),
    ],
)
def test_calibration_skips_bad_row(tmp_path: Path, bad_row: str | bytes) -> None:
    try:
        json.loads(bad_row)
    except (ValueError, RecursionError):
        pass
    else:
        pytest.skip("this interpreter accepts the input")

    path = tmp_path / "trajectories.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE collected_trajectories "
            "(session_id TEXT, first_user_message TEXT, atif_json TEXT)"
        )
        db.executemany(
            "INSERT INTO collected_trajectories VALUES (?, ?, ?)",
            [
                ("a", "before", '{"steps":[]}'),
                ("b", "rejected", bad_row),
                ("c", "after", '{"steps":[{"source":"agent","message":"ok"}]}'),
            ],
        )
        db.commit()
    original = path.read_bytes()
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(path)],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "total=3 unparsable=1" in result.stdout
    assert "'before'" in result.stdout
    assert "'after'" in result.stdout
    assert "'rejected'" not in result.stdout
    assert path.read_bytes() == original
