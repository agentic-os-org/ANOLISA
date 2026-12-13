# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Exercise trace selection through the CLI and the real CSV exporter."""

import csv
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app


def _summary_rows(output: Path) -> list[dict[str, str]]:
    with (output / "analyze-traces" / "trace_summary.csv").open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


@pytest.mark.parametrize("session_exists", [True, False])
def test_trace_collection_reports_only_current_files(tmp_path: Path, session_exists: bool) -> None:
    output = tmp_path / "output"
    trace_root = output / "analyze-traces" / "traces"
    previous = trace_root / "old-case" / "trace1.json"
    previous.parent.mkdir(parents=True)
    previous.write_text(json.dumps({"session_id": "old-session", "total_input_tokens": 9}), encoding="utf-8")
    profile = tmp_path / "openclaw-profiles" / "current-case"
    sessions = profile / "agents" / "current-case" / "sessions"
    sessions.mkdir(parents=True)
    if session_exists:
        (sessions / "current-session.jsonl").write_text(
            json.dumps({"message": {"role": "assistant", "content": "current", "usage": {"input": 5}}}) + "\n",
            encoding="utf-8",
        )
    metadata = tmp_path / "run_metadata.json"
    metadata.write_text(
        json.dumps(
            {
                "started_at_ns": 1_700_000_000_000_000_000,
                "ended_at_ns": 1_700_000_001_000_000_000,
                "instance_ids": ["current-case"],
                "session_ids": {"current-case": "current-session"},
                "openclaw_profile_dirs": {"current-case": str(profile)},
            }
        ),
        encoding="utf-8",
    )
    runner = CliRunner()
    collect = ["analyze-traces", "--output", str(output), "--run-metadata", str(metadata)]
    expected = [("current-case", "1")] if session_exists else []

    for _ in range(2):
        result = runner.invoke(app, collect)
        assert result.exit_code == 0, (result.output, result.exception)
        assert [(row["用例ID"], row["执行次数"]) for row in _summary_rows(output)] == expected

    assert previous.exists()
    result = runner.invoke(app, ["analyze-traces", "--output", str(output)])
    assert result.exit_code == 0, (result.output, result.exception)
    offline = {row["用例ID"]: row["执行次数"] for row in _summary_rows(output)}
    assert offline == ({"current-case": "2", "old-case": "1"} if session_exists else {"old-case": "1"})
