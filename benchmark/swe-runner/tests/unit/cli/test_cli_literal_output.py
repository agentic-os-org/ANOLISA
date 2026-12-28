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

"""Regression tests ensuring CLI output renders paths, IDs, and errors literally."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from rich.console import Console
from typer.testing import CliRunner

from swe_runner.agents import AgentEnvironmentError
from swe_runner.cli import app
from swe_runner.cli_commands import CommandUsageError
from swe_runner.run.execution.orchestrator import DuplicateInstanceError
from swe_runner.run.io.output_store import ResultScanError, RunResumeError
from swe_runner.run.io.report import RunReport

runner = CliRunner()


def _make_marked_token_profile(
    profiles_root: Path,
    profile_dir_name: str,
    instance_id: str,
    *,
    aggregate_input: int | None = None,
) -> Path:
    profile_dir = profiles_root / profile_dir_name
    store = profile_dir / "agents" / profile_dir_name / "agent" / "openclaw-agent.sqlite"
    store.parent.mkdir(parents=True, exist_ok=True)
    (profile_dir / ".swe-runner-instance-id").write_text(instance_id, encoding="utf-8")
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("CREATE TABLE transcript_events(session_id TEXT, seq INTEGER, event_json TEXT)")
        db.execute("CREATE TABLE trajectory_runtime_events(event_json TEXT)")
        db.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?)",
            (
                "s1",
                1,
                json.dumps({"message": {"role": "assistant", "usage": {"input": 10, "output": 2, "cacheRead": 5}}}),
            ),
        )
        if aggregate_input is not None:
            event = {
                "type": "model.completed",
                "data": {"usage": {"input": aggregate_input, "output": 2, "cacheRead": 5}},
            }
            db.execute("INSERT INTO trajectory_runtime_events VALUES (?)", (json.dumps(event),))
    return store


@pytest.mark.parametrize(
    "name",
    ["out[/v1]", "[eval]", "[bold]dir[/]", "out:rocket:1", "long path with spaces"],
)
def test_run_prints_literal_metadata_path_without_markup_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    if ":" in name and sys.platform == "win32":
        pytest.skip("colons are not valid in Windows directory names")
    monkeypatch.chdir(tmp_path)
    meta_path = Path(name) / "run" / "run_metadata.json"
    report = RunReport(
        succeeded=1,
        failed=0,
        total=1,
        instance_ids=["inst-1"],
        metadata_path=meta_path,
    )

    with (
        patch("swe_runner.cli.console", Console(width=24)),
        patch("swe_runner.cli_commands.setup_logging"),
        patch("swe_runner.cli_commands.RunSession") as mock_session,
    ):
        mock_session.return_value.execute.return_value = report
        result = runner.invoke(app, ["run", "--agent", "cosh", "--output", name])

    assert result.exit_code == 0, repr(result.exception)
    assert result.exception is None
    assert "1/1 succeeded" in result.output
    assert f"Run metadata: {meta_path}\n" in result.output
    assert "\U0001f680" not in result.output


def test_run_keeps_styled_prefix_and_literal_metadata_path_in_ansi_console(tmp_path: Path) -> None:
    meta_path = tmp_path / "out[/v1]" / "run" / "run_metadata.json"
    report = RunReport(
        succeeded=1,
        failed=0,
        total=1,
        instance_ids=["inst-1"],
        metadata_path=meta_path,
    )

    with (
        patch("swe_runner.cli.console", Console(force_terminal=True, color_system="standard", width=120)),
        patch("swe_runner.cli_commands.setup_logging"),
        patch("swe_runner.cli_commands.RunSession") as mock_session,
    ):
        mock_session.return_value.execute.return_value = report
        result = runner.invoke(app, ["run", "--agent", "cosh", "--output", str(tmp_path / "out[/v1]")])

    assert result.exit_code == 0, repr(result.exception)
    assert f"\x1b[32mRun metadata:\x1b[0m {meta_path}\n" in result.output


@pytest.mark.parametrize(
    ("exc", "expected_prefix"),
    [
        (
            AgentEnvironmentError("OpenClaw base config not found: /tmp/out[/v1]/[bold]cfg[/]/run:rocket:1\\"),
            "Environment check failed:",
        ),
        (
            KeyError("Unknown agent 'bad[/v1]/[bold]a[/]:rocket:'"),
            "Error:",
        ),
        (
            ResultScanError("Cannot scan /tmp/out[/v1]/[bold]r[/]/run:rocket:1"),
            "Error:",
        ),
        (
            RunResumeError("Cannot resume /tmp/out[/v1]/[bold]r[/]/run:rocket:1"),
            "Error:",
        ),
        (
            CommandUsageError("Invalid path /tmp/out[/v1]/[bold]r[/]/run:rocket:1"),
            "Error:",
        ),
        (
            DuplicateInstanceError("Duplicate ID case[/v1]/[bold]id[/]:rocket:"),
            "Error:",
        ),
    ],
    ids=[
        "AgentEnvironmentError",
        "KeyError",
        "ResultScanError",
        "RunResumeError",
        "CommandUsageError",
        "DuplicateInstanceError",
    ],
)
def test_run_prints_literal_error_messages_on_narrow_console(exc: Exception, expected_prefix: str) -> None:
    with (
        patch("swe_runner.cli.console", Console(width=24)),
        patch("swe_runner.cli.run_instances_command", side_effect=exc),
    ):
        result = runner.invoke(app, ["run", "--agent", "cosh"])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert f"{expected_prefix} {exc}\n" in result.output
    assert "\U0001f680" not in result.output


@pytest.mark.parametrize(
    "instance_id",
    ["case[/v1]", "[eval]/run", "[bold]dir[/]", "case:rocket:1", "case\\"],
)
def test_token_report_prints_literal_uncorroborated_instance_ids(tmp_path: Path, instance_id: str) -> None:
    profiles = tmp_path / "profiles"
    _make_marked_token_profile(profiles, "profile-1", instance_id, aggregate_input=None)
    report_path = tmp_path / "out[/v1]" / "report.json"

    with patch("swe_runner.cli.console", Console(width=24)):
        result = runner.invoke(
            app,
            ["token-report", "--profiles-dir", str(profiles), "--arm", "a-baseline", "--output", str(report_path)],
        )

    assert result.exit_code == 0, repr(result.exception)
    assert result.exception is None
    assert report_path.is_file()
    assert json.loads(report_path.read_text(encoding="utf-8"))["totals"]["instances_without_aggregate"] == [instance_id]
    assert f"Token report: {report_path}\n" in result.output
    assert f"No aggregate to cross-check (uncorroborated): {instance_id}\n" in result.output
    assert "\U0001f680" not in result.output


@pytest.mark.parametrize(
    "instance_id",
    ["case[/v1]", "[eval]/run", "[bold]dir[/]", "case:rocket:1", "case\\"],
)
def test_token_report_prints_literal_disagreeing_instance_ids(tmp_path: Path, instance_id: str) -> None:
    profiles = tmp_path / "profiles"
    _make_marked_token_profile(profiles, "profile-1", instance_id, aggregate_input=999)
    report_path = tmp_path / "out[/v1]" / "report.json"

    with patch("swe_runner.cli.console", Console(width=24)):
        result = runner.invoke(
            app,
            ["token-report", "--profiles-dir", str(profiles), "--arm", "a-baseline", "--output", str(report_path)],
        )

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert report_path.is_file()
    assert json.loads(report_path.read_text(encoding="utf-8"))["totals"]["instances_with_disagreeing_aggregate"] == [
        instance_id
    ]
    assert f"Token report: {report_path}\n" in result.output
    assert f"Per-turn sum disagrees with the recorded aggregate: {instance_id}\n" in result.output
    assert "\U0001f680" not in result.output


def test_token_report_and_evaluate_errors_stay_literal_on_narrow_console(tmp_path: Path) -> None:
    nasty = "out[/v1]/[bold]p[/]/run:rocket:1" if sys.platform != "win32" else "out[/v1]/[bold]p[/]"
    missing_profiles = tmp_path / nasty
    missing_preds = tmp_path / nasty / "preds.json"

    with patch("swe_runner.cli.console", Console(width=24)):
        token_res = runner.invoke(
            app,
            [
                "token-report",
                "--profiles-dir",
                str(missing_profiles),
                "--arm",
                "a-baseline",
                "--output",
                str(tmp_path / "report.json"),
            ],
        )
        eval_res = runner.invoke(
            app,
            ["evaluate", "--predictions", str(missing_preds), "--output", str(tmp_path / "eval-out")],
        )

    assert token_res.exit_code == 1
    assert isinstance(token_res.exception, SystemExit), repr(token_res.exception)
    assert str(missing_profiles) in token_res.output
    assert "\U0001f680" not in token_res.output

    assert eval_res.exit_code == 1
    assert isinstance(eval_res.exception, SystemExit), repr(eval_res.exception)
    assert str(missing_preds) in eval_res.output
    assert "\U0001f680" not in eval_res.output
