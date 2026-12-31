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

import contextlib
import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from swe_runner.common.path_validation import resolve_directory_path

_STDLIB_SUBPROCESS_RUN = subprocess.run
_TERMINATE_GRACE_SECONDS = 0.25
_KILL_WAIT_SECONDS = 2.0
_DRAIN_TIMEOUT_SECONDS = 0.25


def _decode_stream(data: bytes | str | None, *, encoding: str, errors: str) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode(encoding, errors)
    return data


def _is_proc_running(proc: subprocess.Popen[Any]) -> bool:
    poll = getattr(proc, "poll", None)
    return callable(poll) and poll() is None


def _close_process_pipes(proc: subprocess.Popen[Any]) -> None:
    for stream_name in ("stdin", "stdout", "stderr"):
        stream = getattr(proc, stream_name, None)
        close = getattr(stream, "close", None)
        if callable(close):
            with contextlib.suppress(OSError, ValueError):
                close()


def _caller_pgid() -> int | None:
    getpgrp = getattr(os, "getpgrp", None)
    if not callable(getpgrp):
        return None
    try:
        pgid = getpgrp()
    except OSError:
        return None
    return pgid if isinstance(pgid, int) and not isinstance(pgid, bool) and pgid > 0 else None


def _safe_owned_pgid(pgid: int | None) -> int | None:
    """Return *pgid* only when it is a positive POSIX PGID distinct from the caller's."""
    if os.name != "posix" or not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 0:
        return None
    caller = _caller_pgid()
    if caller is None or pgid == caller:
        return None
    return pgid


def _capture_owned_pgid(proc: subprocess.Popen[Any]) -> int | None:
    """Capture *proc*'s isolated POSIX process group ID immediately after spawn."""
    if os.name != "posix":
        return None
    getpgid = getattr(os, "getpgid", None)
    pid = getattr(proc, "pid", None)
    if not callable(getpgid) or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        pgid = getpgid(pid)
    except OSError:
        return None
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid != pid:
        return None
    return _safe_owned_pgid(pgid)


def _signal_tree(
    proc: subprocess.Popen[Any],
    target_pgid: int | None,
    sig: int | None,
    *,
    killpg: Any,
    escalate: bool,
) -> None:
    signaled_group = False
    if target_pgid is not None and callable(killpg) and sig is not None:
        try:
            killpg(target_pgid, sig)
            signaled_group = True
        except ProcessLookupError:
            signaled_group = True
        except OSError:
            signaled_group = False
    if (not signaled_group or escalate) and _is_proc_running(proc):
        action = proc.kill if escalate else proc.terminate
        with contextlib.suppress(ProcessLookupError, OSError):
            action()


def _terminate_process_tree(
    proc: subprocess.Popen[Any],
    owned_pgid: int | None,
    *,
    grace_seconds: float = _TERMINATE_GRACE_SECONDS,
    drain_output: bool = False,
    drain_timeout: float = _DRAIN_TIMEOUT_SECONDS,
) -> tuple[bytes | str | None, bytes | str | None]:
    """Terminate *proc* and any isolated POSIX descendants, then reap *proc*."""
    target_pgid = _safe_owned_pgid(owned_pgid)
    killpg = getattr(os, "killpg", None) if target_pgid is not None else None
    sigterm = getattr(signal, "SIGTERM", None)
    sigkill = getattr(signal, "SIGKILL", None)
    clamped_grace = max(0.0, grace_seconds)
    clamped_drain = max(0.0, drain_timeout)

    drained_stdout: bytes | str | None = None
    drained_stderr: bytes | str | None = None

    try:
        _signal_tree(proc, target_pgid, sigterm, killpg=killpg, escalate=False)
        if clamped_grace > 0 and _is_proc_running(proc):
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=clamped_grace)
    finally:
        try:
            _signal_tree(proc, target_pgid, sigkill, killpg=killpg, escalate=True)
            if drain_output:
                try:
                    drained_stdout, drained_stderr = proc.communicate(timeout=clamped_drain)
                except subprocess.TimeoutExpired as drain_exc:
                    drained_stdout = drain_exc.stdout
                    drained_stderr = drain_exc.stderr
                except (OSError, ValueError):
                    pass
        finally:
            _close_process_pipes(proc)
            if _is_proc_running(proc):
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=_KILL_WAIT_SECONDS)

    return drained_stdout, drained_stderr


def _merge_partial_stream(
    initial: bytes | str | None,
    drained: bytes | str | None,
) -> bytes | str | None:
    return drained if drained else initial


def _run_via_patched_subprocess_run(
    cmd: list[str],
    *,
    cwd: str | Path | None,
    env: dict[str, str] | None,
    timeout: float | None,
    encoding: str,
    errors: str,
    raw_mode: bool,
) -> subprocess.CompletedProcess[Any]:
    run_kwargs: dict[str, Any] = {
        "cwd": cwd,
        "capture_output": True,
        "timeout": timeout,
        "check": False,
    }
    if env is not None:
        run_kwargs["env"] = env
    if not raw_mode:
        run_kwargs["text"] = True
        run_kwargs["encoding"] = encoding
        run_kwargs["errors"] = errors
    return subprocess.run(cmd, **run_kwargs)


def _run_via_popen(
    cmd: list[str],
    *,
    cwd: str | Path | None,
    env: dict[str, str] | None,
    timeout: float | None,
    encoding: str,
    errors: str,
    raw_mode: bool,
) -> subprocess.CompletedProcess[Any]:
    popen_kwargs: dict[str, Any] = {
        "cwd": cwd,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if env is not None:
        popen_kwargs["env"] = env
    if not raw_mode:
        popen_kwargs["text"] = True
        popen_kwargs["encoding"] = encoding
        popen_kwargs["errors"] = errors
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    owned_pgid: int | None = None
    try:
        owned_pgid = _capture_owned_pgid(proc)
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        drained_stdout, drained_stderr = _terminate_process_tree(
            proc,
            owned_pgid,
            drain_output=True,
        )
        raise subprocess.TimeoutExpired(
            exc.cmd,
            timeout if timeout is not None else exc.timeout,
            output=_merge_partial_stream(exc.stdout, drained_stdout),
            stderr=_merge_partial_stream(exc.stderr, drained_stderr),
        ) from None
    except BaseException:
        _terminate_process_tree(proc, owned_pgid, drain_output=False)
        raise
    finally:
        _close_process_pipes(proc)

    returncode = proc.returncode if proc.returncode is not None else proc.wait()
    return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)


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
    a shallow copy is passed to the subprocess without mutating the caller's
    mapping or ``os.environ``.

    On POSIX, real launches isolate the child in a new session so timeout or
    interrupt cleanup can terminate the entire process group rather than
    leaving descendant processes behind.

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
    raw_mode = preserve_newlines or preserve_stdout_bytes
    cwd_arg: str | Path | None = resolved_cwd if raw_mode else (str(resolved_cwd) if resolved_cwd is not None else None)
    # Text mode translates CRLF and bare CR even on Linux. For data
    # such as a diff, those bytes can be part of a hunk's context.
    runner = _run_via_patched_subprocess_run if subprocess.run is not _STDLIB_SUBPROCESS_RUN else _run_via_popen
    completed = runner(
        list(normalized_args),
        cwd=cwd_arg,
        env=subprocess_env,
        timeout=timeout,
        encoding=encoding,
        errors=errors,
        raw_mode=raw_mode,
    )
    if raw_mode:
        stdout_errors = "surrogateescape" if preserve_stdout_bytes and completed.returncode == 0 else errors
        result = CommandResult(
            args=normalized_args,
            returncode=completed.returncode,
            stdout=_decode_stream(completed.stdout, encoding=encoding, errors=stdout_errors),
            stderr=_decode_stream(completed.stderr, encoding=encoding, errors=errors),
        )
    else:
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
