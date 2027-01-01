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

"""Reject writes whose destination path traverses a symlink or junction."""

from __future__ import annotations

from pathlib import Path

from swe_runner.common.path_validation import is_link_or_junction


def _absolute_for_ancestors(path: Path) -> Path:
    return path if path.is_absolute() else Path.cwd() / path


def find_linked_ancestor(path: Path) -> Path | None:
    """Return the nearest linked parent component of *path*, if any."""
    for ancestor in _absolute_for_ancestors(path).parents:
        if is_link_or_junction(ancestor):
            return ancestor
    return None


def reject_linked_ancestors(path: Path, *, label: str) -> None:
    """Raise when creating or replacing *path* would traverse a linked parent."""
    linked = find_linked_ancestor(path)
    if linked is not None:
        raise ValueError(f"{label} must not traverse a symlink or junction ancestor: {str(linked)!r}")
