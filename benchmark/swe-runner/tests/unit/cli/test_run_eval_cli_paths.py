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

"""Path validation tests for `swe-runner run`, `evaluate`, and shared models."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from datasets import Dataset
from pydantic import ValidationError
from typer.testing import CliRunner

from swe_runner import cli_commands
from swe_runner.cli import app
from swe_runner.cli_commands import (
    CommandUsageError,
    build_run_settings,
    evaluate_patches_command,
    validate_token_report_inputs,
)
from swe_runner.common.dataset_registry import expand_home_path, resolve_dataset_source
from swe_runner.common.models import AgentConfig, DatasetConfig, EvaluationConfig, OutputConfig
from swe_runner.run.io.report import RunReport

runner = CliRunner()


def _write_preds(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "d"}}), encoding="utf-8")


def _invoke_guarded(args: list[str]):
    with (
        patch("swe_runner.cli_commands.setup_logging", side_effect=AssertionError("unexpected setup_logging")),
        patch("swe_runner.cli_commands.RunSession", side_effect=AssertionError("unexpected RunSession")),
        patch("swe_runner.cli_commands.run_patch_evaluation", side_effect=AssertionError("unexpected eval")),
    ):
        return runner.invoke(app, args)


@pytest.mark.parametrize("bad", ["", "   ", "bad\x00p", "bad\np", "bad\x7fp", "bad\u0085p"])
@pytest.mark.parametrize("flag", ["--output", "--instances-file", "--skills-dir", "--prompts-dir", "--base-config"])
def test_run_rejects_blank_and_control_paths_before_side_effects(tmp_path: Path, bad: str, flag: str) -> None:
    out = tmp_path / "existing"
    run_log = out / "run" / "swe-runner.run.log"
    run_log.parent.mkdir(parents=True)
    run_log.write_text("keep\n", encoding="utf-8")
    args = ["run", "--agent", "openclaw", "--output", bad] if flag == "--output" else ["run", "--agent", "openclaw", "--output", str(out), flag, bad]
    res = _invoke_guarded(args)
    assert res.exit_code == 1 and f"Invalid {flag}:" in res.output and run_log.read_text(encoding="utf-8") == "keep\n"


def test_run_and_evaluate_reject_target_mismatches_and_bad_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blocker, existing_dir, preds = tmp_path / "blocker", tmp_path / "dir", tmp_path / "preds.json"
    blocker.write_text("f", encoding="utf-8")
    existing_dir.mkdir()
    _write_preds(preds)
    out_file_run, out_file_eval, eval_out = tmp_path / "o-run", tmp_path / "o-eval", tmp_path / "keep-eval"
    out_file_run.mkdir()
    (out_file_run / "run").write_text("f", encoding="utf-8")
    out_file_eval.mkdir()
    (out_file_eval / "evaluate").write_text("f", encoding="utf-8")
    eval_log = eval_out / "evaluate" / "swe-runner.evaluate.log"
    eval_log.parent.mkdir(parents=True)
    eval_log.write_text("keep\n", encoding="utf-8")
    o = str(tmp_path / "o")
    for args, expected in [
        (["run", "--agent", "openclaw", "--output", str(blocker)], "Invalid --output:"),
        (["run", "--agent", "openclaw", "--output", str(blocker / "sub")], "Invalid --output:"),
        (["run", "--agent", "openclaw", "--output", str(out_file_run)], "Invalid --output:"),
        (["run", "--agent", "openclaw", "--output", o, "--skills-dir", str(blocker)], "Invalid --skills-dir:"),
        (["run", "--agent", "openclaw", "--output", o, "--prompts-dir", str(blocker / "s")], "Invalid --prompts-dir:"),
        (["run", "--agent", "openclaw", "--output", o, "--base-config", str(existing_dir)], "Invalid --base-config:"),
        (["run", "--agent", "openclaw", "--output", o, "--base-config", f"{tmp_path / 'c.json'}{os.sep}"], "Invalid --base-config:"),
        (["run", "--agent", "openclaw", "--output", o, "--base-config", str(blocker / "c.json")], "Invalid --base-config:"),
        (["run", "--agent", "openclaw", "--output", o, "--instances-file", f"{tmp_path / 'ids.txt'}{os.sep}"], "Cannot read --instances-file"),
        (["run", "--agent", "openclaw", "--output", o, "--instances-file", str(blocker / "ids.txt")], "Invalid --instances-file:"),
        (["evaluate", "--predictions", "", "--output", str(eval_out)], "Invalid --predictions:"),
        (["evaluate", "--predictions", "bad\u0085p.json", "--output", str(eval_out)], "Invalid --predictions:"),
        (["evaluate", "--predictions", str(existing_dir), "--output", str(eval_out)], "Invalid --predictions:"),
        (["evaluate", "--predictions", f"{preds}{os.sep}", "--output", str(eval_out)], "Invalid --predictions:"),
        (["evaluate", "--predictions", str(blocker / "p.json"), "--output", str(eval_out)], "Invalid --predictions:"),
        (["evaluate", "--predictions", str(preds), "--output", ""], "Invalid --output:"),
        (["evaluate", "--predictions", str(preds), "--output", "bad\x7fo"], "Invalid --output:"),
        (["evaluate", "--predictions", str(preds), "--output", str(blocker)], "Invalid --output:"),
        (["evaluate", "--predictions", str(preds), "--output", str(out_file_eval)], "Invalid --output:"),
    ]:
        res = _invoke_guarded(args)
        assert res.exit_code == 1 and expected in res.output
    assert eval_log.read_text(encoding="utf-8") == "keep\n"
    for bad_home in ("", "   ", "bad\u0085home"):
        monkeypatch.setenv("HOME", bad_home)
        monkeypatch.setenv("USERPROFILE", bad_home)
        monkeypatch.delenv("HOMEPATH", raising=False)
        for args, flag in [
            (["run", "--agent", "openclaw", "--output", "~/out"], "--output"),
            (["run", "--agent", "openclaw", "--output", o, "--instances-file", "~/ids.txt"], "--instances-file"),
            (["run", "--agent", "openclaw", "--output", o, "--skills-dir", "~/skills"], "--skills-dir"),
            (["run", "--agent", "openclaw", "--output", o, "--prompts-dir", "~/prompts"], "--prompts-dir"),
            (["run", "--agent", "openclaw", "--output", o, "--base-config", "~/cfg.json"], "--base-config"),
            (["evaluate", "--predictions", "~/preds.json", "--output", o], "--predictions"),
            (["evaluate", "--predictions", str(preds), "--output", "~/eval-out"], "--output"),
        ]:
            res = _invoke_guarded(args)
            assert res.exit_code == 1 and f"Invalid {flag}:" in res.output and "cannot expand home directory" in res.output


@pytest.mark.parametrize("option", ["--instances-file", "--base-config", "--subset"])
def test_run_preserves_inputs_that_alias_log(tmp_path: Path, option: str) -> None:
    log = tmp_path / "run" / "swe-runner.run.log"
    log.parent.mkdir()
    source = log if option == "--instances-file" else tmp_path / "input.json"
    source.write_text("case-1\n" if source == log else "{}", encoding="utf-8")
    if source != log:
        log.hardlink_to(source)
    before = source.read_bytes()
    result = _invoke_guarded(["run", "--agent", "openclaw", "--output", str(tmp_path), option, str(source)])
    assert result.exit_code == 1
    assert option in result.output and log.name in result.output
    assert source.read_bytes() == before


@pytest.mark.parametrize("name", ["preds.json", "run_metadata.json", "results/case.json", "results/team/case.json"])
@pytest.mark.parametrize("option", ["--instances-file", "--base-config", "--subset"])
@pytest.mark.parametrize("alias", ["direct", "symlink", "hardlink"])
def test_run_preserves_inputs_that_alias_saved_outputs(tmp_path: Path, name: str, option: str, alias: str) -> None:
    target = tmp_path / "run" / name
    target.parent.mkdir(parents=True)
    target.write_bytes(b"case-1\n" if option == "--instances-file" else b'{"instance_id":"case"}')
    source = tmp_path / "source.json"
    if alias == "direct":
        source = target
    elif alias == "symlink":
        source.symlink_to(target)
    else:
        source.hardlink_to(target)
    log = tmp_path / "run" / "swe-runner.run.log"
    log.write_bytes(b"previous log")
    before = source.read_bytes()
    result = _invoke_guarded(["run", "--agent", "openclaw", "--output", str(tmp_path), option, str(source)])
    assert result.exit_code == 1
    assert option in result.output and target.name in result.output
    assert source.read_bytes() == target.read_bytes() == before
    assert log.read_bytes() == b"previous log"


def test_run_checks_result_extension_aliases_on_the_host_filesystem(tmp_path: Path) -> None:
    target = tmp_path / "run" / "results" / "case.json"
    target.parent.mkdir(parents=True)
    source = target.with_suffix(".JSON")
    source.write_bytes(b"case\n")
    args = ["run", "--agent", "cosh", "--output", str(tmp_path), "--instances-file", str(source)]
    with patch.object(cli_commands, "setup_logging") as logging, patch.object(cli_commands, "RunSession") as session:
        result = runner.invoke(app, args)
    if target.exists():
        assert result.exit_code == 1 and "--instances-file" in result.output
        logging.assert_not_called()
        session.assert_not_called()
    else:
        assert result.exit_code == 0, result.output
        session.return_value.execute.assert_called_once()


@pytest.mark.parametrize("name", ["swe-runner.run.log", "preds.json", "run_metadata.json"])
@pytest.mark.parametrize("source", ["env", "state", "home", "default"])
def test_run_protects_implicit_openclaw_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, source: str
) -> None:
    run = tmp_path / "run"
    run.mkdir()
    log = run / "swe-runner.run.log"
    log.write_bytes(b"previous log")
    target = run / name
    target.write_bytes(b"{}")
    for key in ("OPENCLAW_CONFIG_PATH", "OPENCLAW_STATE_DIR", "OPENCLAW_HOME"):
        monkeypatch.delenv(key, raising=False)
    if source == "env":
        monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(target))
    else:
        state = tmp_path / ".openclaw"
        state.mkdir()
        config = state / "openclaw.json"
        if source == "default":
            monkeypatch.setenv("HOME", str(tmp_path))
            monkeypatch.setenv("USERPROFILE", str(tmp_path))
            config.hardlink_to(target)
        else:
            monkeypatch.setenv("OPENCLAW_STATE_DIR" if source == "state" else "OPENCLAW_HOME", str(state))
            config.symlink_to(target)

    before = log.read_bytes()
    with patch.object(cli_commands.RunOutputStore, "check_resume") as resume:
        result = _invoke_guarded(["run", "--agent", "openclaw", "--output", str(tmp_path)])
    assert result.exit_code == 1
    assert "OpenClaw" in result.output and name in result.output
    resume.assert_not_called()
    assert target.read_bytes() == b"{}"
    assert log.read_bytes() == before


@pytest.mark.parametrize("agent", ["openclaw", "cosh"])
def test_run_ignores_unselected_openclaw_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str) -> None:
    log = tmp_path / "run" / "swe-runner.run.log"
    log.parent.mkdir()
    log.write_bytes(b"previous log")
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(log))
    args = ["run", "--agent", agent, "--output", str(tmp_path)]
    if agent == "openclaw":
        selected = tmp_path / "config.json"
        selected.write_bytes(b"{}")
        args.extend(["--base-config", str(selected)])
    with patch.object(cli_commands, "setup_logging"), patch.object(cli_commands, "RunSession") as session:
        result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    session.return_value.execute.assert_called_once()


def test_run_reports_invalid_implicit_config_before_logging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "bad\npath")
    result = _invoke_guarded(["run", "--agent", "openclaw", "--output", str(tmp_path)])
    assert result.exit_code == 1
    assert "OPENCLAW_CONFIG_PATH" in result.output and "control characters" in result.output
    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize("name", ["preds.json", "results/team/case.json"])
def test_run_allows_an_instance_list_with_a_reserved_basename_elsewhere(tmp_path: Path, name: str) -> None:
    target = tmp_path / "run" / name
    source = tmp_path / target.name
    source.write_bytes(b"case-1\n")
    if name == "preds.json":
        _write_preds(target)
    else:
        target.parent.mkdir(parents=True)
        target.write_bytes(b'{"instance_id":"team/case"}')
    args = ["run", "--agent", "cosh", "--output", str(tmp_path), "--instances-file", str(source)]
    with patch.object(cli_commands, "setup_logging"), patch.object(cli_commands, "RunSession") as session:
        result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    session.return_value.execute.assert_called_once()


@pytest.mark.parametrize("source", ["trace", "reverse", "session", "metadata"])
def test_analysis_preserves_discovered_inputs(tmp_path: Path, source: str) -> None:
    log = tmp_path / "analyze-traces" / "swe-runner.analyze-traces.log"
    log.parent.mkdir()
    summary = log.parent / "trace_summary.csv"
    summary.write_bytes(b"previous")
    args = ["analyze-traces", "--output", str(tmp_path)]
    if source in {"trace", "reverse"}:
        path = tmp_path / "traces/case/trace1.json"
        args.extend(["--trace-root", str(tmp_path / "traces")])
        data = b'{"total_input_tokens":42}'
    else:
        profile = tmp_path / "profiles/p"
        path = profile / "agents/main/sessions/s1.jsonl"
        data = b'{"type":"session","id":"s1"}\n{"role":"assistant","usage":{"input":42}}\n'
        if source == "metadata":
            metadata = tmp_path / "run_metadata.json"
            run = {
                "started_at_ns": 1,
                "session_ids": {"case": "s1"},
                "openclaw_profile_dirs": {"case": str(profile)},
            }
            metadata.write_text(json.dumps(run), encoding="utf-8")
            args.extend(["--run-metadata", str(metadata)])
        else:
            args.extend(["--start", "1", "--openclaw-profiles-dir", str(profile.parent)])

    path.parent.mkdir(parents=True)
    if source == "reverse":
        log.write_bytes(data)
        path.symlink_to(log)
    else:
        path.write_bytes(data)
        if source == "trace":
            log.symlink_to(path)
        else:
            log.hardlink_to(path)

    assert _invoke_guarded([*args, "--dry-run"]).exit_code == 0
    result = _invoke_guarded(args)
    assert result.exit_code == 1
    assert log.name in result.output and path.name in result.output
    assert path.read_bytes() == data
    assert summary.read_bytes() == b"previous"


def test_separate_analysis_log_allows_identical_contents(tmp_path: Path) -> None:
    log = tmp_path / "analyze-traces" / "swe-runner.analyze-traces.log"
    trace = log.parent / "traces/case/trace1.json"
    trace.parent.mkdir(parents=True)
    trace.write_bytes(b'{"total_input_tokens":42}')
    log.write_bytes(trace.read_bytes())
    with patch.object(cli_commands, "setup_logging") as setup:
        result = runner.invoke(app, ["analyze-traces", "--output", str(tmp_path)])
    assert result.exit_code == 0, result.output
    setup.assert_called_once()
    assert b"case" in (log.parent / "trace_summary.csv").read_bytes()


def test_analysis_preserves_metadata_that_aliases_log(tmp_path: Path) -> None:
    log = tmp_path / "analyze-traces" / "swe-runner.analyze-traces.log"
    log.parent.mkdir()
    metadata = tmp_path / "metadata.json"
    data = {
        "started_at_ns": 1,
        "ended_at_ns": 2,
        "instance_ids": ["case-1"],
        "session_ids": {"case-1": "s1"},
        "openclaw_profile_dirs": {"case-1": str(tmp_path)},
    }
    metadata.write_text(json.dumps(data), encoding="utf-8")
    log.symlink_to(metadata)
    args = ["analyze-traces", "--output", str(tmp_path), "--run-metadata", str(metadata)]
    assert _invoke_guarded([*args, "--dry-run"]).exit_code == 0
    result = _invoke_guarded(args)
    assert result.exit_code == 1
    assert "--run-metadata" in result.output and log.name in result.output
    assert json.loads(metadata.read_bytes()) == data


@pytest.mark.parametrize("command", ["run", "evaluate"])
@pytest.mark.parametrize("member", ["dev.parquet", "dev/state.json", "dev/dataset_info.json", "shard"])
def test_log_cannot_truncate_a_selected_directory_split(tmp_path: Path, command: str, member: str) -> None:
    root = tmp_path / "tasks"
    root.mkdir()
    rows = Dataset.from_dict({"instance_id": ["i1"]})
    if member == "dev.parquet":
        rows.to_parquet(root / member)
    else:
        rows.save_to_disk(root / "dev")
    source = next((root / "dev").glob("*.arrow")) if member == "shard" else root / member
    log = tmp_path / command / f"swe-runner.{command}.log"
    log.parent.mkdir()
    log.hardlink_to(source)
    before = source.read_bytes()
    preds = tmp_path / "input.json"
    _write_preds(preds)
    args = ["--agent", "openclaw"] if command == "run" else ["--predictions", str(preds)]
    result = _invoke_guarded([command, *args, "--output", str(tmp_path), "--subset", str(root), "--split", "dev"])
    assert result.exit_code == 1
    assert "--subset" in result.output and log.name in result.output
    assert source.read_bytes() == before


@pytest.mark.parametrize("name", ["preds.json", "run_metadata.json"])
def test_run_checks_split_before_reading_previous_outputs(tmp_path: Path, name: str) -> None:
    target = tmp_path / "run" / name
    target.parent.mkdir()
    Dataset.from_dict({"instance_id": ["i1"]}).to_parquet(target)
    root = tmp_path / "tasks"
    root.mkdir()
    (root / "test.parquet").symlink_to(target)
    result = _invoke_guarded(["run", "--agent", "openclaw", "--output", str(tmp_path), "--subset", str(root)])
    assert result.exit_code == 1
    assert "--subset" in result.output and name in result.output


@pytest.mark.parametrize("command", ["run", "evaluate"])
def test_log_preserves_discovered_source_files(tmp_path: Path, command: str) -> None:
    log = tmp_path / command / f"swe-runner.{command}.log"
    log.parent.mkdir()
    original = b'[{"instance_id":"i1"}]'
    log.write_bytes(original)
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "test.json").symlink_to(log)
    preds = tmp_path / "input.json"
    _write_preds(preds)
    args = ["--agent", "cosh"] if command == "run" else ["--predictions", str(preds)]

    result = _invoke_guarded([command, *args, "--output", str(tmp_path), "--subset", str(dataset)])
    assert result.exit_code == 1
    assert "--subset" in result.output and log.name in result.output
    assert log.read_bytes() == original


def test_bad_split_manifest_keeps_the_previous_log(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    saved = root / "test"
    saved.mkdir(parents=True)
    (saved / "dataset_info.json").write_text("{}", encoding="utf-8")
    (saved / "state.json").write_text('{"_data_files": [null]}', encoding="utf-8")
    log = tmp_path / "run" / "swe-runner.run.log"
    log.parent.mkdir()
    log.write_bytes(b"previous")
    result = _invoke_guarded(["run", "--agent", "openclaw", "--output", str(tmp_path), "--subset", str(root)])
    assert result.exit_code == 1
    assert "--subset" in result.output and "state.json" in result.output
    assert log.read_bytes() == b"previous"


def test_log_check_follows_split_precedence(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    rows = Dataset.from_dict({"instance_id": ["i1"]})
    rows.save_to_disk(root / "test")
    rows.to_parquet(root / "test.parquet")
    log = tmp_path / "evaluate" / "swe-runner.evaluate.log"
    log.parent.mkdir()
    log.hardlink_to(root / "test" / "state.json")
    preds = tmp_path / "input.json"
    _write_preds(preds)
    with patch.object(cli_commands, "setup_logging"), patch.object(cli_commands, "run_patch_evaluation") as dispatch:
        args = ["evaluate", "--output", str(tmp_path), "--subset", str(root), "--predictions", str(preds)]
        result = runner.invoke(app, args)
    assert result.exit_code == 0
    dispatch.assert_called_once()


@pytest.mark.parametrize("target", ["direct", "predictions", "subset"])
def test_evaluate_preserves_inputs_that_alias_log(tmp_path: Path, target: str) -> None:
    log = tmp_path / "evaluate" / "swe-runner.evaluate.log"
    preds = log if target == "direct" else tmp_path / "preds.json"
    _write_preds(preds)
    dataset = tmp_path / "data.jsonl"
    dataset.write_text('{"instance_id": "i1"}\n', encoding="utf-8")
    if target != "direct":
        log.parent.mkdir()
        log.hardlink_to(dataset if target == "subset" else preds)
    before = log.read_bytes()
    args = ["evaluate", "--output", str(tmp_path), "--predictions", str(preds), "--subset", str(dataset)]
    result = _invoke_guarded(args)
    assert result.exit_code == 1
    assert "swe-runner.evaluate.log" in result.output
    assert ("--subset" if target == "subset" else "--predictions") in result.output
    assert log.read_bytes() == before


def test_evaluate_allows_a_separate_existing_log(tmp_path: Path) -> None:
    log = tmp_path / "evaluate" / "swe-runner.evaluate.log"
    log.parent.mkdir()
    log.write_text("previous run\n", encoding="utf-8")
    preds = tmp_path / "preds.json"
    _write_preds(preds)
    with patch("swe_runner.cli_commands.setup_logging") as setup, patch("swe_runner.cli_commands.run_patch_evaluation") as ev:
        result = runner.invoke(app, ["evaluate", "--output", str(tmp_path), "--predictions", str(preds)])
    assert result.exit_code == 0
    setup.assert_called_once()
    ev.assert_called_once()


def test_run_evaluate_preserve_dot_tilde_spaces_and_models_reject_cc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, cwd_tilde, blocker = tmp_path / "home", tmp_path / "~", tmp_path / "blocker"
    home.mkdir()
    cwd_tilde.mkdir()
    blocker.write_text("f", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    (cwd_tilde / "ids.txt").write_text("case-cwd\n", encoding="utf-8")
    (home / "ids.txt").write_text("case-home\n", encoding="utf-8")
    _write_preds(cwd_tilde / "preds.json")
    _write_preds(home / "preds.json")
    report = RunReport(succeeded=0, failed=0, total=0, instance_ids=[])
    for home_val in (str(home), ""):
        monkeypatch.setenv("HOME", home_val)
        monkeypatch.setenv("USERPROFILE", home_val)
        monkeypatch.delenv("HOMEPATH", raising=False)
        with (
            patch("swe_runner.cli_commands.setup_logging") as run_log,
            patch("swe_runner.run.session.RunSession.execute", autospec=True, return_value=report) as execute,
        ):
            res = runner.invoke(app, ["run", "--agent", "openclaw", "--output", "./~/r", "--instances-file", "./~/ids.txt", "--skills-dir", "./~/sk", "--base-config", "./~/c.json"])
        assert res.exit_code == 0, res.output
        settings = execute.call_args.args[0]._settings
        assert run_log.call_args.args[0] == cwd_tilde / "r" / "run" and settings.dataset.instance_ids == ["case-cwd"]
        assert (settings.agent.skills_dir, settings.agent.base_config) == (cwd_tilde / "sk", cwd_tilde / "c.json")
        with patch("swe_runner.cli_commands.setup_logging") as ev_log, patch("swe_runner.cli_commands.run_patch_evaluation") as mock_ev:
            ev = runner.invoke(app, ["evaluate", "--predictions", "./~/preds.json", "--output", "./~/ev"])
        assert ev.exit_code == 0 and ev_log.call_args.args[0] == cwd_tilde / "ev" / "evaluate"
        assert mock_ev.call_args.args[:2] == ((cwd_tilde / "preds.json").resolve(), cwd_tilde / "ev" / "evaluate")
        assert not (home / "r").exists() and not (home / "ev").exists()

    spaced = build_run_settings(
        agent="openclaw", subset="lite", split="test", output=" s out ", timeout=60, step_limit=0, slice_range=None,
        filter_regex=None, instance_id=None, workers=1, docker_pull_registry=None, use_skill=False, skills_dir=" s sk ",
        tokenless=False, per_case_prompt=False, prompts_dir=" s pr ", base_config=" s cfg.json ",
    )
    assert (spaced.output.output_dir, spaced.agent.skills_dir, spaced.agent.prompts_dir, spaced.agent.base_config) == (
        Path(" s out ") / "run", Path(" s sk "), Path(" s pr "), Path(" s cfg.json ")
    )
    for bad in ("bad\nv", "bad\x7fv", "bad\u0085v"):
        with pytest.raises(ValueError, match="control characters"):
            expand_home_path(bad)
        with pytest.raises(ValueError, match="control characters"):
            resolve_dataset_source(bad)
        for cls_fn in (
            lambda b=bad: OutputConfig(output_dir=b),
            lambda b=bad: AgentConfig(name="openclaw", skills_dir=b),
            lambda b=bad: DatasetConfig(subset=b),
            lambda b=bad: EvaluationConfig(run_id=b),
            lambda b=bad: EvaluationConfig(namespace=f"org/{b}"),
        ):
            with pytest.raises(ValidationError):
                cls_fn()
    with pytest.raises(ValidationError, match="file path"):
        AgentConfig(name="openclaw", base_config=f"cfg.json{os.sep}")
    for bad_out in ("~", f"{tmp_path / 'report.json'}{os.sep}", str(blocker / "report.json")):
        with pytest.raises(CommandUsageError, match="Invalid --output:"):
            validate_token_report_inputs(profiles_dir=str(tmp_path), arm="a", output=bad_out)
    for bad_profiles in (str(blocker), str(blocker / "sub")):
        with pytest.raises(CommandUsageError, match="Invalid --profiles-dir:"):
            validate_token_report_inputs(profiles_dir=bad_profiles, arm="a", output=str(tmp_path / "report.json"))
    monkeypatch.setattr(cli_commands.os, "sep", "/")
    monkeypatch.setattr(cli_commands.os, "altsep", None)
    with pytest.raises(CommandUsageError, match="Predictions file not found"):
        evaluate_patches_command(
            predictions="preds\\", subset="lite", split="test", output=str(tmp_path / "ev"),
            workers=1, timeout=60, run_id="r1", cache_level="env", namespace="swebench", verbose=False,
        )


def test_token_report_rejects_invalid_profiles_dir_and_output_symlinks_before_scanning(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    out_file = tmp_path / "report.json"

    for bad_profiles in (blocker, blocker / "profiles"):
        with patch("swe_runner.cli.build_usage_report") as mock_build:
            res = runner.invoke(
                app,
                ["token-report", "--profiles-dir", str(bad_profiles), "--arm", "a", "--output", str(out_file)],
            )
        assert res.exit_code == 1
        assert "Invalid --profiles-dir:" in res.output
        mock_build.assert_not_called()

    loop_a = tmp_path / "loop_a.json"
    loop_b = tmp_path / "loop_b.json"
    dangling_bad_parent = tmp_path / "dangling_bad_parent.json"
    broken_profiles = tmp_path / "broken_profiles"
    broken_parent = tmp_path / "broken_parent"
    try:
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
        dangling_bad_parent.symlink_to(blocker / "report.json")
        broken_profiles.symlink_to(tmp_path / "missing_profiles")
        broken_parent.symlink_to(tmp_path / "missing_dir")
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    with patch("swe_runner.cli.build_usage_report") as mock_build:
        res = runner.invoke(
            app,
            ["token-report", "--profiles-dir", str(broken_profiles), "--arm", "a", "--output", str(out_file)],
        )
    assert res.exit_code == 1
    assert "Invalid --profiles-dir:" in res.output
    mock_build.assert_not_called()

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    for bad_out in (loop_a, dangling_bad_parent, broken_parent / "report.json"):
        with patch("swe_runner.cli.build_usage_report") as mock_build:
            res = runner.invoke(
                app,
                ["token-report", "--profiles-dir", str(profiles_dir), "--arm", "a", "--output", str(bad_out)],
            )
        assert res.exit_code == 1
        assert "Invalid --output:" in res.output
        mock_build.assert_not_called()


def test_evaluate_rejects_hard_linked_log_even_when_not_an_input(tmp_path: Path) -> None:
    log = tmp_path / "evaluate" / "swe-runner.evaluate.log"
    log.parent.mkdir(parents=True)
    original = tmp_path / "older.log"
    original.write_text("older log\n", encoding="utf-8")
    log.hardlink_to(original)
    preds = tmp_path / "preds.json"
    _write_preds(preds)

    result = runner.invoke(app, ["evaluate", "--predictions", str(preds), "--output", str(tmp_path)])

    assert result.exit_code == 1
    assert "swe-runner.evaluate.log" in result.output and "hard link" in result.output
    assert original.read_text(encoding="utf-8") == "older log\n"


def test_evaluate_rejects_hard_linked_summary_even_when_not_an_input(tmp_path: Path) -> None:
    output = tmp_path / "out" / "evaluate"
    output.mkdir(parents=True)
    original = tmp_path / "older-summary.json"
    original.write_text("older summary\n", encoding="utf-8")
    report = output / "model.one.json"
    report.hardlink_to(original)
    source = tmp_path / "preds.json"
    source.write_text(
        json.dumps({"i1": {"instance_id": "i1", "model_name_or_path": "model", "model_patch": "d"}}),
        encoding="utf-8",
    )
    dataset = tmp_path / "cases.json"
    dataset.write_text('[{"instance_id": "i1"}]', encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "evaluate",
            "--predictions",
            str(source),
            "--subset",
            str(dataset),
            "--output",
            str(tmp_path / "out"),
            "--run-id",
            "one",
        ],
    )

    assert result.exit_code == 1
    assert "report" in result.output and "hard link" in result.output
    assert original.read_text(encoding="utf-8") == "older summary\n"
