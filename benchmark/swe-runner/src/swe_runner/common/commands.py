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

"""Shared command execution helpers."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CommandResult:
    """Normalized result from an external command."""

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        """Combined stdout and stderr."""
        return self.stdout + self.stderr


def run_command(
    args: Sequence[str],
    *,
    cwd: str | Path | None = None,
    timeout: float | None = None,
    check: bool = False,
    encoding: str = "utf-8",
    errors: str = "replace",
    preserve_newlines: bool = False,
) -> CommandResult:
    """Run a text command and return a normalized result.

    ``subprocess`` exceptions are intentionally preserved so callers can map
    them to their own domain errors.
    """
    normalized_args = tuple(args)
    if preserve_newlines:
        # Text mode translates CRLF and bare CR even on Linux. For data
        # such as a diff, those bytes can be part of a hunk's context.
        raw = subprocess.run(
            list(normalized_args), cwd=cwd, capture_output=True, timeout=timeout, check=check
        )
        return CommandResult(
            args=normalized_args,
            returncode=raw.returncode,
            stdout=raw.stdout.decode(encoding, errors),
            stderr=raw.stderr.decode(encoding, errors),
        )
    completed = subprocess.run(
        list(normalized_args),
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        encoding=encoding,
        errors=errors,
    )
    return CommandResult(
        args=normalized_args,
        returncode=completed.returncode,
        stdout=completed.stdout or "",
        stderr=completed.stderr or "",
    )
