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

import csv
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from pytest_mock import MockerFixture
from rich.console import Console
from typer.testing import CliRunner

from swe_runner.agents import AgentEnvironmentError
from swe_runner.cli import app
from swe_runner.run.io.report import RunReport

runner = CliRunner()


def test_help_shows_options():
    result = runner.invoke(app, ["run", "--help"])
    assert result.exit_code == 0
    assert "--agent" in result.output
    assert "Available:" in result.output
    assert "cosh" in result.output
    assert "openclaw" in result.output
    assert "--subset" in result.output
    assert "multilingual" in result.output
    assert "--slice" in result.output
    assert "--workers" in result.output
    assert "--docker-pull-registry" in result.output
    assert "--use-skill" in result.output
    assert "--tokenless" in result.output
    assert "--headroom" in result.output
    assert "--no-skill" not in result.output


def test_main_help_does_not_show_extract_traces():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "extract-traces" not in result.output


def test_run_requires_agent():
    result = runner.invoke(app, ["run"])
    assert result.exit_code != 0


def test_run_invalid_agent():
    with patch(
        "swe_runner.cli_commands.RunSession.execute",
        side_effect=KeyError("Unknown agent 'nonexistent'. Available agents: cosh, openclaw"),
    ):
        result = runner.invoke(app, ["run", "--agent", "nonexistent", "--subset", "lite"])
        assert result.exit_code == 1
        assert "nonexistent" in result.output


@pytest.mark.parametrize(
    "pattern",
    ["[", "a{4294967296}", "(" * 2000 + ")" * 2000],
    ids=["unterminated", "repeat-overflow", "deeply-nested"],
)
def test_run_rejects_invalid_filter_before_setup(pattern):
    with (
        patch("swe_runner.cli_commands.setup_logging") as logging,
        patch("swe_runner.cli_commands.RunSession") as session,
    ):
        result = runner.invoke(app, ["run", "--agent", "cosh", "--filter", pattern])

    logging.assert_not_called()
    session.assert_not_called()
    assert result.exit_code == 1
    assert "Invalid --filter" in result.output


@pytest.mark.parametrize("ids", ["", "  ", ",", "a,", ",b", "a,  ,b"])
def test_run_rejects_empty_instance_ids_before_setup(ids: str) -> None:
    with (
        patch("swe_runner.cli_commands.setup_logging") as logging,
        patch("swe_runner.cli_commands.RunSession") as session,
    ):
        result = runner.invoke(app, ["run", "--agent", "cosh", "--instance-id", ids])

    logging.assert_not_called()
    session.assert_not_called()
    assert result.exit_code == 1
    assert "--instance-id" in result.output
    assert "empty" in result.output


@pytest.mark.parametrize(("args", "expected"), [([], None), (["-i", "a, b"], ["a", "b"])])
def test_run_distinguishes_omitted_and_explicit_ids(args, expected):
    with patch("swe_runner.cli_commands.RunSession") as session:
        session.return_value.execute.return_value = RunReport(succeeded=0, failed=0, total=0, instance_ids=[])
        result = runner.invoke(app, ["run", "--agent", "cosh", *args])

    assert result.exit_code == 0, result.output
    assert session.call_args.args[0].dataset.instance_ids == expected


def test_run_rejects_skill_and_per_case_prompt_together():
    result = runner.invoke(app, ["run", "--agent", "openclaw", "--use-skill", "--per-case-prompt"])

    assert result.exit_code == 1
    assert "--use-skill and --per-case-prompt are mutually exclusive" in result.output


def test_run_does_not_pass_openclaw_config_to_agent():
    with patch("swe_runner.cli_commands.RunSession") as mock_session_cls:
        mock_session_cls.return_value.execute.return_value = RunReport(succeeded=0, failed=0, total=0, instance_ids=[])

        result = runner.invoke(app, ["run", "--agent", "openclaw"])

        assert result.exit_code == 0
        settings = mock_session_cls.call_args.args[0]
        assert settings.agent.name == "openclaw"


def test_run_openclaw_env_check_failure_uses_generic_message():
    with patch(
        "swe_runner.cli_commands.RunSession.execute",
        side_effect=AgentEnvironmentError("Docker daemon is not accessible"),
    ):
        result = runner.invoke(app, ["run", "--agent", "openclaw"])

    assert result.exit_code == 1
    assert "Environment check failed" in result.output


def test_run_non_openclaw_env_check_failure_uses_generic_message():
    with patch(
        "swe_runner.cli_commands.RunSession.execute",
        side_effect=AgentEnvironmentError("Docker daemon is not accessible"),
    ):
        result = runner.invoke(app, ["run", "--agent", "cosh"])

    assert result.exit_code == 1
    assert "Environment check failed" in result.output


def test_evaluate_help():
    result = runner.invoke(app, ["evaluate", "--help"])
    assert result.exit_code == 0
    assert "predictions" in result.output
    assert "multilingual" in result.output
    assert "--namespace" in result.output


def test_evaluate_missing_predictions():
    result = runner.invoke(app, ["evaluate", "--predictions", "/nonexistent/preds.json"])
    assert result.exit_code == 1


def test_evaluate_rejects_empty_predictions(tmp_path: Path) -> None:
    predictions = tmp_path / "preds.json"
    predictions.write_text("{}", encoding="utf-8")

    result = runner.invoke(app, ["evaluate", "--predictions", str(predictions), "--output", str(tmp_path)])

    assert result.exit_code == 1
    assert "No usable model_patch" in result.output
    assert "preds.json" in result.output


def test_evaluate_registered():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "evaluate" in result.output


def test_analyze_traces_registered():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "analyze-traces" in result.output


def test_analyze_traces_help():
    result = runner.invoke(app, ["analyze-traces", "--help"])
    assert result.exit_code == 0
    assert "trace-root" in result.output
    assert "trim-ratio" in result.output
    assert "openclaw-profiles-dir" in result.output
    assert "--start" in result.output
    assert "--end" in result.output
    assert "--run-metadata" in result.output


def test_run_writes_run_metadata(tmp_path):
    report = RunReport(
        succeeded=1,
        failed=1,
        total=2,
        instance_ids=["inst-1", "inst-2"],
        metadata_mappings={
            "session_ids": {"inst-1": "session-inst-1"},
            "openclaw_profile_dirs": {"inst-1": "/tmp/profiles/inst-1"},
        },
        metadata_path=tmp_path / "run" / "run_metadata.json",
        started_at_ns=100,
        ended_at_ns=200,
    )

    with patch("swe_runner.cli_commands.RunSession") as mock_session_cls:
        mock_session_cls.return_value.execute.return_value = report

        result = runner.invoke(app, ["run", "--agent", "openclaw", "--output", str(tmp_path)])

    assert result.exit_code == 0
    assert "1/2 succeeded" in result.output
    assert "Run metadata" in result.output
    settings = mock_session_cls.call_args.args[0]
    assert settings.agent.name == "openclaw"
    assert settings.agent.workers == 1
    assert settings.output.output_dir == tmp_path / "run"


def test_run_passes_use_skill_into_settings(tmp_path):
    report = RunReport(
        succeeded=1,
        failed=0,
        total=1,
        instance_ids=["inst-1"],
        metadata_path=tmp_path / "run_metadata.json",
    )

    with patch("swe_runner.cli_commands.RunSession") as mock_session_cls:
        mock_session_cls.return_value.execute.return_value = report

        result = runner.invoke(
            app,
            [
                "run",
                "--agent",
                "cosh",
                "--output",
                str(tmp_path),
                "--use-skill",
                "--skills-dir",
                str(tmp_path / "skills"),
            ],
        )

    assert result.exit_code == 0
    settings = mock_session_cls.call_args.args[0]
    assert settings.agent.use_skill is True
    assert settings.agent.skills_dir == tmp_path / "skills"


def test_run_passes_prompts_dir_into_settings(tmp_path):
    report = RunReport(
        succeeded=1,
        failed=0,
        total=1,
        instance_ids=["inst-1"],
        metadata_path=tmp_path / "run_metadata.json",
    )

    with patch("swe_runner.cli_commands.RunSession") as mock_session_cls:
        mock_session_cls.return_value.execute.return_value = report

        result = runner.invoke(
            app,
            [
                "run",
                "--agent",
                "cosh",
                "--output",
                str(tmp_path),
                "--per-case-prompt",
                "--prompts-dir",
                str(tmp_path / "prompts"),
            ],
        )

    assert result.exit_code == 0
    settings = mock_session_cls.call_args.args[0]
    assert settings.agent.per_case_prompt is True
    assert settings.agent.prompts_dir == tmp_path / "prompts"


def test_run_passes_tokenless_into_settings(tmp_path):
    report = RunReport(
        succeeded=1,
        failed=0,
        total=1,
        instance_ids=["inst-1"],
        metadata_path=tmp_path / "run_metadata.json",
    )

    with patch("swe_runner.cli_commands.RunSession") as mock_session_cls:
        mock_session_cls.return_value.execute.return_value = report

        result = runner.invoke(
            app,
            [
                "run",
                "--agent",
                "openclaw",
                "--output",
                str(tmp_path),
                "--tokenless",
            ],
        )

    assert result.exit_code == 0
    settings = mock_session_cls.call_args.args[0]
    assert settings.agent.tokenless is True


def test_run_rejects_tokenless_for_unsupported_agent() -> None:
    result = runner.invoke(app, ["run", "--agent", "cosh", "--tokenless"])

    assert result.exit_code == 1
    assert "--tokenless is not supported by agent 'cosh'" in result.output


def test_run_passes_headroom_into_settings(tmp_path):
    report = RunReport(
        succeeded=1,
        failed=0,
        total=1,
        instance_ids=["inst-1"],
        metadata_path=tmp_path / "run_metadata.json",
    )

    with patch("swe_runner.cli_commands.RunSession") as mock_session_cls:
        mock_session_cls.return_value.execute.return_value = report

        result = runner.invoke(
            app,
            [
                "run",
                "--agent",
                "openclaw",
                "--output",
                str(tmp_path),
                "--headroom",
            ],
        )

    assert result.exit_code == 0
    settings = mock_session_cls.call_args.args[0]
    assert settings.agent.headroom is True
    assert settings.agent.tokenless is False


def test_run_rejects_headroom_for_unsupported_agent() -> None:
    result = runner.invoke(app, ["run", "--agent", "cosh", "--headroom"])

    assert result.exit_code == 1
    assert "--headroom is not supported by agent 'cosh'" in result.output


def test_run_rejects_tokenless_combined_with_headroom() -> None:
    result = runner.invoke(app, ["run", "--agent", "openclaw", "--tokenless", "--headroom"])

    assert result.exit_code == 1
    assert "mutually exclusive" in result.output


def test_analyze_traces_can_collect_from_openclaw_jsonl(tmp_path):
    metadata_path = tmp_path / "run_metadata.json"
    profiles_dir = tmp_path / "openclaw-profiles"
    fake_plan = SimpleNamespace(
        should_collect=True,
        input_files=lambda trace_root: (),
        collect=lambda trace_root: [tmp_path / "traces" / "inst" / "trace1.json"],
    )

    with (
        patch(
            "swe_runner.cli_commands.TraceCollectionPlan.resolve",
            return_value=fake_plan,
        ) as mock_resolve,
        patch(
            "swe_runner.cli_commands._write_trace_analysis_csvs",
            return_value=(tmp_path / "detail", tmp_path / "summary.csv"),
        ),
    ):
        result = runner.invoke(
            app,
            [
                "analyze-traces",
                "--run-metadata",
                str(metadata_path),
                "--openclaw-profiles-dir",
                str(profiles_dir),
            ],
        )

    assert result.exit_code == 0
    mock_resolve.assert_called_once_with(
        start=None,
        end="now",
        run_metadata_path=metadata_path,
        openclaw_profiles_dir=profiles_dir,
    )


def test_analyze_traces_collects_openclaw_jsonl_by_session_ids_and_profile_dirs(tmp_path):
    metadata_path = tmp_path / "run_metadata.json"
    fake_plan = SimpleNamespace(
        should_collect=True,
        input_files=lambda trace_root: (),
        collect=lambda trace_root: [tmp_path / "traces" / "inst" / "trace1.json"],
    )

    with (
        patch(
            "swe_runner.cli_commands.TraceCollectionPlan.resolve",
            return_value=fake_plan,
        ) as mock_resolve,
        patch(
            "swe_runner.cli_commands._write_trace_analysis_csvs",
            return_value=(tmp_path / "detail", tmp_path / "summary.csv"),
        ),
    ):
        result = runner.invoke(
            app,
            [
                "analyze-traces",
                "--run-metadata",
                str(metadata_path),
            ],
        )

    assert result.exit_code == 0
    mock_resolve.assert_called_once_with(
        start=None,
        end="now",
        run_metadata_path=metadata_path,
        openclaw_profiles_dir=None,
    )


def test_analyze_traces_exports_only_collected_trace_files(tmp_path):
    output = tmp_path / "output"
    trace_root = output / "analyze-traces" / "traces"
    old_file = trace_root / "old__case-1" / "trace1.json"
    current_file = trace_root / "current__case-2" / "trace1.json"
    for path, session, tokens in (
        (old_file, "old-session", 99),
        (current_file, "current-session", 5),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "session_id": session,
                    "total_input_tokens": tokens,
                    "total_output_tokens": 0,
                    "total_steps": 1,
                }
            ),
            encoding="utf-8",
        )
    metadata_path = tmp_path / "run_metadata.json"
    fake_plan = SimpleNamespace(should_collect=True, collect=lambda trace_root: [current_file])

    with patch(
        "swe_runner.cli_commands.TraceCollectionPlan.resolve",
        return_value=fake_plan,
    ):
        result = runner.invoke(
            app,
            [
                "analyze-traces",
                "--run-metadata",
                str(metadata_path),
                "--output",
                str(output),
            ],
        )

    assert result.exit_code == 0, result.output
    summary_csv = output / "analyze-traces" / "trace_summary.csv"
    with summary_csv.open(encoding="utf-8", newline="") as summary:
        rows = list(csv.DictReader(summary))
    assert [row["用例ID"] for row in rows] == ["current__case-2"]
    detail_dir = output / "analyze-traces" / "trace_details"
    assert not (detail_dir / "old__case-1.csv").exists()
    assert (detail_dir / "current__case-2.csv").exists()


def test_analyze_traces_empty_collection_ignores_existing_trace_root(tmp_path):
    output = tmp_path / "output"
    old_file = output / "analyze-traces" / "traces" / "old__case-1" / "trace1.json"
    old_file.parent.mkdir(parents=True, exist_ok=True)
    old_file.write_text(
        json.dumps(
            {
                "session_id": "old-session",
                "total_input_tokens": 99,
                "total_output_tokens": 0,
                "total_steps": 1,
            }
        ),
        encoding="utf-8",
    )
    metadata_path = tmp_path / "run_metadata.json"
    fake_plan = SimpleNamespace(should_collect=True, collect=lambda trace_root: [])

    with patch(
        "swe_runner.cli_commands.TraceCollectionPlan.resolve",
        return_value=fake_plan,
    ):
        result = runner.invoke(
            app,
            [
                "analyze-traces",
                "--run-metadata",
                str(metadata_path),
                "--output",
                str(output),
            ],
        )

    assert result.exit_code == 0, result.output
    summary_csv = output / "analyze-traces" / "trace_summary.csv"
    assert summary_csv.read_text(encoding="utf-8").splitlines() == [
        "用例ID,执行次数,平均执行步骤数,最小执行步骤数,最大执行步骤数,平均输入Token数,平均输出Token数,平均总Token数,截尾平均输入Token数,截尾平均输出Token数,截尾平均总Token数,最小总Token数,最大总Token数"
    ]
    assert list((output / "analyze-traces" / "trace_details").glob("*.csv")) == []


def _forbid_side_effects():
    """Patch logger setup, trace collection, and CSV export to fail if touched."""
    return (
        patch("swe_runner.cli_commands.setup_logging", side_effect=AssertionError("dry-run must not set up logging")),
        patch(
            "swe_runner.trace_extraction.openclaw_source.record_openclaw_jsonl_traces_in_window",
            side_effect=AssertionError("dry-run must not collect traces"),
        ),
        patch(
            "swe_runner.cli_commands._write_trace_analysis_csvs",
            side_effect=AssertionError("dry-run must not export CSVs"),
        ),
    )


@pytest.mark.parametrize("ratio", ["-0.1", "0.5", "nan"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_analyze_traces_rejects_invalid_trim_ratio_before_collection(tmp_path, ratio, dry_run):
    output = tmp_path / "out"
    args = ["analyze-traces", "--output", str(output), "--start", "1000", "--trim-ratio", ratio]
    if dry_run:
        args.append("--dry-run")

    patches = _forbid_side_effects()
    with patches[0], patches[1], patches[2]:
        result = runner.invoke(app, args)

    assert result.exit_code == 1
    assert "trim_ratio must be in [0, 0.5)" in result.output
    assert not output.exists()


def test_analyze_traces_dry_run_previews_existing_trace_mode_without_side_effects(tmp_path):
    trace_root = tmp_path / "traces"
    output = tmp_path / "out"

    patches = _forbid_side_effects()
    with patches[0], patches[1], patches[2]:
        result = runner.invoke(
            app,
            ["analyze-traces", "--dry-run", "--trace-root", str(trace_root), "--output", str(output)],
        )

    assert result.exit_code == 0
    preview = json.loads(result.output)
    assert preview["trace_root"] == str(trace_root)
    assert preview["planned_report_paths"] == {
        "detail_dir": str(output / "analyze-traces" / "trace_details"),
        "summary_csv": str(output / "analyze-traces" / "trace_summary.csv"),
        "trace_metrics_csv": str(output / "analyze-traces" / "trace_metrics" / "trace_metrics.csv"),
        "model_summary_csv": str(output / "analyze-traces" / "trace_model_summary.csv"),
    }
    assert preview["collection_plan"] == {
        "should_collect": False,
        "start_ns": 0,
        "end_ns": 0,
        "profiles_root": None,
        "profile_dirs": None,
        "instance_ids": None,
        "session_ids": None,
        "source_name": None,
    }
    assert not (output / "analyze-traces").exists()


@pytest.mark.parametrize("name", ["run[small]", "case[/bold]", "run:rocket:1", "long path with spaces"])
def test_analyze_traces_prints_literal_planned_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    if ":" in name and sys.platform == "win32":
        pytest.skip("colons are not valid in Windows directory names")
    monkeypatch.chdir(tmp_path)
    case = Path("traces/case")
    case.mkdir(parents=True)
    (case / "trace1.json").write_text('{"model":"demo","total_input_tokens":9}', encoding="utf-8")
    args = ["analyze-traces", "--trace-root", "traces", "--output", name]

    preview = runner.invoke(app, [*args, "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert not Path(name).exists()
    planned = json.loads(preview.output)["planned_report_paths"]

    with patch("swe_runner.cli.console", Console(width=24)):
        result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    for path in planned.values():
        assert Path(path).exists()
        assert path in result.output


def test_analyze_traces_dry_run_emits_plain_json_when_color_is_forced() -> None:
    with patch("swe_runner.cli.console", Console(force_terminal=True, color_system="standard")):
        result = runner.invoke(app, ["analyze-traces", "--dry-run"], color=True)

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["collection_plan"]["should_collect"] is False


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_analyze_traces_dry_run_rejects_nonfinite_floats(value: float) -> None:
    with patch("swe_runner.cli.analyze_traces_command", return_value={"trim_ratio": value}):
        result = runner.invoke(app, ["analyze-traces", "--dry-run"])

    assert isinstance(result.exception, ValueError)
    assert result.output == ""


def test_analyze_traces_dry_run_keeps_literal_emoji_codes_in_paths() -> None:
    output = Path("run:rocket:1")
    result = runner.invoke(app, ["analyze-traces", "--dry-run", "--output", str(output)])

    assert result.exit_code == 0, result.output
    preview = json.loads(result.output)
    assert preview["trace_root"] == str(output / "analyze-traces" / "traces")
    assert preview["planned_report_paths"]["summary_csv"] == str(output / "analyze-traces" / "trace_summary.csv")


def test_analyze_traces_dry_run_previews_explicit_window_and_profiles_dir(tmp_path):
    profiles_dir = tmp_path / "openclaw-profiles"
    output = tmp_path / "out"

    patches = _forbid_side_effects()
    with patches[0], patches[1], patches[2]:
        result = runner.invoke(
            app,
            [
                "analyze-traces",
                "--dry-run",
                "--start",
                "1700000000",
                "--end",
                "1700000005",
                "--openclaw-profiles-dir",
                str(profiles_dir),
                "--output",
                str(output),
            ],
        )

    assert result.exit_code == 0
    preview = json.loads(result.output)
    assert preview["trace_root"] == str(output / "analyze-traces" / "traces")
    plan = preview["collection_plan"]
    assert plan["should_collect"] is True
    assert plan["start_ns"] == 1_700_000_000_000_000_000
    assert plan["end_ns"] == 1_700_000_005_000_000_000
    assert plan["profiles_root"] == str(profiles_dir)
    assert plan["source_name"] == "openclaw_jsonl"
    assert not (output / "analyze-traces").exists()


@pytest.mark.parametrize(
    "target",
    ["trace_details/retired.csv", "trace_metrics/trace_metrics.csv", "trace_summary.csv", "trace_model_summary.csv"],
)
def test_analyze_traces_protects_metadata_from_publication(tmp_path, target):
    source = tmp_path / "analyze-traces" / target
    source.parent.mkdir(parents=True)
    original = b'{"started_at_ns":1000,"ended_at_ns":2000,"session_ids":{"case":"s"}}'
    source.write_bytes(original)
    metadata = tmp_path / "run_metadata.json"
    metadata.symlink_to(source)
    args = ["analyze-traces", "--output", str(tmp_path), "--run-metadata", str(metadata)]
    assert runner.invoke(app, [*args, "--dry-run"]).exit_code == 0
    with patch("swe_runner.cli_commands.TraceCollectionPlan.collect", return_value=[]) as collect:
        result = runner.invoke(app, args)
        assert result.exit_code == 1
        assert "--run-metadata" in result.output
        collect.assert_not_called()
    assert metadata.read_bytes() == original


@pytest.mark.parametrize(
    "target",
    ["trace_summary.csv", "trace_model_summary.csv", "trace_metrics/trace_metrics.csv", "trace_details/retired.csv"],
)
def test_analyze_traces_checks_case_aliases_on_the_output_volume(tmp_path, target):
    report = tmp_path / "analyze-traces" / target
    report.parent.mkdir(parents=True)
    report.write_bytes(b"previous report")
    metadata = report.parent / report.name.upper()
    aliases_report = metadata.exists()
    original = b'{"started_at_ns":1000,"ended_at_ns":2000,"session_ids":{"case":"s"}}'
    metadata.write_bytes(original)
    with patch("swe_runner.cli_commands.TraceCollectionPlan.collect", return_value=[]) as collect:
        result = runner.invoke(app, ["analyze-traces", "--output", str(tmp_path), "--run-metadata", str(metadata)])
        if aliases_report:
            assert result.exit_code == 1
            assert "--run-metadata" in result.output
            collect.assert_not_called()
        else:
            assert result.exit_code == 0, result.output
            collect.assert_called_once()
    assert metadata.read_bytes() == original


def test_analyze_traces_protects_generated_detail_alias(tmp_path):
    output = tmp_path / "analyze-traces"
    metadata = output / "trace_details" / "case.CSV"
    metadata.parent.mkdir(parents=True)
    original = b'{"started_at_ns":1000,"ended_at_ns":2000,"session_ids":{"case":"s"}}'
    metadata.write_bytes(original)
    generated = metadata.with_suffix(".csv")
    aliases_report = generated.exists()
    summary = output / "trace_summary.csv"
    summary.write_bytes(b"previous summary")
    trace = tmp_path / "case" / "trace.json"
    trace.parent.mkdir()
    trace.write_text('{"session_id":"s","total_input_tokens":5}', encoding="utf-8")

    with patch("swe_runner.cli_commands.TraceCollectionPlan.collect", return_value=[trace]):
        result = runner.invoke(app, ["analyze-traces", "--output", str(tmp_path), "--run-metadata", str(metadata)])
    if aliases_report:
        assert result.exit_code == 1, result.output
        assert "--output" in result.output
        assert summary.read_bytes() == b"previous summary"
    else:
        assert result.exit_code == 0, result.output
        assert generated.is_file()
    assert metadata.read_bytes() == original


def test_analyze_traces_rejects_hard_link_to_fixed_csv(tmp_path):
    report = tmp_path / "analyze-traces" / "trace_summary.csv"
    report.parent.mkdir()
    original = b'{"started_at_ns":1000,"ended_at_ns":2000,"session_ids":{"case":"s"}}'
    report.write_bytes(original)
    metadata = tmp_path / "run_metadata.json"
    metadata.hardlink_to(report)
    with patch("swe_runner.cli_commands.TraceCollectionPlan.collect", return_value=[]) as collect:
        result = runner.invoke(app, ["analyze-traces", "--output", str(tmp_path), "--run-metadata", str(metadata)])
        assert result.exit_code == 1
        assert "--run-metadata" in result.output
        collect.assert_not_called()
    assert report.read_bytes() == original


def test_analyze_traces_keeps_non_csv_metadata_in_details(tmp_path):
    metadata = tmp_path / "analyze-traces" / "trace_details" / "run_metadata.json"
    metadata.parent.mkdir(parents=True)
    original = b'{"started_at_ns":1000,"ended_at_ns":2000,"session_ids":{"case":"s"}}'
    metadata.write_bytes(original)
    with patch("swe_runner.cli_commands.TraceCollectionPlan.collect", return_value=[]):
        result = runner.invoke(app, ["analyze-traces", "--output", str(tmp_path), "--run-metadata", str(metadata)])
    assert result.exit_code == 0, result.output
    assert metadata.read_bytes() == original
    assert (tmp_path / "analyze-traces" / "trace_summary.csv").is_file()


def test_analyze_traces_dry_run_previews_metadata_window_with_time_padding(tmp_path):
    metadata_path = tmp_path / "run_metadata.json"
    metadata_path.write_text(
        json.dumps({"started_at_ns": 1000, "ended_at_ns": 2000, "session_ids": {"inst-1": "sess-1", "inst-2": "sess-2"}}),
        encoding="utf-8",
    )

    patches = _forbid_side_effects()
    with patches[0], patches[1], patches[2]:
        result = runner.invoke(
            app,
            ["analyze-traces", "--dry-run", "--run-metadata", str(metadata_path)],
        )

    assert result.exit_code == 0
    plan = json.loads(result.output)["collection_plan"]
    assert plan["should_collect"] is True
    assert plan["start_ns"] == 1000
    assert plan["end_ns"] == 2000 + 10_000_000_000
    assert plan["profiles_root"] == str(metadata_path.parent / "openclaw-profiles")
    assert plan["session_ids"] == ["sess-1", "sess-2"]
    assert plan["instance_ids"] is None


def test_analyze_traces_dry_run_sorts_metadata_identities_and_profile_lists(tmp_path):
    profile_dirs = [tmp_path / "p-béta", tmp_path / "p-alpha", tmp_path / "p-gamma"]
    metadata_path = tmp_path / "run_metadata.json"
    metadata_path.write_text(
        json.dumps(
            {
                "started_at_ns": 1000,
                "ended_at_ns": 2000,
                "instance_ids": ["zeta", "alpha", "Beta"],
                "session_ids": {"inst-1": "sess-b", "inst-2": "sess-a", "inst-3": "sess-c"},
                "openclaw_profile_dirs": {
                    "inst-1": str(profile_dirs[0]),
                    "inst-2": str(profile_dirs[1]),
                    "inst-3": str(profile_dirs[2]),
                },
            }
        ),
        encoding="utf-8",
    )

    patches = _forbid_side_effects()
    with patches[0], patches[1], patches[2]:
        result = runner.invoke(
            app,
            ["analyze-traces", "--dry-run", "--run-metadata", str(metadata_path)],
        )

    assert result.exit_code == 0
    plan = json.loads(result.output)["collection_plan"]
    assert plan["instance_ids"] == ["Beta", "alpha", "zeta"]
    assert plan["session_ids"] == ["sess-a", "sess-b", "sess-c"]
    assert plan["profile_dirs"] == sorted(str(item) for item in profile_dirs)


def test_analyze_traces_dry_run_emits_ascii_safe_json_for_unicode_targets(tmp_path):
    metadata_path = tmp_path / "run_metadata.json"
    unicode_profile = tmp_path / "配置-files"
    metadata_path.write_text(
        json.dumps(
            {
                "started_at_ns": 1000,
                "ended_at_ns": 2000,
                "instance_ids": ["实例-Zèda"],
                "session_ids": {"实例-Zèda": "会话-1"},
                "openclaw_profile_dirs": {"实例-Zèda": str(unicode_profile)},
            }
        ),
        encoding="utf-8",
    )

    patches = _forbid_side_effects()
    with patches[0], patches[1], patches[2]:
        result = runner.invoke(
            app,
            ["analyze-traces", "--dry-run", "--run-metadata", str(metadata_path)],
        )

    assert result.exit_code == 0
    assert result.output.isascii()
    plan = json.loads(result.output)["collection_plan"]
    assert plan["instance_ids"] == ["实例-Zèda"]
    assert plan["session_ids"] == ["会话-1"]
    assert plan["profile_dirs"] == [str(unicode_profile)]


def test_analyze_traces_dry_run_rejects_reversed_window(tmp_path):
    output = tmp_path / "out"

    patches = _forbid_side_effects()
    with patches[0], patches[1], patches[2]:
        result = runner.invoke(
            app,
            [
                "analyze-traces",
                "--dry-run",
                "--start",
                "1700000010",
                "--end",
                "1700000000",
                "--output",
                str(output),
            ],
        )

    assert result.exit_code == 1
    assert "Trace window end must be greater than or equal to start" in result.output
    assert not (output / "analyze-traces").exists()


def test_analyze_traces_dry_run_rejects_invalid_and_end_only_windows(tmp_path):
    patches = _forbid_side_effects()
    with patches[0], patches[1], patches[2]:
        invalid = runner.invoke(app, ["analyze-traces", "--dry-run", "--start", "not-a-timestamp"])

    assert invalid.exit_code == 1
    assert "Invalid timestamp value" in invalid.output

    patches = _forbid_side_effects()
    with patches[0], patches[1], patches[2]:
        end_only = runner.invoke(app, ["analyze-traces", "--dry-run", "--end", "1700000000"])

    assert end_only.exit_code == 1
    assert "--end requires --start or --run-metadata" in end_only.output


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    ("bindings", "field"),
    [
        ('"session_ids":{"case":"first"},"session_ids":{"case":"second"}', "session_ids"),
        (r'"session_ids":{"case":"first","c\u0061se":"second"}', "case"),
    ],
)
def test_analyze_traces_rejects_duplicate_metadata_before_collection(
    tmp_path: Path, bindings: str, field: str, dry_run: bool
) -> None:
    metadata = tmp_path / "run_metadata.json"
    metadata.write_text('{"started_at_ns":1,"ended_at_ns":2,' + bindings + "}", encoding="utf-8-sig")
    output = tmp_path / "out"
    summary = output / "analyze-traces" / "trace_summary.csv"
    summary.parent.mkdir(parents=True)
    summary.write_bytes(b"previous report\n")
    args = ["analyze-traces", "--run-metadata", str(metadata), "--output", str(output)]
    if dry_run:
        args.append("--dry-run")

    with patch("swe_runner.cli.console", Console(width=24)):
        result = runner.invoke(app, args)

    assert result.exit_code == 1
    assert str(metadata) in result.output
    assert f"duplicate run metadata field {field!r}" in result.output
    assert list(summary.parent.iterdir()) == [summary]
    assert summary.read_bytes() == b"previous report\n"


def test_analyze_traces_dry_run_rejects_malformed_metadata_without_output_dirs(tmp_path):
    metadata_path = tmp_path / "run_metadata.json"
    metadata_path.write_text("{not valid json", encoding="utf-8")
    output = tmp_path / "out"

    patches = _forbid_side_effects()
    with patches[0], patches[1], patches[2]:
        result = runner.invoke(
            app,
            ["analyze-traces", "--dry-run", "--run-metadata", str(metadata_path), "--output", str(output)],
        )

    assert result.exit_code == 1
    assert "Failed to load run metadata" in result.output
    assert not (output / "analyze-traces").exists()


@pytest.mark.parametrize("dry_run", [False, True])
def test_analyze_traces_rejects_profiles_dir_without_start_or_metadata(tmp_path: Path, dry_run: bool) -> None:
    output = tmp_path / "out"
    analyze_dir = output / "analyze-traces"
    stale_trace = analyze_dir / "traces" / "stale__case-1" / "trace1.json"
    stale_trace.parent.mkdir(parents=True, exist_ok=True)
    stale_trace.write_text(
        json.dumps({"session_id": "stale-sess", "total_input_tokens": 99, "total_output_tokens": 1, "total_steps": 1}),
        encoding="utf-8",
    )
    existing_log = analyze_dir / "swe-runner.analyze-traces.log"
    existing_log.write_text("prior analyze log\n", encoding="utf-8")

    args = [
        "analyze-traces",
        "--openclaw-profiles-dir",
        str(tmp_path / "openclaw-profiles"),
        "--output",
        str(output),
    ]
    if dry_run:
        args.append("--dry-run")

    result = runner.invoke(app, args)

    assert result.exit_code == 1
    assert "--openclaw-profiles-dir requires --start or --run-metadata" in result.output
    assert not (analyze_dir / "trace_summary.csv").exists()
    assert existing_log.read_text(encoding="utf-8") == "prior analyze log\n"


@pytest.mark.parametrize(
    ("extra_args", "expected_error"),
    [
        (["--openclaw-profiles-dir", "{profiles}"], "--openclaw-profiles-dir requires --start or --run-metadata"),
        (["--end", "1700000000"], "--end requires --start or --run-metadata"),
        (["--start", "not-a-timestamp"], "Invalid timestamp value"),
        (["--start", "1700000010", "--end", "1700000000"], "Trace window end must be greater than or equal to start"),
        (["--run-metadata", "{bad_metadata}"], "Failed to load run metadata"),
    ],
)
def test_analyze_traces_rejects_invalid_collection_options_before_logging(
    tmp_path: Path,
    extra_args: list[str],
    expected_error: str,
) -> None:
    bad_metadata = tmp_path / "bad_metadata.json"
    bad_metadata.write_text("{not valid json", encoding="utf-8")
    profiles = tmp_path / "openclaw-profiles"
    output = tmp_path / "out"
    resolved_args = [
        arg.format(profiles=str(profiles), bad_metadata=str(bad_metadata)) for arg in extra_args
    ]

    patches = _forbid_side_effects()
    with patches[0], patches[1], patches[2]:
        result = runner.invoke(app, ["analyze-traces", "--output", str(output), *resolved_args])

    assert result.exit_code == 1
    assert expected_error in result.output
    assert not (output / "analyze-traces").exists()


def test_evaluate_success_mock(mocker: MockerFixture) -> None:
    """Test evaluate command with mocked evaluation module."""
    from swe_runner.evaluation import EvalInstanceResult, EvalReport

    mock_report = EvalReport(
        total_instances=1,
        resolved_full=1,
        resolved_partial=0,
        resolved_no=0,
        patch_failed=0,
        error_count=0,
        resolution_rate=1.0,
        instance_results=[
            EvalInstanceResult(
                instance_id="test-1", resolved=True, resolution_status="RESOLVED_FULL", patch_applied=True
            )
        ],
        run_id="test",
        dataset_name="princeton-nlp/SWE-bench_Lite",
        evaluated_at="2026-01-01T00:00:00Z",
    )
    mock_run_evaluation = mocker.patch("swe_runner.cli_commands.run_patch_evaluation", return_value=mock_report)

    # Create a dummy preds.json so the file-exists check passes
    import json
    import tempfile

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump({"i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff"}}, f)
        preds_path = f.name

    result = runner.invoke(app, ["evaluate", "--predictions", preds_path])
    assert result.exit_code == 0
    mock_run_evaluation.assert_called_once()
    assert mock_run_evaluation.call_args.args[1] == Path("output/evaluate")


def test_evaluate_none_namespace_uses_local_build_mode(mocker: MockerFixture) -> None:
    mock_run_evaluation = mocker.patch("swe_runner.cli_commands.run_patch_evaluation", return_value=None)

    import json
    import tempfile

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump({"i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff"}}, f)
        preds_path = f.name

    result = runner.invoke(app, ["evaluate", "--predictions", preds_path, "--namespace", "none"])

    assert result.exit_code == 0
    mock_run_evaluation.assert_called_once()
    assert mock_run_evaluation.call_args.kwargs["namespace"] is None

def test_run_exits_nonzero_when_every_instance_fails(tmp_path):
    report = RunReport(
        succeeded=0,
        failed=3,
        total=3,
        instance_ids=["inst-1", "inst-2", "inst-3"],
        metadata_path=tmp_path / "run" / "run_metadata.json",
    )

    with patch("swe_runner.cli_commands.RunSession") as mock_session_cls:
        mock_session_cls.return_value.execute.return_value = report

        result = runner.invoke(app, ["run", "--agent", "openclaw", "--output", str(tmp_path)])

    assert result.exit_code == 1
    assert "0/3 succeeded" in result.output
    assert "All 3 instance(s) failed" in result.output


def test_run_exits_zero_for_partial_success(tmp_path):
    report = RunReport(
        succeeded=1,
        failed=2,
        total=3,
        instance_ids=["inst-1", "inst-2", "inst-3"],
        metadata_path=tmp_path / "run" / "run_metadata.json",
    )

    with patch("swe_runner.cli_commands.RunSession") as mock_session_cls:
        mock_session_cls.return_value.execute.return_value = report

        result = runner.invoke(app, ["run", "--agent", "openclaw", "--output", str(tmp_path)])

    assert result.exit_code == 0
    assert "1/3 succeeded" in result.output
    assert "instance(s) failed" not in result.output


def test_run_exits_zero_with_message_when_nothing_to_process(tmp_path):
    report = RunReport(
        succeeded=0,
        failed=0,
        total=0,
        instance_ids=[],
        metadata_path=None,
    )

    with patch("swe_runner.cli_commands.RunSession") as mock_session_cls:
        mock_session_cls.return_value.execute.return_value = report

        result = runner.invoke(app, ["run", "--agent", "openclaw", "--output", str(tmp_path)])

    assert result.exit_code == 0
    assert "No instances to process" in result.output



def _write_token_store(profiles_root: Path, instance_id: str, *, aggregate_input: int) -> None:
    """Create one profile holding a two-turn transcript, in the layout OpenClaw uses."""
    import json as json_mod
    import sqlite3

    store = profiles_root / instance_id / "agents" / instance_id / "agent" / "openclaw-agent.sqlite"
    store.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(store)
    with connection:
        connection.execute("CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, event_json TEXT)")
        connection.execute("CREATE TABLE trajectory_runtime_events (event_json TEXT)")
        for seq in (1, 2):
            connection.execute(
                "INSERT INTO transcript_events VALUES (?, ?, ?)",
                (
                    "s1",
                    seq,
                    json_mod.dumps({"message": {"role": "assistant", "usage": {"input": 50, "output": 5, "cacheRead": 500}}}),
                ),
            )
        connection.execute(
            "INSERT INTO trajectory_runtime_events VALUES (?)",
            (
                json_mod.dumps(
                    {
                        "type": "model.completed",
                        "data": {"usage": {"input": aggregate_input, "output": 10, "cacheRead": 1000}},
                    }
                ),
            ),
        )
    connection.close()


def test_token_report_writes_totals_and_the_metric_definition(tmp_path: Path) -> None:
    import json as json_mod

    profiles_root = tmp_path / "openclaw-profiles"
    _write_token_store(profiles_root, "instance-a", aggregate_input=100)
    report_path = tmp_path / "reports" / "report.json"

    result = runner.invoke(
        app,
        ["token-report", "--profiles-dir", str(profiles_root), "--arm", "a-baseline", "--output", str(report_path)],
    )

    assert result.exit_code == 0, result.output
    report = json_mod.loads(report_path.read_text(encoding="utf-8"))
    assert report["arm"] == "a-baseline"
    assert report["totals"]["requests"] == 2
    assert report["totals"]["prompt_tokens"] == 1100
    assert "requests" in report["metric_definition"]["note"]
    assert "requests" in result.output, "prompt volume must never be printed without the round count"


@pytest.mark.parametrize("alias", ["direct", "hardlink", "symlink"])
def test_token_report_preserves_input_stores(tmp_path: Path, alias: str) -> None:
    profiles = tmp_path / "profiles"
    _write_token_store(profiles, "first", aggregate_input=100)
    _write_token_store(profiles, "second", aggregate_input=100)
    store = next((profiles / "second").rglob("openclaw-agent.sqlite"))
    previous = store.read_bytes()
    output = tmp_path / "report.json"
    if alias == "direct":
        output = store
    elif alias == "hardlink":
        output.hardlink_to(store)
    else:
        try:
            output.symlink_to(store)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

    result = runner.invoke(app, ["token-report", "--profiles-dir", str(profiles), "--arm", "a", "-o", str(output)])

    assert result.exit_code == 1
    assert "input SQLite store" in result.output
    assert store.read_bytes() == previous
    assert output.samefile(store)


@pytest.mark.parametrize("failure", ["serialize", "flush", "replace"])
def test_token_report_preserves_previous_report_on_io_error(tmp_path: Path, failure: str) -> None:
    profiles = tmp_path / "profiles"
    _write_token_store(profiles, "case", aggregate_input=100)
    reports = tmp_path / "reports"
    reports.mkdir()
    output = reports / "report.json"
    previous = b'{"previous": true}\n'
    output.write_bytes(previous)

    target = {"serialize": "json.dump", "flush": "os.fsync", "replace": "os.replace"}[failure]
    with patch(target, side_effect=OSError("simulated I/O failure")):
        result = runner.invoke(app, ["token-report", "--profiles-dir", str(profiles), "--arm", "a", "-o", str(output)])

    assert result.exit_code == 1
    assert "simulated I/O failure" in result.output
    assert output.read_bytes() == previous
    assert list(reports.iterdir()) == [output]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_token_report_rejects_nonfinite_floats(tmp_path: Path, value: float) -> None:
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    output = tmp_path / "report.json"
    previous = b'{"previous": true}\n'
    output.write_bytes(previous)
    report = {"profiles_root": str(profiles), "totals": {"prompt_tokens": value}}

    with patch("swe_runner.cli.build_usage_report", return_value=report):
        result = runner.invoke(app, ["token-report", "--profiles-dir", str(profiles), "--arm", "a", "-o", str(output)])

    assert isinstance(result.exception, ValueError)
    assert output.read_bytes() == previous


def test_token_report_replaces_existing_report(tmp_path: Path) -> None:
    profiles = tmp_path / "profiles"
    _write_token_store(profiles, "case", aggregate_input=100)
    output = tmp_path / "report.json"
    output.write_text("old report", encoding="utf-8")
    previous_mode = output.stat().st_mode

    result = runner.invoke(app, ["token-report", "--profiles-dir", str(profiles), "--arm", "a", "-o", str(output)])

    assert result.exit_code == 0, result.output
    assert json.loads(output.read_text(encoding="utf-8"))["totals"]["requests"] == 2
    assert output.stat().st_mode == previous_mode


def test_token_report_fails_when_the_two_readings_disagree(tmp_path: Path) -> None:
    """A schema drift must break the run instead of shipping a plausible number."""
    import json as json_mod

    profiles_root = tmp_path / "openclaw-profiles"
    _write_token_store(profiles_root, "instance-a", aggregate_input=999)
    report_path = tmp_path / "report.json"

    result = runner.invoke(
        app,
        ["token-report", "--profiles-dir", str(profiles_root), "--arm", "c-headroom", "--output", str(report_path)],
    )

    assert result.exit_code == 1
    assert "disagrees" in result.output
    report = json_mod.loads(report_path.read_text(encoding="utf-8"))
    assert report["totals"]["instances_with_disagreeing_aggregate"] == ["instance-a"]


def test_token_report_preserves_previous_report_when_profiles_root_is_empty(tmp_path: Path) -> None:
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    output = tmp_path / "report.json"
    previous = b'{"totals": {"instances": 1}}'
    output.write_bytes(previous)

    result = runner.invoke(app, ["token-report", "--profiles-dir", str(profiles), "--arm", "a", "-o", str(output)])

    assert result.exit_code == 1
    assert "no profiles" in result.output
    assert output.read_bytes() == previous


def test_token_report_fails_on_a_missing_profiles_root(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "token-report",
            "--profiles-dir",
            str(tmp_path / "never-ran"),
            "--arm",
            "a-baseline",
            "--output",
            str(tmp_path / "report.json"),
        ],
    )

    assert result.exit_code == 1
    assert "profiles root not found" in result.output


@pytest.mark.parametrize("field", ["input", "output", "cacheRead"])
@pytest.mark.parametrize("value", [None, "missing"])
def test_token_report_refuses_missing_billing_fields(tmp_path: Path, field: str, value: object) -> None:
    import json
    import sqlite3

    profiles = tmp_path / "profiles"
    _write_token_store(profiles, "case", aggregate_input=100)
    store = profiles / "case" / "agents" / "case" / "agent" / "openclaw-agent.sqlite"
    with sqlite3.connect(store) as connection:
        for table in ("transcript_events", "trajectory_runtime_events"):
            rows = connection.execute(f"SELECT rowid, event_json FROM {table}").fetchall()
            for rowid, raw in rows:
                event = json.loads(raw)
                usage = event["message"]["usage"] if table == "transcript_events" else event["data"]["usage"]
                if value == "missing":
                    usage.pop(field)
                else:
                    usage[field] = value
                connection.execute(f"UPDATE {table} SET event_json=? WHERE rowid=?", (json.dumps(event), rowid))
    output = tmp_path / "report.json"
    result = runner.invoke(app, ["token-report", "--profiles-dir", str(profiles), "--arm", "a", "--output", str(output)])
    assert result.exit_code == 1
    assert "billing field" in result.output
    assert not output.exists()


@pytest.mark.parametrize("bad_arm", ["", "   ", "\t", "a\nb", "a\x00b", "a\x7fb", "a\u0085b", "a\u009fb"])
def test_token_report_rejects_invalid_arm_before_scanning(tmp_path: Path, bad_arm: str) -> None:
    profiles = tmp_path / "profiles"
    _write_token_store(profiles, "case", aggregate_input=100)
    output = tmp_path / "report.json"
    previous = b'{"keep": true}\n'
    output.write_bytes(previous)
    with patch("swe_runner.cli.build_usage_report") as mock_build:
        result = runner.invoke(
            app, ["token-report", "--profiles-dir", str(profiles), "--arm", bad_arm, "--output", str(output)]
        )
    assert result.exit_code == 1
    assert "Invalid --arm:" in result.output
    mock_build.assert_not_called()
    assert output.read_bytes() == previous


@pytest.mark.parametrize("arm_label", ["实验-A", "café-β", "arm-🚀"])
def test_token_report_preserves_printable_unicode_arm(tmp_path: Path, arm_label: str) -> None:
    profiles = tmp_path / "profiles"
    _write_token_store(profiles, "case", aggregate_input=100)
    output = tmp_path / "report.json"
    result = runner.invoke(
        app, ["token-report", "--profiles-dir", str(profiles), "--arm", arm_label, "--output", str(output)]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(output.read_text(encoding="utf-8"))["arm"] == arm_label


@pytest.mark.parametrize(
    ("profiles_arg", "output_arg", "expected_flag"),
    [
        ("", "report.json", "--profiles-dir"),
        ("   ", "report.json", "--profiles-dir"),
        ("profiles\x00bad", "report.json", "--profiles-dir"),
        ("profiles", "", "--output"),
        ("profiles", "   ", "--output"),
        ("profiles", "report\x00.json", "--output"),
    ],
)
def test_token_report_rejects_blank_or_nul_paths_before_scanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profiles_arg: str, output_arg: str, expected_flag: str
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_token_store(tmp_path / "profiles", "case", aggregate_input=100)
    with patch("swe_runner.cli.build_usage_report") as mock_build:
        result = runner.invoke(
            app, ["token-report", "--profiles-dir", profiles_arg, "--arm", "a-baseline", "--output", output_arg]
        )
    assert result.exit_code == 1
    assert f"Invalid {expected_flag}:" in result.output
    mock_build.assert_not_called()


def test_token_report_rejects_directory_output_before_scanning(tmp_path: Path) -> None:
    profiles = tmp_path / "profiles"
    _write_token_store(profiles, "case", aggregate_input=100)
    output_dir = tmp_path / "existing-dir"
    output_dir.mkdir()
    with patch("swe_runner.cli.build_usage_report") as mock_build:
        result = runner.invoke(
            app, ["token-report", "--profiles-dir", str(profiles), "--arm", "a-baseline", "--output", str(output_dir)]
        )
    assert result.exit_code == 1
    assert "not a regular file" in result.output
    mock_build.assert_not_called()


@pytest.mark.parametrize("blank_home", ["", "   "])
@pytest.mark.parametrize("platform_name", ["posix", "nt"])
def test_token_report_rejects_tilde_paths_when_home_is_blank(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blank_home: str, platform_name: str
) -> None:
    import swe_runner.cli_commands as cli_commands

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_commands.os, "name", platform_name)
    monkeypatch.setenv("HOME", blank_home)
    monkeypatch.setenv("USERPROFILE", blank_home)
    monkeypatch.delenv("HOMEPATH", raising=False)
    for args, flag in [
        (["--profiles-dir", "~/profiles", "--arm", "a", "--output", str(tmp_path / "out.json")], "--profiles-dir"),
        (["--profiles-dir", str(tmp_path / "profiles"), "--arm", "a", "--output", "~/out.json"], "--output"),
    ]:
        with patch("swe_runner.cli.build_usage_report") as mock_build:
            result = runner.invoke(app, ["token-report", *args])
        assert result.exit_code == 1
        assert f"Invalid {flag}:" in result.output
        assert "cannot expand home directory" in result.output
        mock_build.assert_not_called()


def test_token_report_preserves_dot_slash_tilde_and_literal_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json as json_mod

    from swe_runner.cli_commands import validate_token_report_inputs

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _write_token_store(tmp_path / "~" / "profiles", "case-a", aggregate_input=100)
    result = runner.invoke(
        app, ["token-report", "--profiles-dir", "./~/profiles", "--arm", "a-baseline", "--output", "./~/report.json"]
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "~" / "report.json").is_file() and not (home / "report.json").exists()
    assert json_mod.loads((tmp_path / "~" / "report.json").read_text(encoding="utf-8"))["arm"] == "a-baseline"

    monkeypatch.setenv("HOME", "")
    monkeypatch.setenv("USERPROFILE", "")
    blank_res = runner.invoke(
        app, ["token-report", "--profiles-dir", "./~/profiles", "--arm", "a-baseline", "--output", "./~/report2.json"]
    )
    assert blank_res.exit_code == 0, blank_res.output
    assert (tmp_path / "~" / "report2.json").is_file()

    spaced_profiles, _, spaced_output = validate_token_report_inputs(
        profiles_dir=" profiles ", arm="a-baseline", output=" report .json "
    )
    assert (spaced_profiles, spaced_output) == (Path(" profiles "), Path(" report .json "))


def test_token_report_prints_markup_brackets_literally_in_errors(tmp_path: Path) -> None:
    missing = tmp_path / "run[bold]1"
    result = runner.invoke(
        app, ["token-report", "--profiles-dir", str(missing), "--arm", "a-baseline", "--output", str(tmp_path / "r.json")]
    )
    assert result.exit_code == 1
    assert "run[bold]1" in result.output


def _invoke_analyze_no_side_effects(args: list[str]) -> Any:
    with (
        patch("swe_runner.cli_commands.setup_logging", side_effect=AssertionError("unexpected setup_logging")),
        patch("swe_runner.trace_extraction.plan.TraceCollectionPlan.collect", side_effect=AssertionError("unexpected collect")),
        patch("swe_runner.cli_commands._write_trace_analysis_csvs", side_effect=AssertionError("unexpected export")),
    ):
        return runner.invoke(app, ["analyze-traces", *args])


def _write_openclaw_jsonl(root: Path, case_id: str, session_id: str, input_tokens: int, *, issue_prompt: str) -> None:
    session = root / case_id / "agents" / case_id / "sessions" / f"{session_id}.jsonl"
    session.parent.mkdir(parents=True)
    rows = [
        {"type": "session", "id": session_id, "timestamp": 1000},
        {"role": "user", "content": issue_prompt, "timestamp": 1000},
        {"role": "assistant", "model": "demo", "usage": {"input": input_tokens, "output": 3}, "timestamp": 1001},
    ]
    session.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


@pytest.mark.parametrize("bad_value", ["", "   ", "bad\x00path", "bad\npath", "bad\x7fpath", "bad\u0085path"])
@pytest.mark.parametrize("flag", ["--output", "--trace-root", "--openclaw-profiles-dir", "--run-metadata"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_analyze_traces_rejects_blank_or_control_paths_before_side_effects(
    tmp_path: Path, bad_value: str, flag: str, dry_run: bool
) -> None:
    extra = ["--start", "1000"] if flag == "--openclaw-profiles-dir" else []
    base = ["--output", bad_value] if flag == "--output" else ["--output", str(tmp_path / "out"), *extra, flag, bad_value]
    res = _invoke_analyze_no_side_effects([*base, *(["--dry-run"] if dry_run else [])])
    assert res.exit_code == 1 and f"Invalid {flag}:" in res.output and not (tmp_path / "out").exists()


@pytest.mark.parametrize("dry_run", [False, True])
def test_analyze_traces_rejects_non_directory_targets_and_ancestors_before_logging(tmp_path: Path, dry_run: bool) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    out_file_traces = tmp_path / "out-file-traces"
    (out_file_traces / "analyze-traces").mkdir(parents=True)
    (out_file_traces / "analyze-traces" / "traces").write_text("file", encoding="utf-8")
    cases = [
        (["--output", str(blocker)], "--output"),
        (["--output", str(blocker / "nested")], "--output"),
        (["--output", str(out_file_traces)], "--output"),
        (["--output", str(tmp_path / "o1"), "--trace-root", str(blocker)], "--trace-root"),
        (["--output", str(tmp_path / "o2"), "--trace-root", str(blocker / "sub")], "--trace-root"),
        (["--output", str(tmp_path / "o3"), "--start", "1000", "--openclaw-profiles-dir", str(blocker)], "--openclaw-profiles-dir"),
    ]
    for extra, flag in cases:
        res = _invoke_analyze_no_side_effects([*extra, *(["--dry-run"] if dry_run else [])])
        assert res.exit_code == 1 and f"Invalid {flag}:" in res.output
    assert not (out_file_traces / "analyze-traces" / "swe-runner.analyze-traces.log").exists()


@pytest.mark.parametrize("blank_home", ["", "   "])
@pytest.mark.parametrize("platform_name", ["posix", "nt"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_analyze_traces_rejects_tilde_paths_when_home_is_blank(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blank_home: str, platform_name: str, dry_run: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "name", platform_name)
    monkeypatch.setenv("HOME", blank_home)
    monkeypatch.setenv("USERPROFILE", blank_home)
    monkeypatch.delenv("HOMEPATH", raising=False)
    out = str(tmp_path / "out")
    for extra, flag in [
        (["--output", "~/out"], "--output"),
        (["--output", out, "--trace-root", "~/traces"], "--trace-root"),
        (["--output", out, "--start", "1000", "--openclaw-profiles-dir", "~/profiles"], "--openclaw-profiles-dir"),
        (["--output", out, "--run-metadata", "~/run_metadata.json"], "--run-metadata"),
    ]:
        res = _invoke_analyze_no_side_effects([*extra, *(["--dry-run"] if dry_run else [])])
        assert res.exit_code == 1 and f"Invalid {flag}:" in res.output and "cannot expand home directory" in res.output


def test_analyze_traces_preserves_dot_slash_tilde_spaces_and_validates_collection_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from swe_runner.trace_extraction import ExtractionError
    from swe_runner.trace_extraction.openclaw_jsonl import iter_openclaw_jsonl_traces

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _write_openclaw_jsonl(tmp_path / "~" / "profiles", "case-1", "s1", 11, issue_prompt="Issue ID: repo__case-1")
    args = ["analyze-traces", "--start", "900", "--end", "1100", "--openclaw-profiles-dir", "./~/profiles", "--trace-root", "./~/traces", "--output", "./~/out"]
    assert runner.invoke(app, args).exit_code == 0
    assert (tmp_path / "~" / "out" / "analyze-traces" / "trace_summary.csv").is_file()
    assert not (home / "out").exists() and not (home / "traces").exists()

    meta = tmp_path / "run_metadata.json"
    meta.write_text(json.dumps({"started_at_ns": 1, "ended_at_ns": 2, "instance_ids": ["case-1"], "session_ids": {"case-1": "s1"}, "openclaw_profile_dirs": {"case-1": "./~/profiles/case-1"}}), encoding="utf-8")
    assert runner.invoke(app, ["analyze-traces", "--run-metadata", str(meta), "--output", str(tmp_path / "ok-out")]).exit_code == 0
    assert ",11," in (tmp_path / "ok-out" / "analyze-traces" / "trace_details" / "case-1.csv").read_text(encoding="utf-8")

    spaced = json.loads(runner.invoke(app, ["analyze-traces", "--dry-run", "--output", " spaced out ", "--trace-root", " spaced traces "]).output)
    assert spaced["trace_root"] == str(Path(" spaced traces "))
    assert spaced["planned_report_paths"]["summary_csv"] == str(Path(" spaced out ") / "analyze-traces" / "trace_summary.csv")

    monkeypatch.setenv("HOME", "")
    monkeypatch.setenv("USERPROFILE", "")
    monkeypatch.delenv("HOMEPATH", raising=False)
    preview = json.loads(runner.invoke(app, [*args, "--dry-run"]).output)
    assert preview["trace_root"] == str(tmp_path / "~" / "traces")
    assert preview["collection_plan"]["profiles_root"] == str(tmp_path / "~" / "profiles")

    for bad_dir in ("~/profiles/case-1", "", "   ", "bad\u0085dir"):
        meta.write_text(json.dumps({"started_at_ns": 1, "ended_at_ns": 2, "instance_ids": ["case-1"], "session_ids": {"case-1": "s1"}, "openclaw_profile_dirs": {"case-1": bad_dir}}), encoding="utf-8")
        for extra in ([], ["--dry-run"]):
            bad_res = _invoke_analyze_no_side_effects(["--run-metadata", str(meta), "--output", str(tmp_path / "bad-out"), *extra])
            assert bad_res.exit_code == 1 and "openclaw_profile_dirs" in bad_res.output
    assert not (tmp_path / "bad-out").exists()

    for root_arg, dirs_arg in [("", None), ("bad\u0085root", None), ("~/missing-home", None), (None, [""]), (None, ["~/missing-home"])]:
        with pytest.raises(ExtractionError):
            iter_openclaw_jsonl_traces(profiles_root=root_arg, profile_dirs=dirs_arg, start_ns=0, end_ns=10)
    direct = iter_openclaw_jsonl_traces(profiles_root="./~/profiles", start_ns=0, end_ns=10**20, session_ids={"s1"})
    assert len(direct) == 1 and direct[0]["session_id"] == "s1"


@pytest.mark.parametrize("blocker", ["trace_metrics", "trace_details", "trace_summary.csv", "readonly", "lock"])
def test_rejected_collection_leaves_one_execution_after_retry(tmp_path: Path, blocker: str) -> None:
    profiles = tmp_path / "profiles"
    session = profiles / "profile/agents/case-1/sessions/session.jsonl"
    session.parent.mkdir(parents=True)
    record = {"role": "assistant", "content": "done", "usage": {"input": 11, "output": 2}}
    session.write_text(json.dumps({"type": "message", "message": record}) + "\n", encoding="utf-8")
    output = tmp_path / "out"
    report = output / "analyze-traces"
    report.mkdir(parents=True)
    log = report / "swe-runner.analyze-traces.log"
    log.write_bytes(b"previous log")
    args = ["analyze-traces", "--output", str(output)]
    collect = [*args, "--start", "1000", "--end", "2000", "--openclaw-profiles-dir", str(profiles)]

    if blocker == "lock":
        from swe_runner.trace_extraction.export import _lock_csv_publication

        with (report / ".trace-export.lock").open("a+b") as lock:
            _lock_csv_publication(lock, report)
            result = runner.invoke(app, collect)
        assert "already being published" in result.output
    elif blocker == "readonly":
        metrics = report / "trace_metrics"
        metrics.mkdir()
        try:
            metrics.chmod(0o555)
            if os.access(metrics, os.W_OK):
                pytest.skip("filesystem allows writes to read-only directories")
            result = runner.invoke(app, collect)
            assert "trace_metrics" in result.output
        finally:
            metrics.chmod(0o755)
    else:
        blocked = report / blocker
        if blocker.endswith(".csv"):
            blocked.mkdir()
        else:
            blocked.write_bytes(b"existing")
        result = runner.invoke(app, collect)
        assert blocker in result.output
        blocked.rename(tmp_path / "preserved")
    assert result.exit_code == 1
    assert not list(report.rglob("trace*.json"))
    assert log.read_bytes() == b"previous log"

    for command in (collect, args):
        result = runner.invoke(app, command)
        assert result.exit_code == 0, result.output
        with (report / "trace_summary.csv").open(encoding="utf-8", newline="") as stream:
            _, row = csv.reader(stream)
        assert row[:2] == ["case-1", "1"]


def test_collection_holds_export_lock_and_releases_it_on_error(tmp_path: Path) -> None:
    from swe_runner.trace_extraction import ExtractionError, write_trace_analysis_csvs

    output = tmp_path / "out"
    report = output / "analyze-traces"
    args = ["analyze-traces", "--start", "1000", "--output", str(output)]

    def fail_collection(trace_root: Path) -> None:
        with pytest.raises(ExtractionError, match="already being published"):
            write_trace_analysis_csvs(trace_root, report, trace_files=[])
        raise ExtractionError("collection failed")

    plan = SimpleNamespace(should_collect=True, collect=fail_collection)
    with patch("swe_runner.cli_commands.TraceCollectionPlan.resolve", return_value=plan):
        result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert "collection failed" in result.output
    _, summary = write_trace_analysis_csvs(tmp_path, report, trace_files=[])
    assert summary.is_file()
