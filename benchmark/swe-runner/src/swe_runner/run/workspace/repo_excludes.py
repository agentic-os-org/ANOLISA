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

from swe_runner.common.path_validation import has_control_chars, resolve_directory_path, resolve_file_path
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

    # ``.git`` is a directory in a normal checkout and a file in a linked
    # worktree or a submodule. Only the directory form has ``info/exclude``;
    # treating the file form as a checkout raised FileExistsError out of
    # prepare and failed the instance.
    git_dir = resolved_repo_dir / ".git"
    if not git_dir.is_dir():
        logger.debug(
            "REPO_EXCLUDE_SKIP_NON_REPO instance=%s work_dir=%s",
            instance_id,
            resolved_repo_dir,
        )
        return

    info_dir = resolve_directory_path(git_dir / "info", label="git info directory")
    exclude_path = resolve_file_path(info_dir / "exclude", label="git exclude file")
    try:
        exclude_st = os.lstat(exclude_path)
    except FileNotFoundError:
        exclude_st = None
    if exclude_st is not None and stat.S_ISLNK(exclude_st.st_mode):
        raise ValueError(f"git exclude file must not be a symlink: {str(exclude_path)!r}")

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
