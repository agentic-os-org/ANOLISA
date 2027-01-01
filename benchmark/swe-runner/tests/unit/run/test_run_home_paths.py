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

"""CLI and settings expand quoted home paths consistently across commands."""

import json
import os
import sqlite3
import sys
from collections import namedtuple
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from swe_runner.agents.env_checks import check_disk_space
from swe_runner.agents.openclaw.adapter import _resolve_openclaw_agents_text
from swe_runner.agents.openclaw.profile import OpenClawCaseProfileManager
from swe_runner.cli import app
from swe_runner.common.dataset_registry import expand_dataset_subset_home, expand_home_path, resolve_dataset_source
from swe_runner.common.models import AgentConfig, DatasetConfig, EvaluationConfig, OutputConfig, Settings
from swe_runner.run.io.output_store import RunOutputStore
from swe_runner.run.io.report import RunReport
from swe_runner.run.prompting.prompt_resources import SKILL_NAME, load_custom_prompt


@pytest.fixture
def private_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    # expanduser() uses USERPROFILE on Windows and HOME on POSIX.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OPENCLAW_CONFIG_PATH", raising=False)
    monkeypatch.chdir(tmp_path)
    return home


@pytest.mark.parametrize("field", ["skills_dir", "prompts_dir", "base_config"])
def test_agent_settings_expand_home_before_resource_resolution(private_home: Path, field: str) -> None:
    config = AgentConfig(name="openclaw", **{field: "~/guidance"})
    assert getattr(config, field) == private_home / "guidance"


def test_run_output_and_openclaw_profile_share_one_root(private_home: Path, tmp_path: Path) -> None:
    settings = Settings(output=OutputConfig(output_dir="~/outputs"))
    store = RunOutputStore(settings.output.output_dir)
    assert store.output_dir.resolve() == private_home / "outputs"
    links = tmp_path / "links"
    links.mkdir()
    profiles = OpenClawCaseProfileManager(output_dir=settings.output.output_dir, profile_link_root=links)
    profile = profiles.prepare("private-case")
    try:
        assert profile.directory.parent.parent == store.output_dir.resolve()
        assert not (tmp_path / "~").exists()
    finally:
        profiles.cleanup_link(profile)


def test_custom_prompt_and_skill_load_from_expanded_settings(private_home: Path) -> None:
    (private_home / "prompts").mkdir()
    (private_home / "prompts/private-case").write_text("private custom guidance", encoding="utf-8")
    skill = private_home / "skills" / SKILL_NAME / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("private skill guidance", encoding="utf-8")
    custom = AgentConfig(name="cosh", prompts_dir="~/prompts", per_case_prompt=True)
    assert load_custom_prompt("private-case", prompts_dir=custom.prompts_dir) == "private custom guidance"
    config = AgentConfig(name="openclaw", skills_dir="~/skills", use_skill=True)
    mode, text = _resolve_openclaw_agents_text(Settings(agent=config))
    assert mode == "skill"
    assert text and "private skill guidance" in text


def test_actual_run_cli_expands_paths_before_logging_and_session(private_home: Path) -> None:
    report = RunReport(succeeded=0, failed=0, total=0, instance_ids=[])
    with (
        patch("swe_runner.cli_commands.setup_logging") as logging,
        patch("swe_runner.run.session.RunSession.execute", autospec=True, return_value=report) as execute,
    ):
        result = CliRunner().invoke(
            app, ["run", "--agent", "cosh", "--output", "~/outputs", "--per-case-prompt", "--prompts-dir", "~/prompts"]
        )
    assert result.exit_code == 0, result.output
    assert logging.call_args.args[0] == private_home / "outputs/run"
    settings = execute.call_args.args[0]._settings
    assert settings.output.output_dir == private_home / "outputs/run"
    assert settings.agent.prompts_dir == private_home / "prompts"


@pytest.mark.parametrize("path", ["relative/path", "literal~name", "/tmp/absolute"])
def test_other_paths_and_optional_defaults_are_preserved(path: str) -> None:
    assert OutputConfig(output_dir=path).output_dir == Path(path)
    config = AgentConfig(name="cosh", skills_dir=path, prompts_dir=path, base_config=path)
    assert config.skills_dir == Path(path)
    assert config.prompts_dir == Path(path)
    assert config.base_config == Path(path)
    assert AgentConfig(name="cosh").skills_dir is None
    assert AgentConfig(name="cosh").prompts_dir is None
    assert AgentConfig(name="cosh").base_config is None


def test_run_cli_expands_instances_file_and_base_config_home_paths(private_home: Path, tmp_path: Path) -> None:
    (private_home / "ids.txt").write_text("case-1\ncase-2\n", encoding="utf-8")
    report = RunReport(succeeded=0, failed=0, total=0, instance_ids=[])
    with (
        patch("swe_runner.cli_commands.setup_logging") as logging,
        patch("swe_runner.run.session.RunSession.execute", autospec=True, return_value=report) as execute,
    ):
        result = CliRunner().invoke(
            app,
            [
                "run",
                "--agent",
                "openclaw",
                "--output",
                "~/outputs",
                "--instances-file",
                "~/ids.txt",
                "--base-config",
                "~/openclaw.json",
            ],
        )

    assert result.exit_code == 0, result.output
    assert logging.call_args.args[0] == private_home / "outputs/run"
    settings = execute.call_args.args[0]._settings
    assert settings.dataset.instance_ids == ["case-1", "case-2"]
    assert settings.agent.base_config == private_home / "openclaw.json"
    assert not (tmp_path / "~").exists()


def test_evaluate_cli_expands_predictions_and_output_home_paths(private_home: Path, tmp_path: Path) -> None:
    preds = private_home / "preds.json"
    preds.write_text(
        json.dumps({"case-1": {"instance_id": "case-1", "model_name_or_path": "cosh", "model_patch": "diff"}}),
        encoding="utf-8",
    )
    with (
        patch("swe_runner.cli_commands.setup_logging") as logging,
        patch("swe_runner.cli_commands.run_patch_evaluation") as run_eval,
    ):
        result = CliRunner().invoke(
            app,
            ["evaluate", "--predictions", "~/preds.json", "--output", "~/eval-out", "--run-id", "home-test"],
        )

    assert result.exit_code == 0, result.output
    assert logging.call_args.args[0] == private_home / "eval-out/evaluate"
    assert run_eval.call_args.args[0] == preds.resolve()
    assert run_eval.call_args.args[1] == private_home / "eval-out/evaluate"
    assert not (tmp_path / "~").exists()


def test_analyze_traces_cli_expands_home_paths_in_dry_run_and_collect(private_home: Path, tmp_path: Path) -> None:
    metadata_dir = private_home / "run-out"
    metadata_dir.mkdir()
    metadata_path = metadata_dir / "run_metadata.json"
    metadata_path.write_text(
        json.dumps({"started_at_ns": 100, "ended_at_ns": 200, "session_ids": {"case-1": "sess-1"}}),
        encoding="utf-8",
    )
    (private_home / "profiles").mkdir()

    dry_result = CliRunner().invoke(
        app,
        [
            "analyze-traces",
            "--run-metadata",
            "~/run-out/run_metadata.json",
            "--openclaw-profiles-dir",
            "~/profiles",
            "--trace-root",
            "~/traces",
            "--output",
            "~/analysis-out",
            "--dry-run",
        ],
    )
    assert dry_result.exit_code == 0, dry_result.output
    preview = json.loads(dry_result.output)
    assert preview["trace_root"] == str(private_home / "traces")
    assert preview["planned_report_paths"]["summary_csv"] == str(
        private_home / "analysis-out/analyze-traces/trace_summary.csv"
    )
    assert preview["collection_plan"]["profiles_root"] == str(private_home / "profiles")

    fake_plan = SimpleNamespace(should_collect=True, collect=lambda trace_root: [trace_root / "case-1/trace1.json"])
    with (
        patch("swe_runner.cli_commands.setup_logging") as logging,
        patch("swe_runner.cli_commands.TraceCollectionPlan.resolve", return_value=fake_plan) as resolve_plan,
        patch(
            "swe_runner.cli_commands._write_trace_analysis_csvs",
            return_value=(
                private_home / "analysis-out/analyze-traces/trace_details",
                private_home / "analysis-out/analyze-traces/trace_summary.csv",
            ),
        ) as export_csvs,
    ):
        run_result = CliRunner().invoke(
            app,
            [
                "analyze-traces",
                "--run-metadata",
                "~/run-out/run_metadata.json",
                "--openclaw-profiles-dir",
                "~/profiles",
                "--trace-root",
                "~/traces",
                "--output",
                "~/analysis-out",
            ],
        )

    assert run_result.exit_code == 0, run_result.output
    assert logging.call_args.args[0] == private_home / "analysis-out/analyze-traces"
    assert resolve_plan.call_args.kwargs["run_metadata_path"] == metadata_path
    assert resolve_plan.call_args.kwargs["openclaw_profiles_dir"] == private_home / "profiles"
    assert export_csvs.call_args.kwargs["trace_root"] == private_home / "traces"
    assert export_csvs.call_args.kwargs["output_dir"] == private_home / "analysis-out/analyze-traces"
    assert not (tmp_path / "~").exists()


def test_token_report_cli_expands_profiles_dir_and_output_home_paths(private_home: Path, tmp_path: Path) -> None:
    store = private_home / "profiles/case-a/agents/case-a/agent/openclaw-agent.sqlite"
    store.parent.mkdir(parents=True)
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("CREATE TABLE transcript_events(session_id TEXT, seq INTEGER, event_json TEXT)")
        db.execute("CREATE TABLE trajectory_runtime_events(event_json TEXT)")
        message = {"role": "assistant", "usage": {"input": 30, "output": 4, "cacheRead": 10}}
        db.execute("INSERT INTO transcript_events VALUES (?, ?, ?)", ("sess-1", 1, json.dumps({"message": message})))
        agg = {"type": "model.completed", "data": {"usage": {"input": 30, "output": 4, "cacheRead": 10}}}
        db.execute("INSERT INTO trajectory_runtime_events VALUES (?)", (json.dumps(agg),))

    result = CliRunner().invoke(
        app,
        ["token-report", "--profiles-dir", "~/profiles", "--arm", "baseline", "--output", "~/reports/token.json"],
    )

    assert result.exit_code == 0, result.output
    report_path = private_home / "reports/token.json"
    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["profiles_root"] == str(private_home / "profiles")
    assert report["totals"]["prompt_tokens"] == 40
    assert not (tmp_path / "~").exists()


def _disable_home_env(monkeypatch: pytest.MonkeyPatch, home_value: str | None) -> None:
    if home_value is None:
        monkeypatch.delenv("HOME", raising=False)
        monkeypatch.delenv("USERPROFILE", raising=False)
        monkeypatch.delenv("HOMEPATH", raising=False)
        if os.name != "nt":
            monkeypatch.setattr("pwd.getpwuid", lambda _uid: (_ for _ in ()).throw(KeyError("no passwd entry")))
    else:
        monkeypatch.setenv("HOME", home_value)
        monkeypatch.setenv("USERPROFILE", home_value)
        monkeypatch.delenv("HOMEPATH", raising=False)


@pytest.mark.parametrize("bad_path", ["", "   ", "bad\x00path"])
def test_settings_reject_blank_and_nul_paths(bad_path: str) -> None:
    with pytest.raises(ValidationError):
        OutputConfig(output_dir=bad_path)
    for field in ("skills_dir", "prompts_dir", "base_config"):
        with pytest.raises(ValidationError):
            AgentConfig(name="openclaw", **{field: bad_path})


def test_relative_dot_tilde_and_literal_spaces_are_not_expanded_or_trimmed(
    private_home: Path, tmp_path: Path
) -> None:
    relative_tilde = "./~/nested"
    expected_tilde = Path.cwd() / "~" / "nested"
    spaced = "  spaced dir/sub  "

    output_dir = OutputConfig(output_dir=relative_tilde).output_dir
    assert output_dir == expected_tilde
    assert not str(output_dir).startswith("~")
    assert output_dir.expanduser() == expected_tilde
    assert output_dir.resolve() == (tmp_path / "~" / "nested").resolve()
    assert OutputConfig(output_dir=spaced).output_dir == Path(spaced)

    for field in ("skills_dir", "prompts_dir", "base_config"):
        cfg_tilde = AgentConfig(name="openclaw", **{field: relative_tilde})
        field_path = getattr(cfg_tilde, field)
        assert field_path == expected_tilde
        assert not str(field_path).startswith("~")
        assert field_path.expanduser() == expected_tilde
        assert field_path.resolve() == (tmp_path / "~" / "nested").resolve()
        cfg_spaced = AgentConfig(name="openclaw", **{field: spaced})
        assert getattr(cfg_spaced, field) == Path(spaced)

    assert expand_dataset_subset_home("./~/cases.jsonl") == "./~/cases.jsonl"
    assert resolve_dataset_source("./~/cases.jsonl", anchor_local=True) == str((tmp_path / "~" / "cases.jsonl").resolve())
    assert expand_home_path(spaced) == Path(spaced)


def test_dot_tilde_paths_stay_under_cwd_through_profile_manager_and_loaders(
    private_home: Path, tmp_path: Path
) -> None:
    (private_home / "openclaw.json").write_text(json.dumps({"source": "home"}), encoding="utf-8")
    (private_home / "prompts").mkdir()
    (private_home / "prompts" / "literal-case").write_text("home prompt", encoding="utf-8")
    home_skill = private_home / "skills" / SKILL_NAME / "SKILL.md"
    home_skill.parent.mkdir(parents=True)
    home_skill.write_text("home skill", encoding="utf-8")

    cwd_tilde = tmp_path / "~"
    cwd_tilde.mkdir()
    (cwd_tilde / "openclaw.json").write_text(json.dumps({"source": "cwd"}), encoding="utf-8")
    (cwd_tilde / "prompts").mkdir()
    (cwd_tilde / "prompts" / "literal-case").write_text("cwd prompt", encoding="utf-8")
    cwd_skill = cwd_tilde / "skills" / SKILL_NAME / "SKILL.md"
    cwd_skill.parent.mkdir(parents=True)
    cwd_skill.write_text("cwd skill", encoding="utf-8")

    settings = Settings(
        output=OutputConfig(output_dir="./~/out"),
        agent=AgentConfig(
            name="openclaw",
            base_config="./~/openclaw.json",
            prompts_dir="./~/prompts",
            per_case_prompt=True,
        ),
    )
    expected_out = (tmp_path / "~" / "out").resolve()
    store = RunOutputStore(settings.output.output_dir)
    assert store.output_dir.resolve() == expected_out

    links = tmp_path / "links"
    links.mkdir()
    profiles = OpenClawCaseProfileManager(
        output_dir=settings.output.output_dir,
        base_config_path=settings.agent.base_config,
        profile_link_root=links,
    )
    assert profiles._output_dir == expected_out
    assert profiles._output_dir != (private_home / "out").resolve()
    copied_cfg = tmp_path / "copied-openclaw.json"
    profiles._copy_base_config(copied_cfg)
    assert json.loads(copied_cfg.read_text(encoding="utf-8")) == {"source": "cwd"}
    assert not (private_home / "out").exists()

    assert load_custom_prompt("literal-case", prompts_dir=settings.agent.prompts_dir) == "cwd prompt"
    skill_cfg = AgentConfig(name="openclaw", skills_dir="./~/skills", use_skill=True)
    mode, text = _resolve_openclaw_agents_text(Settings(agent=skill_cfg))
    assert mode == "skill"
    assert text and "cwd skill" in text and "home skill" not in text

    DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
    probed: list[str] = []

    def fake_disk_usage(path: str) -> object:
        probed.append(path)
        return DiskUsage(10**11, 10**10, 9 * 10**10)

    with patch("shutil.disk_usage", side_effect=fake_disk_usage):
        check_disk_space(min_gb=1.0, path=settings.output.output_dir)
    assert len(probed) == 1
    assert Path(probed[0]).resolve() == cwd_tilde.resolve()


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation requires platform privileges")
def test_dot_tilde_output_writes_openclaw_profile_under_cwd_not_home(private_home: Path, tmp_path: Path) -> None:
    (private_home / "openclaw.json").write_text(json.dumps({"source": "home"}), encoding="utf-8")
    cwd_tilde = tmp_path / "~"
    cwd_tilde.mkdir()
    (cwd_tilde / "openclaw.json").write_text(json.dumps({"source": "cwd"}), encoding="utf-8")

    settings = Settings(
        output=OutputConfig(output_dir="./~/out"),
        agent=AgentConfig(name="openclaw", base_config="./~/openclaw.json"),
    )
    expected_out = (tmp_path / "~" / "out").resolve()
    links = tmp_path / "links"
    links.mkdir()
    profiles = OpenClawCaseProfileManager(
        output_dir=settings.output.output_dir,
        base_config_path=settings.agent.base_config,
        profile_link_root=links,
    )
    profile = profiles.prepare("literal-case")
    try:
        assert profile.directory.parent.parent == expected_out
        assert profile.directory.is_dir()
        assert json.loads(profile.config_path.read_text(encoding="utf-8")) == {"source": "cwd"}
        assert not (private_home / "out").exists()
    finally:
        profiles.cleanup_link(profile)


@pytest.mark.parametrize("home_value", ["", "   ", None])
def test_settings_and_dataset_reject_tilde_when_home_is_blank_or_unavailable(
    monkeypatch: pytest.MonkeyPatch, home_value: str | None
) -> None:
    _disable_home_env(monkeypatch, home_value)

    with pytest.raises(ValidationError, match="home directory is unavailable"):
        OutputConfig(output_dir="~/outputs")
    for field in ("skills_dir", "prompts_dir", "base_config"):
        with pytest.raises(ValidationError, match="home directory is unavailable"):
            AgentConfig(name="openclaw", **{field: "~/guidance"})
    with pytest.raises(ValidationError, match="home directory is unavailable"):
        DatasetConfig(subset="~/cases.jsonl")
    with pytest.raises(ValidationError, match="home directory is unavailable"):
        EvaluationConfig(subset="~/cases.jsonl")
    with pytest.raises(ValueError, match="home directory is unavailable"):
        resolve_dataset_source("~/cases.jsonl", anchor_local=True)


def test_cli_run_and_evaluate_reject_tilde_subset_with_blank_home_before_logging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _disable_home_env(monkeypatch, "")
    run_out = tmp_path / "run-out"
    run_log = run_out / "run" / "swe-runner.run.log"
    run_log.parent.mkdir(parents=True)
    run_log.write_text("prior run log\n", encoding="utf-8")

    with (
        patch("swe_runner.cli_commands.setup_logging") as mock_logging,
        patch("swe_runner.cli_commands.RunSession") as mock_session,
    ):
        run_result = CliRunner().invoke(
            app, ["run", "--agent", "cosh", "--subset", "~/cases.jsonl", "--output", str(run_out)]
        )
    assert run_result.exit_code == 1
    assert "Invalid --subset" in run_result.output
    mock_logging.assert_not_called()
    mock_session.assert_not_called()
    assert run_log.read_text(encoding="utf-8") == "prior run log\n"

    preds = tmp_path / "preds.json"
    preds.write_text("{}", encoding="utf-8")
    eval_out = tmp_path / "eval-out"
    with (
        patch("swe_runner.cli_commands.setup_logging") as mock_eval_logging,
        patch("swe_runner.cli_commands.run_patch_evaluation") as mock_eval,
    ):
        eval_result = CliRunner().invoke(
            app,
            ["evaluate", "--predictions", str(preds), "--subset", "~/cases.jsonl", "--output", str(eval_out)],
        )
    assert eval_result.exit_code == 1
    assert "Invalid --subset" in eval_result.output
    mock_eval_logging.assert_not_called()
    mock_eval.assert_not_called()
    assert not eval_out.exists()
