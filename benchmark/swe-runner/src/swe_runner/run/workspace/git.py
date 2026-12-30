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

"""Git command helpers for runner workspaces."""

from __future__ import annotations

import os
import subprocess
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path

from swe_runner.common.commands import CommandResult, run_command
from swe_runner.common.path_validation import resolve_directory_path


class GitCommandError(RuntimeError):
    """Raised when a git command cannot be executed successfully."""

    def __init__(self, command: Sequence[str], *, returncode: int | None = None, output: str = "") -> None:
        self.command = tuple(command)
        self.returncode = returncode
        self.output = output
        details = f"git command failed: {' '.join(self.command)}"
        if returncode is not None:
            details = f"{details} (exit {returncode})"
        detail_output = output.strip()
        if detail_output:
            details = f"{details}: {detail_output}"
        super().__init__(details)


def _git_command(
    args: Sequence[str],
    *,
    work_dir: Path | None = None,
    config: Sequence[tuple[str, str]] = (),
) -> tuple[str, ...]:
    command: list[str] = ["git"]
    if work_dir is not None:
        command.extend(["-C", str(work_dir)])
    for key, value in config:
        command.extend(["-c", f"{key}={value}"])
    command.extend(args)
    return tuple(command)


def run_git(
    args: Sequence[str],
    *,
    work_dir: Path | str | None = None,
    config: Sequence[tuple[str, str]] = (),
    timeout: float | None = None,
    check: bool = False,
    preserve_newlines: bool = False,
    preserve_stdout_bytes: bool = False,
    env: Mapping[str, str] | None = None,
) -> CommandResult:
    """Run a git command with normalized execution and optional error mapping."""
    resolved_work_dir = resolve_directory_path(work_dir, label="work_dir") if work_dir is not None else None
    command = _git_command(args, work_dir=resolved_work_dir, config=config)
    try:
        result = run_command(
            command,
            timeout=timeout,
            env=env,
            preserve_newlines=preserve_newlines,
            preserve_stdout_bytes=preserve_stdout_bytes,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitCommandError(command, output=str(exc).strip() or type(exc).__name__) from exc
    if check and result.returncode != 0:
        raise GitCommandError(command, returncode=result.returncode, output=result.output)
    return result


def _workspace_environment() -> dict[str, str]:
    # Git hooks can export paths for the calling checkout. Even git -C
    # would then read its HEAD or stage the task edits in its index.
    env = os.environ.copy()
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(name, None)
    return env


def _successful_stdout(
    args: Sequence[str],
    *,
    work_dir: Path | str,
    timeout: float | None = None,
    empty_as_none: bool = True,
) -> str | None:
    try:
        result = run_git(args, work_dir=work_dir, timeout=timeout, env=_workspace_environment())
    except GitCommandError:
        return None
    if result.returncode != 0:
        return None
    stdout = result.stdout.rstrip("\r\n")
    if empty_as_none and not stdout:
        return None
    return stdout


def get_git_revision(work_dir: Path | str | None, *, timeout: float | None = None) -> str | None:
    """Return the current git revision for *work_dir*, or ``None`` if unavailable."""
    if work_dir is None:
        return None
    return _successful_stdout(["rev-parse", "HEAD"], work_dir=work_dir, timeout=timeout)


def get_git_status_porcelain(work_dir: Path | str, *, timeout: float | None = 5) -> str | None:
    """Return ``git status --porcelain`` output, or ``None`` when git is unavailable."""
    return _successful_stdout(["status", "--porcelain"], work_dir=work_dir, timeout=timeout, empty_as_none=False)


def _patch_environment() -> dict[str, str]:
    # The runner supplies its own literal and glob exclusions. Git can
    # reinterpret them, or override diff.context, via the environment.
    env = _workspace_environment()
    for name in (
        "GIT_LITERAL_PATHSPECS",
        "GIT_GLOB_PATHSPECS",
        "GIT_NOGLOB_PATHSPECS",
        "GIT_ICASE_PATHSPECS",
        "GIT_DIFF_OPTS",
    ):
        env.pop(name, None)
    return env


def _unborn_repo_exclusions(work_dir: Path, env: Mapping[str, str]) -> list[str]:
    # Without --directory, ls-files reports ordinary files individually and
    # untracked embedded repositories as directories. Keep names relative
    # to work_dir, even when the caller is below the repository root.
    listing = run_git(
        ["ls-files", "--others", "--exclude-standard", "-z", "--", ":/"],
        work_dir=work_dir,
        env=env,
        preserve_stdout_bytes=True,
    )
    if listing.returncode:
        return []

    exclusions = []
    for name in listing.stdout.split("\0"):
        if not name.endswith("/") or not (work_dir / name / ".git").exists():
            continue
        head = run_git(["rev-parse", "--verify", "--quiet", "HEAD"], work_dir=work_dir / name, env=env)
        if head.returncode == 1:
            exclusions.append(f":(exclude,literal){name[:-1]}")
    return exclusions


def stage_all(work_dir: Path | str) -> None:
    """Stage parent edits even if a nested repository has no commit yet."""
    resolved_work_dir = resolve_directory_path(work_dir, label="work_dir")
    env = _patch_environment()
    try:
        run_git(["add", "-A"], work_dir=resolved_work_dir, env=env, check=True)
    except GitCommandError as exc:
        # An unborn repository has no object ID to stage as a gitlink.
        # Retry only when we find one, without parsing localized Git errors.
        if exc.returncode != 128:
            raise
        try:
            exclusions = _unborn_repo_exclusions(resolved_work_dir, env)
        except GitCommandError:
            # The probe is best-effort. Keep the original staging error.
            exclusions = []
        if not exclusions:
            raise
        run_git(["add", "-A", "--", ":/", *exclusions], work_dir=resolved_work_dir, env=env, check=True)


_INVALID_REVISION_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs"})


def _validate_base_revision(base_revision: object) -> str | None:
    """Reject option-like, non-string, or control/format-laden git revisions."""
    if base_revision is None:
        return None
    if not isinstance(base_revision, str):
        raise ValueError("base_revision must be a string or None")
    if not base_revision:
        return None
    if base_revision.startswith("-"):
        raise ValueError("base_revision must not start with '-'")
    if any(
        unicodedata.category(char) in _INVALID_REVISION_CATEGORIES
        for char in base_revision
    ):
        raise ValueError(
            "base_revision must not contain control, format, separator, or surrogate characters"
        )
    return base_revision


def cached_diff(
    work_dir: Path | str,
    *,
    base_revision: str | None = None,
    pathspecs: Sequence[str] = (),
) -> str:
    """Return the cached diff with undecodable bytes preserved until patch filtering."""
    resolved_work_dir = resolve_directory_path(work_dir, label="work_dir")
    base_revision = _validate_base_revision(base_revision)
    args = ["diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv"]
    if base_revision:
        args.append(base_revision)
    args.extend(["--", ".", *pathspecs])
    result = run_git(
        args,
        work_dir=resolved_work_dir,
        env=_patch_environment(),
        config=(
            ("core.quotepath", "off"),
            # A personal order file can be relative to another checkout.
            # An empty order file keeps Git's default order for predictions.
            ("diff.orderFile", os.devnull),
            # With zero context, git apply can silently append a mid-file insertion.
            ("diff.context", "3"),
            # Submitted patches must keep the ``a/`` and ``b/`` prefixes that
            # ``patch -p1`` expects and expand renames/copies into full
            # delete/add hunks. A user's ``diff.noprefix``,
            # ``diff.mnemonicPrefix``, ``diff.srcPrefix``/``diff.dstPrefix``,
            # or ``diff.renames`` setting would otherwise leak into the
            # prediction and make it unappliable, or hide the path the patch
            # policy reads when it drops temporary root helper scripts.
            ("diff.noprefix", "false"),
            ("diff.mnemonicPrefix", "false"),
            ("diff.srcPrefix", "a/"),
            ("diff.dstPrefix", "b/"),
            ("diff.renames", "false"),
            # A user ``diff.submodule=log`` setting drops the ``diff --git``
            # header and ``diff.submodule=diff`` inlines the nested project's
            # files. Pin the short form so nested repositories stay gitlink
            # sections that the patch policy recognises and removes.
            ("diff.submodule", "short"),
        ),
        check=True,
        preserve_stdout_bytes=True,
    )
    return result.stdout
