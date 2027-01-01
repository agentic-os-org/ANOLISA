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

"""Per-repository exclude rules for runner-generated patch extraction."""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

from swe_runner.common.link_ancestors import reject_linked_ancestors
from swe_runner.common.path_validation import (
    has_control_chars,
    is_link_or_junction,
    resolve_directory_path,
    resolve_file_path,
)
from swe_runner.run.workspace.patch_policy import REPO_EXCLUDE_RULES

logger = logging.getLogger(__name__)


def _trim_unescaped_trailing_spaces(line: bytes) -> bytes:
    end = len(line)
    while end and line[end - 1] == ord(" "):
        backslashes = 0
        index = end - 2
        while index >= 0 and line[index] == ord("\\"):
            backslashes += 1
            index -= 1
        if backslashes % 2:
            break
        end -= 1
    return line[:end]


def _existing_exclude_rules(existing: bytes) -> set[bytes]:
    lines = existing.split(b"\n")
    if lines and lines[0].startswith(b"\xef\xbb\xbf"):
        lines[0] = lines[0][3:]
    rules: set[bytes] = set()
    for line in lines:
        line = line.split(b"\x00", 1)[0]
        if line.endswith(b"\r"):
            line = line[:-1]
        rules.add(_trim_unescaped_trailing_spaces(line))
    return rules


def _lstat_or_none(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"Cannot inspect path component: {str(path)!r}") from exc


def _git_directory(repo_dir: Path, *, instance_id: str) -> Path | None:
    git_dir = repo_dir / ".git"
    if is_link_or_junction(git_dir):
        raise ValueError(f"repo .git directory must not be a symlink or junction: {str(git_dir)!r}")
    entry = _lstat_or_none(git_dir)
    if entry is None:
        logger.debug("REPO_EXCLUDE_SKIP_NON_REPO instance=%s work_dir=%s", instance_id, repo_dir)
        return None
    if stat.S_ISLNK(entry.st_mode):
        raise ValueError(f"repo .git directory must not be a symlink or junction: {str(git_dir)!r}")
    if not stat.S_ISDIR(entry.st_mode):
        # A linked worktree or submodule has a regular .git file and no
        # info/exclude in this checkout; leave that pointer untouched.
        logger.debug("REPO_EXCLUDE_SKIP_NON_REPO instance=%s work_dir=%s", instance_id, repo_dir)
        return None
    return git_dir


def _git_info_directory(git_dir: Path) -> Path:
    info_dir = git_dir / "info"
    if is_link_or_junction(info_dir):
        raise ValueError(f"git info directory must not be a symlink or junction: {str(info_dir)!r}")
    entry = _lstat_or_none(info_dir)
    if entry is not None:
        if stat.S_ISLNK(entry.st_mode):
            raise ValueError(f"git info directory must not be a symlink or junction: {str(info_dir)!r}")
        if not stat.S_ISDIR(entry.st_mode):
            raise ValueError(f"git info path must be a directory: {str(info_dir)!r}")
    return resolve_directory_path(info_dir, label="git info directory")


def _existing_exclude_entry(exclude_path: Path) -> os.stat_result | None:
    entry = _lstat_or_none(exclude_path)
    if entry is None:
        return None
    if stat.S_ISLNK(entry.st_mode):
        raise ValueError(f"git exclude file must not be a symlink: {str(exclude_path)!r}")
    if not stat.S_ISREG(entry.st_mode):
        raise ValueError(f"git exclude file must be a regular file: {str(exclude_path)!r}")
    if entry.st_nlink != 1:
        raise ValueError(f"git exclude file must not be a hard link to another file: {str(exclude_path)!r}")
    return entry


def install_repo_exclude_rules(repo_dir: Path | str, *, instance_id: str) -> None:
    """Append runner patch-exclusion rules into ``.git/info/exclude``.

    SWE-bench evaluation applies the final patch with the plain ``patch``
    command, which cannot handle generated binary diffs, duplicated build
    trees, or agent/tooling side effects. Storing these rules in
    ``.git/info/exclude`` keeps patch extraction clean without modifying the
    upstream repository's tracked ``.gitignore``.
    """
    if not isinstance(instance_id, str) or not instance_id.strip() or has_control_chars(instance_id):
        raise ValueError("instance_id must be a non-empty string without control characters")
    resolved_repo_dir = resolve_directory_path(repo_dir, label="repo_dir")
    reject_linked_ancestors(resolved_repo_dir, label="repo_dir")

    # ``.git`` is a directory in a normal checkout and a file in a linked
    # worktree or a submodule. Only the directory form has ``info/exclude``;
    # treating the file form as a checkout raised FileExistsError out of
    # prepare and failed the instance.
    git_dir = _git_directory(resolved_repo_dir, instance_id=instance_id)
    if git_dir is None:
        return

    info_dir = _git_info_directory(git_dir)
    exclude_path = info_dir / "exclude"
    reject_linked_ancestors(exclude_path, label="git exclude file")
    exclude_st = _existing_exclude_entry(exclude_path)
    if exclude_st is not None:
        exclude_path = resolve_file_path(exclude_path, label="git exclude file")

    info_dir.mkdir(parents=True, exist_ok=True)
    # Git treats this file as bytes and existing entries may use a local
    # encoding, so append rules without round-tripping the file through UTF-8.
    existing = exclude_path.read_bytes() if exclude_st is not None else b""
    existing_lines = _existing_exclude_rules(existing)
    missing = [line for line in REPO_EXCLUDE_RULES if line.encode("utf-8") not in existing_lines]
    if not missing:
        return

    prefix = b"" if not existing or existing.endswith(b"\n") else b"\n"
    rules = b"\n".join(line.encode("utf-8") for line in missing) + b"\n"
    exclude_path.write_bytes(existing + prefix + rules)
    logger.info(
        "REPO_EXCLUDE_INSTALLED instance=%s path=%s added=%d",
        instance_id,
        exclude_path,
        len(missing),
    )
