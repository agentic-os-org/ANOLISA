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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from swe_runner.common.path_validation import resolve_directory_path


def _decode_stream(data: bytes | str | None, *, encoding: str, errors: str) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode(encoding, errors)
    return data


class CommandExecutionError(subprocess.CalledProcessError):
    """``CalledProcessError`` that retains decoded stderr/stdout diagnostics in ``str()``."""

    def __init__(
        self,
        returncode: int,
        cmd: Sequence[str],
        *,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        super().__init__(returncode, list(cmd), output=stdout, stderr=stderr)

    def __str__(self) -> str:
        base = super().__str__()
        detail = (
            _decode_stream(self.stderr, encoding="utf-8", errors="replace").strip()
            or _decode_stream(self.stdout, encoding="utf-8", errors="replace").strip()
        )
        if not detail:
            return base
        return f"{base.rstrip('.')}: {detail}"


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
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    check: bool = False,
    encoding: str = "utf-8",
    errors: str = "replace",
    preserve_newlines: bool = False,
    preserve_stdout_bytes: bool = False,
) -> CommandResult:
    """Run a text command and return a normalized result.

    Pass a nonempty sequence of arguments. Bare strings and byte buffers
    are rejected before launching the subprocess. When ``env`` is provided,
    a shallow copy is passed to ``subprocess.run`` without mutating the
    caller's mapping or ``os.environ``.

    ``subprocess`` exceptions are intentionally preserved so callers can map
    them to their own domain errors; nonzero checked exits raise
    :class:`CommandExecutionError` (a ``subprocess.CalledProcessError``
    subclass) so ``str(exc)`` retains stderr/stdout diagnostics.

    ``preserve_stdout_bytes`` captures successful stdout without newline
    translation and decodes it with surrogateescape. Stderr and failed
    commands still use the configured diagnostic error policy.
    """
    if isinstance(args, (str, bytes, bytearray, memoryview)):
        raise TypeError("run_command expects a sequence of arguments, not a string or byte buffer")
    normalized_args = tuple(args)
    if not normalized_args:
        raise ValueError("Command arguments must not be empty")
    resolved_cwd = resolve_directory_path(cwd, label="cwd") if cwd is not None else None
    subprocess_env = dict(env) if env is not None else None
    if preserve_newlines or preserve_stdout_bytes:
        # Text mode translates CRLF and bare CR even on Linux. For data
        # such as a diff, those bytes can be part of a hunk's context.
        if subprocess_env is not None:
            raw = subprocess.run(
                list(normalized_args),
                cwd=resolved_cwd,
                env=subprocess_env,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        else:
            raw = subprocess.run(
                list(normalized_args),
                cwd=resolved_cwd,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        stdout_errors = "surrogateescape" if preserve_stdout_bytes and raw.returncode == 0 else errors
        result = CommandResult(
            args=normalized_args,
            returncode=raw.returncode,
            stdout=_decode_stream(raw.stdout, encoding=encoding, errors=stdout_errors),
            stderr=_decode_stream(raw.stderr, encoding=encoding, errors=errors),
        )
    else:
        cwd_text = str(resolved_cwd) if resolved_cwd is not None else None
        if subprocess_env is not None:
            completed = subprocess.run(
                list(normalized_args),
                cwd=cwd_text,
                env=subprocess_env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                encoding=encoding,
                errors=errors,
            )
        else:
            completed = subprocess.run(
                list(normalized_args),
                cwd=cwd_text,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                encoding=encoding,
                errors=errors,
            )
        result = CommandResult(
            args=normalized_args,
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
        )
    if check and result.returncode != 0:
        raise CommandExecutionError(
            result.returncode,
            normalized_args,
            stdout=result.stdout,
            stderr=result.stderr,
        )
    return result
