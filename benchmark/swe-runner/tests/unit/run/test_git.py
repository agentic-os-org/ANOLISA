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

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.common.commands import CommandResult
from swe_runner.run.workspace.git import (
    GitCommandError,
    cached_diff,
    get_git_revision,
    get_git_status_porcelain,
    run_git,
    stage_all,
)
from swe_runner.run.workspace.patches import extract_patch


def test_run_git_adds_worktree_and_config_options() -> None:
    with patch("swe_runner.run.workspace.git.run_command") as mock_run:
        mock_run.return_value = CommandResult(args=(), returncode=0, stdout="ok\n", stderr="")

        result = run_git(
            ["diff"],
            work_dir=Path("/tmp/repo"),
            config=(("core.quotepath", "off"),),
            timeout=5,
        )

    mock_run.assert_called_once_with(
        ("git", "-C", str(Path("/tmp/repo")), "-c", "core.quotepath=off", "diff"),
        timeout=5,
        env=None,
        preserve_newlines=False,
        preserve_stdout_bytes=False,
    )
    assert result.stdout == "ok\n"


def test_run_git_maps_command_failure_when_checked() -> None:
    with patch("swe_runner.run.workspace.git.run_command") as mock_run:
        mock_run.return_value = CommandResult(
            args=("git", "status"),
            returncode=128,
            stdout="",
            stderr="fatal: not a git repository\n",
        )

        with pytest.raises(GitCommandError) as exc_info:
            run_git(["status"], check=True)

    assert exc_info.value.returncode == 128
    assert "fatal: not a git repository" in exc_info.value.output


def test_get_git_revision_returns_none_for_empty_or_failed_output() -> None:
    with patch("swe_runner.run.workspace.git.run_command") as mock_run:
        mock_run.return_value = CommandResult(args=(), returncode=0, stdout="\n", stderr="")

        assert get_git_revision(Path("/tmp/repo")) is None

    with patch("swe_runner.run.workspace.git.run_command", side_effect=OSError("git missing")):
        assert get_git_revision(Path("/tmp/repo")) is None


def test_get_git_status_porcelain_preserves_clean_output() -> None:
    with patch("swe_runner.run.workspace.git.run_command") as mock_run:
        mock_run.return_value = CommandResult(args=(), returncode=0, stdout="", stderr="")

        assert get_git_status_porcelain(Path("/tmp/repo")) == ""


def test_get_git_status_porcelain_preserves_unstaged_column(tmp_path: Path) -> None:
    run_git(["init"], work_dir=tmp_path, check=True)
    notes = tmp_path / "notes.txt"
    notes.write_text("original\n", encoding="utf-8")
    stage_all(tmp_path)
    run_git(
        ["commit", "--no-gpg-sign", "-m", "initial"],
        work_dir=tmp_path,
        config=(("user.name", "Test"), ("user.email", "test@example.com")),
        check=True,
    )
    notes.write_text("modified\n", encoding="utf-8")

    assert get_git_status_porcelain(tmp_path) == " M notes.txt"


@pytest.mark.parametrize("literal", [False, True], ids=["default", "literal-pathspecs"])
def test_stage_all_recovers_from_a_subdirectory_without_losing_deletions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, literal: bool
) -> None:
    run_git(["init"], work_dir=tmp_path, check=True)
    (tmp_path / "old").touch()
    stage_all(tmp_path)
    (tmp_path / "old").unlink()
    run_git(["init", "scratch"], work_dir=tmp_path, check=True)
    subdir = tmp_path / "src"
    subdir.mkdir()
    (subdir / "new").touch()

    if literal:
        monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "1")
    stage_all(subdir)

    assert run_git(["ls-files"], work_dir=tmp_path, check=True).stdout.splitlines() == ["src/new"]


def test_stage_all_preserves_unrelated_git_errors(tmp_path: Path) -> None:
    run_git(["init"], work_dir=tmp_path, check=True)
    (tmp_path / ".git/index.lock").touch()
    with pytest.raises(GitCommandError) as failure:
        stage_all(tmp_path)
    assert failure.value.command[-2:] == ("add", "-A")
    assert "index.lock" in failure.value.output


def test_stage_all_preserves_add_error_when_recovery_probe_cannot_start(tmp_path: Path) -> None:
    add_failure = CommandResult(
        args=("git", "add", "-A"),
        returncode=128,
        stdout="",
        stderr="fatal: unable to create index.lock\n",
    )
    with (
        patch(
            "swe_runner.run.workspace.git.run_command",
            side_effect=[add_failure, OSError("unable to launch git")],
        ),
        pytest.raises(GitCommandError) as failure,
    ):
        stage_all(tmp_path)

    assert failure.value.command[-2:] == ("add", "-A")
    assert failure.value.returncode == 128
    assert "index.lock" in failure.value.output


def test_stage_all_preserves_add_error_when_nested_head_is_unreadable(tmp_path: Path) -> None:
    nested_repo = tmp_path / "scratch"
    (nested_repo / ".git").mkdir(parents=True)
    add_error = GitCommandError(
        ("git", "add", "-A"),
        returncode=128,
        output="fatal: adding files failed",
    )
    listing = CommandResult(args=("git", "ls-files"), returncode=0, stdout="scratch/\0", stderr="")
    head_failure = CommandResult(
        args=("git", "rev-parse"),
        returncode=128,
        stdout="",
        stderr="fatal: not a git repository",
    )
    with (
        patch("swe_runner.run.workspace.git.run_git", side_effect=[add_error, listing, head_failure]) as mock_run_git,
        pytest.raises(GitCommandError) as failure,
    ):
        stage_all(tmp_path)

    assert mock_run_git.call_args.args == (["rev-parse", "--verify", "--quiet", "HEAD"],)
    assert mock_run_git.call_args.kwargs["work_dir"] == nested_repo.resolve()
    assert failure.value is add_error


def test_stage_all_skips_retry_when_recovery_times_out_after_finding_an_exclusion(tmp_path: Path) -> None:
    (tmp_path / "first" / ".git").mkdir(parents=True)
    (tmp_path / "second" / ".git").mkdir(parents=True)
    add_failure = CommandResult(
        args=("git", "add", "-A"),
        returncode=128,
        stdout="",
        stderr="error: 'first/' does not have a commit checked out",
    )
    listing = CommandResult(args=("git", "ls-files"), returncode=0, stdout="first/\0second/\0", stderr="")
    head_args = ("rev-parse", "--verify", "--quiet", "HEAD")
    unborn_head = CommandResult(args=("git", *head_args), returncode=1, stdout="", stderr="")
    timeout = subprocess.TimeoutExpired(cmd=("git", *head_args), timeout=5)
    with (
        patch(
            "swe_runner.run.workspace.git.run_command",
            side_effect=[add_failure, listing, unborn_head, timeout],
        ) as mock_run,
        pytest.raises(GitCommandError) as failure,
    ):
        stage_all(tmp_path)

    assert mock_run.call_count == 4
    assert mock_run.call_args.args[0] == ("git", "-C", str((tmp_path / "second").resolve()), *head_args)
    assert failure.value.command[-2:] == ("add", "-A")
    assert failure.value.returncode == 128
    assert "'first/' does not have a commit checked out" in failure.value.output


def test_stage_all_reports_failed_retry_after_successful_recovery_probe(tmp_path: Path) -> None:
    exclusion = ":(exclude,literal)scratch"
    retry_args = ["add", "-A", "--", ":/", exclusion]
    initial_error = GitCommandError(
        ("git", "add", "-A"),
        returncode=128,
        output="error: 'scratch/' does not have a commit checked out",
    )
    retry_error = GitCommandError(
        ("git", *retry_args),
        returncode=128,
        output="fatal: unable to create index.lock",
    )
    with (
        patch("swe_runner.run.workspace.git._unborn_repo_exclusions", return_value=[exclusion]),
        patch("swe_runner.run.workspace.git.run_git", side_effect=[initial_error, retry_error]) as mock_run_git,
        pytest.raises(GitCommandError) as failure,
    ):
        stage_all(tmp_path)

    assert mock_run_git.call_args.args == (retry_args,)
    assert mock_run_git.call_args.kwargs["work_dir"] == tmp_path.resolve()
    assert mock_run_git.call_args.kwargs["check"] is True
    assert failure.value is retry_error


def test_stage_all_and_cached_diff_use_high_level_git_commands() -> None:
    calls: list[tuple[str, ...]] = []

    def fake_run_git(args: list[str], **kwargs: object) -> CommandResult:
        calls.append(tuple(args))
        if args[0] == "diff":
            return CommandResult(args=("git", *args), returncode=0, stdout="diff text", stderr="")
        return CommandResult(args=("git", *args), returncode=0, stdout="", stderr="")

    with patch("swe_runner.run.workspace.git.run_git", side_effect=fake_run_git):
        stage_all(Path("/tmp/repo"))
        result = cached_diff(Path("/tmp/repo"), base_revision="base", pathspecs=(":(exclude)tests/**",))

    assert calls == [
        ("add", "-A"),
        ("diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv", "base", "--", ".", ":(exclude)tests/**"),
    ]
    assert result == "diff text"


@pytest.mark.parametrize(
    "base_revision",
    [
        "--stat",
        "--output=out.patch",
        "-c",
        "HEAD\n",
        "HEAD\t",
        "abc\x00def",
        "abc\x7fdef",
        "abc\u200bdef",
        "abc\ufeffdef",
        "abc\u2028def",
        "abc\u2029def",
        "abc\ud800def",
    ],
)
def test_cached_diff_rejects_option_and_control_base_revisions(base_revision: str) -> None:
    with patch("swe_runner.run.workspace.git.run_git") as mock_run:
        with pytest.raises(ValueError):
            cached_diff(Path("/tmp/repo"), base_revision=base_revision)

    mock_run.assert_not_called()


@pytest.mark.parametrize("base_revision", [123, True, b"HEAD", Path("HEAD")])
def test_cached_diff_rejects_non_string_base_revision(base_revision: object) -> None:
    with patch("swe_runner.run.workspace.git.run_git") as mock_run:
        with pytest.raises(ValueError):
            cached_diff(Path("/tmp/repo"), base_revision=base_revision)  # type: ignore[arg-type]

    mock_run.assert_not_called()


def test_cached_diff_allows_spaces_in_base_revision() -> None:
    calls: list[tuple[str, ...]] = []

    def fake_run_git(args: list[str], **kwargs: object) -> CommandResult:
        calls.append(tuple(args))
        return CommandResult(args=("git", *args), returncode=0, stdout="ok", stderr="")

    with patch("swe_runner.run.workspace.git.run_git", side_effect=fake_run_git):
        result = cached_diff(
            Path("/tmp/repo"),
            base_revision="HEAD^{/initial commit}",
        )

    assert result == "ok"
    assert calls == [
        (
            "diff",
            "--cached",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "HEAD^{/initial commit}",
            "--",
            ".",
        )
    ]


def test_git_command_error_includes_trimmed_output_in_message() -> None:
    err_with_stderr = GitCommandError(
        ("git", "status"),
        returncode=128,
        output="fatal: not a git repository\n",
    )
    assert str(err_with_stderr) == "git command failed: git status (exit 128): fatal: not a git repository"
    assert err_with_stderr.output == "fatal: not a git repository\n"

    err_with_blank_output = GitCommandError(("git", "status"), returncode=1, output="   \n\t ")
    assert str(err_with_blank_output) == "git command failed: git status (exit 1)"

    err_without_returncode = GitCommandError(("git", "add", "-A"), output="  No such file or directory  \n")
    assert str(err_without_returncode) == "git command failed: git add -A: No such file or directory"

    err_without_returncode_or_output = GitCommandError(("git", "add", "-A"), output="   ")
    assert str(err_without_returncode_or_output) == "git command failed: git add -A"


def test_run_git_preserves_diagnostics_on_nonzero_exit_and_subprocess_errors() -> None:
    with patch("swe_runner.run.workspace.git.run_command") as mock_run:
        mock_run.return_value = CommandResult(
            args=("git", "add", "-A"),
            returncode=128,
            stdout="",
            stderr="fatal: detected dubious ownership in repository\n",
        )
        with pytest.raises(GitCommandError) as exit_exc:
            run_git(["add", "-A"], check=True)
    assert exit_exc.value.returncode == 128
    assert "exit 128" in str(exit_exc.value)
    assert "fatal: detected dubious ownership in repository" in str(exit_exc.value)

    with patch("swe_runner.run.workspace.git.run_command") as mock_run:
        mock_run.return_value = CommandResult(
            args=("git", "diff"),
            returncode=2,
            stdout="error on stdout only\n",
            stderr="",
        )
        with pytest.raises(GitCommandError) as stdout_exc:
            run_git(["diff"], check=True)
    assert str(stdout_exc.value) == "git command failed: git diff (exit 2): error on stdout only"

    with (
        patch("swe_runner.run.workspace.git.run_command", side_effect=FileNotFoundError("git binary missing")),
        pytest.raises(GitCommandError) as os_exc,
    ):
        run_git(["status"], check=True)
    assert os_exc.value.returncode is None
    assert str(os_exc.value) == "git command failed: git status: git binary missing"

    with (
        patch(
            "swe_runner.run.workspace.git.run_command",
            side_effect=subprocess.TimeoutExpired(cmd=("git", "status"), timeout=5),
        ),
        pytest.raises(GitCommandError) as timeout_exc,
    ):
        run_git(["status"], timeout=5, check=True)
    assert timeout_exc.value.returncode is None
    assert "timed out after 5 seconds" in str(timeout_exc.value)

    for blank_err in (OSError(), OSError("   ")):
        with (
            patch("swe_runner.run.workspace.git.run_command", side_effect=blank_err),
            pytest.raises(GitCommandError) as bare_os_exc,
        ):
            run_git(["status"], check=True)
        assert bare_os_exc.value.returncode is None
        assert bare_os_exc.value.output == "OSError"
        assert str(bare_os_exc.value) == "git command failed: git status: OSError"


def test_extract_patch_logs_git_diagnostic_output_when_git_fails(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    non_repo = tmp_path / "not-a-repo"
    non_repo.mkdir()
    with caplog.at_level(logging.WARNING, logger="swe_runner.run.workspace.patches"):
        assert extract_patch(work_dir=non_repo, instance_id="inst-non-repo") is None

    assert any(
        "PATCH_EXTRACT_FAILED" in record.message
        and "inst-non-repo" in record.message
        and "not a git repository" in record.message.lower()
        for record in caplog.records
    )

    caplog.clear()
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(["init"], work_dir=repo, check=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    stage_all(repo)
    run_git(
        ["commit", "--no-gpg-sign", "-m", "initial"],
        work_dir=repo,
        config=(("user.name", "Test"), ("user.email", "test@example.com")),
        check=True,
    )
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="swe_runner.run.workspace.patches"):
        assert extract_patch(work_dir=repo, instance_id="inst-bad-rev", base_revision="nonexistent-base-rev") is None

    assert any(
        "PATCH_EXTRACT_FAILED" in record.message
        and "inst-bad-rev" in record.message
        and "nonexistent-base-rev" in record.message
        and "fatal:" in record.message.lower()
        for record in caplog.records
    )
