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

"""Regression tests for upfront --resume-from and --retry-failed path validation."""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path
from unittest.mock import Mock

import pytest

from ce_runner import batch_resume, batch_runner, run_task


def _set_home(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    for key in (("USERPROFILE", "HOMEPATH", "HOMEDRIVE", "HOME") if os.name == "nt" else ("HOME",)):
        monkeypatch.delenv(key, raising=False)
    if value is not None:
        monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", value)


def test_validate_resume_args_expands_tilde_and_preserves_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    target = home / " saved run"
    target.mkdir(parents=True)
    _set_home(monkeypatch, str(home))
    assert batch_resume.validate_resume_args("~/ saved run", False) == str(target.resolve())
    assert batch_resume.validate_resume_args("~", False) == str(home.resolve())


@pytest.mark.parametrize("home_value", ["", "   ", "/bad\x85home"])
def test_validate_resume_args_rejects_tilde_with_unavailable_home(
    monkeypatch: pytest.MonkeyPatch, home_value: str
) -> None:
    _set_home(monkeypatch, home_value)
    with pytest.raises(ValueError, match="home directory is unavailable or blank"):
        batch_resume.validate_resume_args("~/saved_run", False)


def test_validate_resume_args_anchors_literal_dot_tilde_without_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    literal_dir = tmp_path / "~" / "saved_run"
    literal_dir.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    _set_home(monkeypatch, "")
    assert batch_resume.normalize_resume_path("./~/saved_run") == str(literal_dir)
    assert batch_resume.validate_resume_args("./~/saved_run", False) == str(literal_dir.resolve())


@pytest.mark.parametrize("bad_path", ["run\x00dir", "run\ndir", "run\rdir", "run\x7fdir", "run\x85dir"])
def test_validate_resume_args_rejects_unicode_control_characters(bad_path: str) -> None:
    with pytest.raises(ValueError, match="control characters"):
        batch_resume.validate_resume_args(bad_path, False)


def test_validate_resume_args_rejects_file_non_dir_ancestor_and_resolution_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    regular_file = tmp_path / "not_a_dir.txt"
    regular_file.write_text("data", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        batch_resume.validate_resume_args(f"{regular_file}{os.sep}", False)
    with pytest.raises(ValueError, match="non-directory ancestor"):
        batch_resume.validate_resume_args(str(regular_file / "child"), False)
    monkeypatch.setattr(Path, "resolve", Mock(side_effect=RuntimeError("Symlink loop")))
    with pytest.raises(ValueError, match="Cannot resolve --resume-from"):
        batch_resume.validate_resume_args(str(tmp_path), False)
    monkeypatch.setattr(os, "lstat", Mock(side_effect=PermissionError("denied")))
    with pytest.raises(ValueError, match="Cannot resolve --resume-from"):
        batch_resume.validate_resume_args(str(tmp_path), False)


@pytest.mark.skipif(os.name == "nt", reason="Trailing backslash is literal on POSIX only")
def test_validate_resume_args_preserves_posix_literal_trailing_backslash(tmp_path: Path) -> None:
    backslash_dir = tmp_path / "saved_run\\"
    backslash_dir.mkdir()
    assert batch_resume.validate_resume_args(str(backslash_dir), False) == str(backslash_dir.resolve())


@pytest.mark.parametrize(
    "argv",
    [
        ["ce-runner", "batch", "--dry-run", "--retry-failed"],
        ["ce-runner", "batch", "--dry-run", "--resume-from", ""],
        ["ce-runner", "batch", "--dry-run", "--resume-from", "   "],
        ["ce-runner", "batch", "--dry-run", "--resume-from", "dir\x85next"],
    ],
)
def test_cli_rejects_invalid_resume_flags_before_batch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    run_batch_spy = Mock(side_effect=AssertionError("run_batch must not be invoked"))
    monkeypatch.setattr(batch_runner, "run_batch", run_batch_spy)
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc:
        run_task.main()
    assert exc.value.code == 2
    assert capsys.readouterr().err
    run_batch_spy.assert_not_called()


@pytest.mark.parametrize("dry_run", [True, False])
def test_run_batch_validates_resume_before_task_discovery_and_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], dry_run: bool
) -> None:
    discover_spy = Mock(side_effect=AssertionError("discover_tasks must not run"))
    args = types.SimpleNamespace(
        tasks_dir=str(tmp_path / "missing_tasks_dir"), tag=None, range=None, filter=None,
        prefix=None, tasks_file=None, tasks_string=None, parallel=1, grade_parallel=0,
        chunk_size=1, config=None, timeout=30, trials=1, sandbox_image=None,
        trace_prefix="test", skip_preflight=True, dry_run=dry_run,
        resume_from=str(tmp_path / "nonexistent_resume"), retry_failed=False,
    )
    with pytest.raises(SystemExit) as exc:
        batch_runner.run_batch(
            args, get_judge_config=lambda _c: {}, get_model_config=lambda _c: {},
            get_user_agent_config=lambda _c: {}, discover_tasks=discover_spy,
        )
    assert exc.value.code == 1
    assert "Resume directory not found" in capsys.readouterr().out
    discover_spy.assert_not_called()


def test_load_resume_state_rejects_control_chars_and_blank_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="control characters"):
        batch_resume.load_resume_state("bad\x85dir", ["T001"], trials=1)
    _set_home(monkeypatch, "   ")
    with pytest.raises(ValueError, match="home directory is unavailable or blank"):
        batch_resume.load_resume_state("~/saved_run", ["T001"], trials=1)
