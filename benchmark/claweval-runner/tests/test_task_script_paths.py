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

"""Offline regression tests for shared task and trial-report script path validation."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import generate_trial_reports  # noqa: E402
import list_tasks  # noqa: E402
import report_configuration  # noqa: E402
import task_index_map  # noqa: E402
import task_paths  # noqa: E402


@pytest.mark.parametrize("bad_char", ["\t", "\n", "\r", "\x1f", "\x7f", "\x85"])
def test_control_chars_rejected_across_scripts(tmp_path: Path, bad_char: str) -> None:
    bad = f"tasks{bad_char}dir"
    for call in (
        lambda: list_tasks.scan_tasks(tasks_dir=bad),
        lambda: task_index_map.scan_task_index(bad),
        lambda: report_configuration.resolve_report_configuration(f"cfg{bad_char}.yaml", repository_dir=tmp_path),
        lambda: report_configuration.resolve_report_configuration(None, repository_dir=tmp_path, trace_dir=bad),
        lambda: generate_trial_reports.write_report_atomically({"status": "succ"}, f"out{bad_char}.json"),
    ):
        with pytest.raises(ValueError, match="control characters"):
            call()


def test_control_chars_in_home_env_and_relative_tilde_anchoring(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", f"{tmp_path}\x85")
    monkeypatch.setenv("USERPROFILE", f"{tmp_path}\x85")
    monkeypatch.delenv("HOMEDRIVE", raising=False)
    monkeypatch.delenv("HOMEPATH", raising=False)
    assert not task_paths.has_available_home("~")
    with pytest.raises(ValueError, match="home directory is unavailable"):
        task_paths.expand_script_path("~/tasks", label="--tasks-dir")
    with pytest.raises(ValueError, match="home directory is unavailable"):
        generate_trial_reports.write_report_atomically({"status": "succ"}, "~/out.json")
    assert task_paths.expand_script_path("./~/tasks", label="--tasks-dir") == tmp_path / "~" / "tasks"
    assert task_paths.expand_script_path("  ~/not-home  ", label="--tasks-dir") == Path("  ~/not-home  ")


def test_file_targets_reject_dir_trailing_sep_and_bad_ancestors(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker.txt"
    blocker.write_text("file", encoding="utf-8")
    existing_dir = tmp_path / "dir_target"
    existing_dir.mkdir()
    missing_nested = tmp_path / "must_not_exist" / "report.json"

    with pytest.raises(ValueError, match="directory"):
        report_configuration.resolve_report_configuration(f"{tmp_path / 'config.yaml'}{os.sep}", repository_dir=tmp_path)
    with pytest.raises(ValueError, match="non-directory ancestor"):
        report_configuration.resolve_report_configuration(str(blocker / "config.yaml"), repository_dir=tmp_path)
    with pytest.raises(IsADirectoryError):
        generate_trial_reports.write_report_atomically({"status": "succ"}, f"{missing_nested}{os.sep}")
    assert not missing_nested.parent.exists()
    with pytest.raises(IsADirectoryError):
        generate_trial_reports.write_report_atomically({"status": "succ"}, existing_dir)
    with pytest.raises(NotADirectoryError):
        generate_trial_reports.write_report_atomically({"status": "succ"}, blocker / "report.json")
    with pytest.raises(ValueError, match="empty"):
        generate_trial_reports.write_report_atomically({"status": "succ"}, "   ")
    if os.name != "nt":
        literal = tmp_path / "config.yaml\\"
        literal.write_text("judge:\n  api_key: posix-bs\n", encoding="utf-8")
        assert report_configuration.resolve_report_configuration(str(literal), repository_dir=tmp_path)["judge_api_key"] == "posix-bs"


@pytest.mark.parametrize("ctrl_only", ["\t", "\n", "\r", "\t\n", " \t ", "\x85"])
def test_report_configuration_rejects_control_only_defaults_and_overrides(
    tmp_path: Path, ctrl_only: str
) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text('defaults:\n  trace_dir: "   "\n  tasks_dir: ""\n', encoding="utf-8")
    resolved = report_configuration.resolve_report_configuration(
        str(cfg),
        repository_dir=tmp_path,
        trace_dir="   ",
        tasks_dir="",
        output_dir="   ",
        include_output_dir=True,
    )
    assert resolved["trace_dir"] == str(tmp_path / "traces")
    assert resolved["tasks_dir"] == str(tmp_path / "tasks")
    assert resolved["output_dir"] == str(tmp_path / "reports")

    encoded = ctrl_only.encode("unicode_escape").decode("ascii")
    for field in ("trace_dir", "tasks_dir"):
        bad_cfg = tmp_path / f"bad_{field}.yaml"
        bad_cfg.write_text(f'defaults:\n  {field}: "{encoded}"\n', encoding="utf-8")
        with pytest.raises(ValueError, match="control characters"):
            report_configuration.resolve_report_configuration(str(bad_cfg), repository_dir=tmp_path)

    for cfg_arg in (None, str(cfg)):
        for kwargs in (
            {"trace_dir": ctrl_only},
            {"tasks_dir": ctrl_only},
            {"output_dir": ctrl_only, "include_output_dir": True},
        ):
            with pytest.raises(ValueError, match="control characters"):
                report_configuration.resolve_report_configuration(cfg_arg, repository_dir=tmp_path, **kwargs)


def test_cli_blank_flags_and_non_dir_ancestors_fail_before_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    traces, blocker, destination = tmp_path / "traces", tmp_path / "blocker", tmp_path / "reports"
    traces.mkdir()
    blocker.write_text("file", encoding="utf-8")
    for bad_argv in (
        ["--no-llm", "--trace-dir", "", "--output-dir", str(destination)],
        ["--no-llm", "--trace-dir", str(traces), "--tasks-dir", "   ", "--output-dir", str(destination)],
        ["--no-llm", "--trace-dir", str(traces), "--tasks-dir", str(blocker), "--output-dir", str(destination)],
        ["--no-llm", "--trace-dir", str(traces), "--output-dir", str(blocker / "sub")],
    ):
        monkeypatch.setattr(sys, "argv", ["generate_trial_reports.py", *bad_argv])
        with pytest.raises(SystemExit) as exc:
            generate_trial_reports.main()
        assert exc.value.code == 2 and capsys.readouterr().err and not destination.exists()
    for ctrl_argv in (
        ["--no-llm", "--trace-dir", "\t", "--output-dir", str(destination)],
        ["--no-llm", "--trace-dir", str(traces), "--tasks-dir", "\n", "--output-dir", str(destination)],
        ["--no-llm", "--trace-dir", str(traces), "--output-dir", "\t\n"],
    ):
        monkeypatch.setattr(sys, "argv", ["generate_trial_reports.py", *ctrl_argv])
        with pytest.raises(SystemExit) as exc:
            generate_trial_reports.main()
        assert exc.value.code == 2 and "control characters" in capsys.readouterr().err and not destination.exists()
    for fn in (lambda: list_tasks.scan_tasks(tasks_dir=blocker / "tasks"), lambda: task_index_map.scan_task_index(blocker / "tasks")):
        with pytest.raises(SystemExit) as exc:
            fn()
        assert exc.value.code == 1 and "non-directory ancestor" in capsys.readouterr().err
