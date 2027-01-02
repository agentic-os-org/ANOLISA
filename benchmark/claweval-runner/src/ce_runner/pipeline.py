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

"""Pipeline: session trace conversion and grading."""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from ._common import _PYTHON, log
from .grader_paths import validate_grader_file_path
from .trace_json import read_trace_header
from .worker_paths import has_control_chars, validate_file_path

if TYPE_CHECKING:
    from .agent import DialogueProgress


def _validate_pipeline_file(value: object, *, label: str) -> Path:
    """Validate a pipeline file path, checking Unicode Cc before blankness."""
    if isinstance(value, (str, os.PathLike)) and has_control_chars(
        os.fsdecode(os.fspath(value))
    ):
        raise ValueError(f"{label} must not contain control characters")
    return validate_file_path(value, label=label, must_exist=False)


def copy_session_archive(session_file: str, trace_dir: str, stem: str) -> str:
    """Publish a complete session, leaving error handling to the caller."""
    sessions_dir = os.path.join(trace_dir, "sessions")
    sessions_path = Path(sessions_dir)
    if sessions_path.is_symlink() or (
        hasattr(sessions_path, "is_junction") and sessions_path.is_junction()
    ):
        raise OSError(f"Refusing to archive session through linked directory: {sessions_dir}")
    os.makedirs(sessions_dir, exist_ok=True)
    dst = os.path.join(sessions_dir, f"{stem}.session.jsonl")
    if Path(dst).is_symlink():
        raise OSError(f"Refusing to overwrite symlinked session archive: {dst}")
    with tempfile.NamedTemporaryFile(
        prefix=f".{stem}.", suffix=".tmp", dir=sessions_dir, delete=False
    ) as tmp:
        staged = Path(tmp.name)
    try:
        shutil.copy2(session_file, staged)
        os.replace(staged, dst)
    finally:
        staged.unlink(missing_ok=True)
    return dst


def archive_session_alongside_trace(session_file: str, trace_file: str) -> str:
    """Copy an openclaw session JSONL to ``<trace_dir>/sessions/`` and
    return the archive path. The archive filename mirrors the trace stem so
    trace ``<stem>.jsonl`` ↔ session ``<stem>.session.jsonl``.

    Must be called BEFORE :func:`cleanup_session`, otherwise the source is
    already deleted. Returns an empty string on failure.
    """
    if session_file is None:
        return ""
    if isinstance(session_file, str):
        if has_control_chars(session_file):
            raise ValueError("session_file must not contain control characters")
        if session_file == "":
            return ""
    resolved_session = _validate_pipeline_file(session_file, label="session_file")
    resolved_trace = _validate_pipeline_file(trace_file, label="trace_file")
    if not os.path.lexists(resolved_session):
        return ""
    trace_dir = os.path.dirname(str(resolved_trace))
    try:
        return copy_session_archive(str(resolved_session), trace_dir, resolved_trace.stem)
    except Exception as exc:
        log(f"  [WARNING] Failed to archive session {resolved_session}: {exc}")
        return ""


_STDLIB_SUBPROCESS_RUN = subprocess.run
_SUBPROCESS_TIMEOUT_EXPIRED = subprocess.TimeoutExpired
_SUBPROCESS_COMPLETED_PROCESS = subprocess.CompletedProcess
_POPEN_CLASS = subprocess.Popen
_TERMINATE_GRACE_SECONDS = 0.2
_KILL_WAIT_SECONDS = 2.0


def _is_proc_running(proc: object) -> bool:
    poll = getattr(proc, "poll", None)
    return callable(poll) and poll() is None


def _close_process_pipes(proc: object) -> None:
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(proc, name, None)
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
    """Return *pgid* only when it is a safe POSIX PGID (> 1 and != caller)."""
    if os.name != "posix" or not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 1:
        return None
    caller = _caller_pgid()
    if caller is None or pgid == caller:
        return None
    return pgid


def _capture_owned_pgid(proc: object) -> int | None:
    """Capture *proc*'s isolated POSIX process group ID immediately after spawn."""
    if os.name != "posix":
        return None
    getpgid = getattr(os, "getpgid", None)
    pid = getattr(proc, "pid", None)
    if not callable(getpgid) or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return None
    try:
        pgid = getpgid(pid)
    except OSError:
        return None
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid != pid:
        return None
    return _safe_owned_pgid(pgid)


def _wait_unreaped(proc: object, timeout: float) -> bool | None:
    """Wait for *proc* to exit without reaping so its PGID stays kernel-pinned."""
    if not isinstance(proc, _POPEN_CLASS):
        return None
    waitid = getattr(os, "waitid", None)
    consts = tuple(getattr(os, name, None) for name in ("P_PID", "WEXITED", "WNOWAIT", "WNOHANG"))
    if not callable(waitid) or not all(isinstance(c, int) for c in consts):
        return None
    p_pid, wexited, wnowait, wnohang = consts
    flags = wexited | wnowait | wnohang
    deadline = time.monotonic() + max(0.0, timeout)
    delay = 0.005
    while True:
        try:
            res = waitid(p_pid, proc.pid, flags)
        except InterruptedError:
            continue
        except ChildProcessError:
            return True
        except OSError as exc:
            return None if exc.errno in (errno.ENOSYS, errno.EPERM, errno.EINVAL) else True
        if res is not None and getattr(res, "si_pid", 1) != 0:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 0.05)


def _wait_pgid_gone(killpg, pgid: int, timeout: float) -> None:
    """Poll ``killpg(pgid, 0)`` briefly until no processes remain in *pgid*."""
    deadline = time.monotonic() + max(0.0, timeout)
    delay = 0.005
    while True:
        try:
            killpg(pgid, 0)
        except (ProcessLookupError, OSError):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 0.05)


def _signal_tree(
    proc: object,
    target_pgid: int | None,
    sig: int | None,
    *,
    killpg,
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
        action = getattr(proc, "kill" if escalate else "terminate", None)
        if callable(action):
            with contextlib.suppress(ProcessLookupError, OSError):
                action()


def _terminate_process_group(
    proc: object,
    owned_pgid: int | None,
    *,
    grace_seconds: float = _TERMINATE_GRACE_SECONDS,
) -> None:
    """Terminate *proc* and any isolated POSIX descendants, then reap *proc*."""
    target_pgid = _safe_owned_pgid(owned_pgid)
    killpg = getattr(os, "killpg", None) if target_pgid is not None else None
    sigterm = getattr(signal, "SIGTERM", None)
    sigkill = getattr(signal, "SIGKILL", None)
    clamped_grace = max(0.0, grace_seconds)

    try:
        _signal_tree(proc, target_pgid, sigterm, killpg=killpg, escalate=False)
        if clamped_grace > 0:
            waited = _wait_unreaped(proc, clamped_grace) if target_pgid is not None else None
            if waited is None and _is_proc_running(proc):
                with contextlib.suppress(_SUBPROCESS_TIMEOUT_EXPIRED, OSError):
                    proc.wait(timeout=clamped_grace)
    finally:
        try:
            _signal_tree(proc, target_pgid, sigkill, killpg=killpg, escalate=True)
        finally:
            _close_process_pipes(proc)
            if _is_proc_running(proc):
                with contextlib.suppress(_SUBPROCESS_TIMEOUT_EXPIRED, OSError):
                    proc.wait(timeout=_KILL_WAIT_SECONDS)
            if target_pgid is not None and callable(killpg) and isinstance(proc, _POPEN_CLASS):
                _wait_pgid_gone(killpg, target_pgid, _KILL_WAIT_SECONDS)


def _run_isolated_subprocess(
    cmd: list[str],
    *,
    timeout: float | None,
    capture_output: bool = False,
    stdout: object = None,
    stderr: object = None,
    text: bool = False,
    encoding: str | None = None,
    errors: str | None = None,
    env: dict[str, str] | None = None,
    check: bool | None = None,
) -> subprocess.CompletedProcess:
    """Run *cmd* in an isolated process group and reap descendants on timeout or abort."""
    common_kwargs: dict[str, object] = {}
    if text:
        common_kwargs["text"] = True
    if encoding is not None:
        common_kwargs["encoding"] = encoding
    if errors is not None:
        common_kwargs["errors"] = errors
    if env is not None:
        common_kwargs["env"] = env

    if getattr(subprocess, "run", None) is not _STDLIB_SUBPROCESS_RUN:
        run_kwargs: dict[str, object] = {**common_kwargs, "timeout": timeout}
        if check is not None:
            run_kwargs["check"] = check
        if capture_output:
            run_kwargs["capture_output"] = True
        else:
            if stdout is not None:
                run_kwargs["stdout"] = stdout
            if stderr is not None:
                run_kwargs["stderr"] = stderr
        return subprocess.run(cmd, **run_kwargs)

    popen_kwargs: dict[str, object] = dict(common_kwargs)
    if capture_output:
        popen_kwargs["stdout"] = subprocess.PIPE
        popen_kwargs["stderr"] = subprocess.PIPE
    else:
        if stdout is not None:
            popen_kwargs["stdout"] = stdout
        if stderr is not None:
            popen_kwargs["stderr"] = stderr
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    elif os.name == "nt":
        create_pg = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", None)
        if create_pg is not None:
            popen_kwargs["creationflags"] = create_pg

    proc = subprocess.Popen(cmd, **popen_kwargs)
    owned_pgid: int | None = None
    try:
        owned_pgid = _capture_owned_pgid(proc)
        if capture_output:
            stdout_data, stderr_data = proc.communicate(timeout=timeout)
        else:
            proc.wait(timeout=timeout)
            stdout_data, stderr_data = None, None
    except BaseException:
        if owned_pgid is None:
            owned_pgid = _capture_owned_pgid(proc)
        _terminate_process_group(proc, owned_pgid)
        raise
    finally:
        _close_process_pipes(proc)

    returncode = proc.returncode if proc.returncode is not None else proc.wait()
    if check and returncode != 0:
        raise subprocess.CalledProcessError(returncode, cmd, output=stdout_data, stderr=stderr_data)
    return _SUBPROCESS_COMPLETED_PROCESS(cmd, returncode, stdout=stdout_data, stderr=stderr_data)


_CONVERT_TIMEOUT = 120


def phase_convert(
    session_file: str,
    task_yaml: str,
    output: str,
    mock_port_offset: int = 0,
    audit_data_path: str = None,
    dialogue: DialogueProgress | None = None,
    env_snapshot_id: str | None = None,
    timeout: float = _CONVERT_TIMEOUT,
) -> bool:
    """Convert openclaw session to claw-eval trace.

    *mock_port_offset* is added to every mock-service port when fetching
    audit data, so that batch-mode runs (where services are started on
    offset ports) still read the correct audit endpoint.

    *audit_data_path* (optional) points to a pre-saved audit JSON file.
    When provided, the converter reads this file instead of fetching live
    mock services, preventing cross-trial audit contamination.
    """
    resolved_session = str(_validate_pipeline_file(session_file, label="session_file"))
    resolved_task_yaml = str(_validate_pipeline_file(task_yaml, label="task_yaml"))
    resolved_output = str(_validate_pipeline_file(output, label="output"))
    resolved_audit: str | None = None
    if audit_data_path is not None:
        if isinstance(audit_data_path, str):
            if has_control_chars(audit_data_path):
                raise ValueError("audit_data_path must not contain control characters")
            if audit_data_path != "":
                resolved_audit = str(
                    _validate_pipeline_file(audit_data_path, label="audit_data_path")
                )
        else:
            resolved_audit = str(
                _validate_pipeline_file(audit_data_path, label="audit_data_path")
            )
    cmd = [
        _PYTHON, "-m", "ce_runner.session_trace_converter",
        "--session", resolved_session, "--task-yaml", resolved_task_yaml,
        "--output", resolved_output,
    ]
    if mock_port_offset:
        cmd.extend(["--mock-port-offset", str(mock_port_offset)])
    if resolved_audit is not None:
        cmd.extend(["--audit-data", resolved_audit])
    if env_snapshot_id:
        cmd.append(f"--env-snapshot-id={env_snapshot_id}")
    if dialogue is not None:
        cmd.extend(["--user-agent-rounds", str(dialogue.rounds)])
        if dialogue.done:
            cmd.append("--user-agent-done")
    try:
        r = _run_isolated_subprocess(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except _SUBPROCESS_TIMEOUT_EXPIRED:
        log(f"  [ERROR] trace converter timed out after {timeout}s")
        return False
    if r.returncode != 0:
        stderr = r.stderr.strip() if isinstance(r.stderr, str) else ""
        stdout = r.stdout.strip() if isinstance(r.stdout, str) else ""
        detail = (stderr or stdout)[:300]
        if detail:
            log(f"  [ERROR] trace converter failed (rc={r.returncode}): {detail}")
        else:
            log(f"  [ERROR] trace converter failed (rc={r.returncode})")
        return False
    return os.path.exists(resolved_output)


def _grading_source(trace_file: str) -> tuple[tuple[int, int] | None, str | None]:
    """Read the original file identity and trial ID from the same open file."""
    try:
        with open(trace_file, "rb") as source:
            info = os.fstat(source.fileno())
            trace_id, is_trace_start = read_trace_header(source)
    except OSError:
        return None, None

    return (info.st_dev, info.st_ino), trace_id if is_trace_start else None


def _read_grading_scores(
    trace_file: str | None,
    *,
    expected_trace_id: str | None = None,
    expected_attempt_id: str | None = None,
    ignore_grade_from: tuple[int, int] | None = None,
) -> tuple[dict, bool]:
    """Read terminal token counts and the current grading result.

    The trace JSONL is written by ``ce_runner.session_trace_converter`` as
    UTF-8, so it is decoded explicitly; the process default would otherwise
    raise under a legacy ANSI code page and silently report an all-zero
    grading result.  A leading UTF-8 BOM is dropped so a BOM-prefixed trace
    keeps the same trace identity and grade as a plain one.  Unreadable lines
    (invalid UTF-8, malformed JSON, or non-object JSON) are skipped so later
    ``trace_end`` and ``grading_result`` records remain reachable.
    Returns ``(scores, grading_result_seen)``.
    """
    scores = {
        "completion": 0.0, "robustness": 0.0, "communication": 0.0,
        "safety": 0.0, "task_score": 0.0, "passed": False,
    }
    if trace_file is None:
        return scores, False

    # Keep the event recognizable: skipping an ambiguous replacement
    # would leave an earlier pass in force. Keys are local to each object.
    repeated = object()

    def read_fields(pairs: list[tuple[str, object]]) -> dict:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            fields.clear()
            for key, value in pairs:
                fields[key] = repeated if key in fields else value
        return fields

    grading_result_seen = False
    header_pending = expected_trace_id is not None
    empty = scores.copy()
    try:
        with open(trace_file, "rb") as f:
            use_grade = True
            if ignore_grade_from is not None:
                info = os.fstat(f.fileno())
                use_grade = (info.st_dev, info.st_ino) != ignore_grade_from
            for raw_line in f:
                if not raw_line.strip():
                    continue
                # A leading UTF-8 BOM would otherwise hide the JSON object.
                if raw_line.startswith(b"\xef\xbb\xbf"):
                    raw_line = raw_line[3:]
                try:
                    text = raw_line.decode("utf-8")
                    event = json.loads(text, object_pairs_hook=read_fields)
                except (UnicodeDecodeError, ValueError, RecursionError):
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") is repeated:
                    return empty, False
                # A successful child can lose the path to another trial
                # before we open it. Discard that trial's usage as well.
                if expected_trace_id is not None:
                    if header_pending and event.get("type") != "trace_start":
                        return empty, False
                    check_id = header_pending or "trace_id" in event
                    if check_id and event.get("trace_id") != expected_trace_id:
                        return empty, False
                    header_pending = False
                if event.get("type") == "trace_end":
                    for field in ("input_tokens", "output_tokens"):
                        count = event.get(field)
                        if type(count) is int and count >= 0:
                            scores[field] = count
                elif use_grade and event.get("type") == "grading_result":
                    # Another grader can replace the result for the same
                    # trace after our child exits but before we open it.
                    if (expected_attempt_id is not None
                            and event.get("grading_attempt_id") != expected_attempt_id):
                        return empty, False
                    passed = event.get("passed")
                    raw_s = event.get("scores")
                    if repeated in event.values() or (
                        isinstance(raw_s, dict) and repeated in raw_s.values()
                    ):
                        passed = None
                    # Older traces also encode verdicts as integer flags.
                    if type(passed) is int and passed in (0, 1):
                        passed = bool(passed)
                    if not isinstance(passed, bool):
                        # A replacement supersedes the earlier grade, not trace_end usage.
                        scores.update(empty)
                        grading_result_seen = False
                        continue
                    def _parse_finite_score(value: object) -> float | None:
                        if isinstance(value, bool) or not isinstance(value, (int, float)):
                            return 0.0
                        try:
                            number = float(value)
                        except OverflowError:
                            return None
                        if number != number or abs(number) == float("inf"):
                            return None
                        return number

                    ts = _parse_finite_score(event.get("task_score", 0.0))
                    if ts is None:
                        # An unusable total supersedes an earlier grade, not trace_end usage.
                        scores.update(empty)
                        grading_result_seen = False
                        continue

                    s = raw_s if isinstance(raw_s, dict) else {}
                    for key in ("completion", "robustness", "communication", "safety"):
                        dim = _parse_finite_score(s.get(key, 0.0))
                        scores[key] = 0.0 if dim is None else dim
                    scores["task_score"] = ts
                    scores["passed"] = passed
                    grading_result_seen = True
    except Exception:
        # An unread tail may replace the grade. Keep measured trace_end usage.
        scores.update(empty)
        return scores, False
    return scores, grading_result_seen


_GRADE_TIMEOUT = 600
_GRADE_TIMEOUT_ENV = "CE_RUNNER_GRADE_TIMEOUT"
_MAX_GRADE_TIMEOUT = min(1_000_000.0, float(threading.TIMEOUT_MAX))


def _format_timeout_seconds(value: float) -> str:
    """Format a validated positive timeout concisely without scientific notation."""
    as_float = float(value)
    if as_float.is_integer():
        return str(int(as_float))
    return str(as_float)


def _resolve_grade_timeout(timeout: float | None) -> float:
    """Resolve and validate the grader subprocess timeout in seconds.

    Explicit *timeout* takes precedence and must be a finite number in
    ``(0, _MAX_GRADE_TIMEOUT]``. When *timeout* is ``None``, reads
    ``CE_RUNNER_GRADE_TIMEOUT`` (default ``_GRADE_TIMEOUT``), warning and
    falling back to ``_GRADE_TIMEOUT`` on invalid values.
    """
    if timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError(
                f"timeout must be a finite number > 0 and <= {_MAX_GRADE_TIMEOUT:g}, "
                f"got {timeout!r}"
            )
        try:
            value = float(timeout)
        except OverflowError as exc:
            raise ValueError(
                f"timeout must be a finite number > 0 and <= {_MAX_GRADE_TIMEOUT:g}, "
                f"got {timeout!r}"
            ) from exc
        if not math.isfinite(value) or value <= 0 or value > _MAX_GRADE_TIMEOUT:
            raise ValueError(
                f"timeout must be a finite number > 0 and <= {_MAX_GRADE_TIMEOUT:g}, "
                f"got {timeout!r}"
            )
        return value

    default = float(_GRADE_TIMEOUT)
    raw = os.environ.get(_GRADE_TIMEOUT_ENV)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except (ValueError, OverflowError):
        log(
            f"[WARNING] Invalid {_GRADE_TIMEOUT_ENV}={raw!r}; "
            f"falling back to default {_format_timeout_seconds(default)}"
        )
        return default
    if not math.isfinite(value) or value <= 0 or value > _MAX_GRADE_TIMEOUT:
        log(
            f"[WARNING] Invalid {_GRADE_TIMEOUT_ENV}={raw!r} "
            f"(must be a finite number > 0 and <= {_MAX_GRADE_TIMEOUT:g}); "
            f"falling back to default {_format_timeout_seconds(default)}"
        )
        return default
    return value


def phase_grade(
    trace_file: str,
    task_yaml: str,
    judge_config: dict | None,
    env_snapshot_path: str | None = None,
    *,
    task_snapshot: str | None = None,
    expected_grader_sha256: str | None = None,
    timeout: float | None = None,
) -> dict:
    """Grade the converted trace. Returns scores from the trace's grading_result event.

    The grader subprocess's stderr is written to
    ``<trace_dir>/grader_<stem>.err.log`` so judge failures (rate-limit,
    network, JSON parse errors, ``[judge-retry]`` traces, ...) are observable
    instead of being silently swallowed by ``capture_output=True``. The log
    file is removed when the subprocess succeeds with empty stderr to avoid
    cluttering the trace directory.

    *timeout* (default ``CE_RUNNER_GRADE_TIMEOUT`` or ``_GRADE_TIMEOUT``, 600s)
    bounds the grader subprocess wall time. On timeout, the error log is kept
    with a timeout diagnostic line, converted trace token usage is recovered
    only if the original trace file is unchanged (ignoring any pre-grade
    ``grading_result``), and a failed result dict with
    ``error="grader_timeout_after_<N>s"`` is returned.
    """
    resolved_trace = str(validate_grader_file_path(trace_file, label="trace_file", must_exist=False))
    resolved_task_yaml = str(validate_grader_file_path(task_yaml, label="task_yaml", must_exist=False))
    resolved_env_snapshot = (
        str(validate_grader_file_path(env_snapshot_path, label="env_snapshot_path", must_exist=False))
        if env_snapshot_path is not None and env_snapshot_path != "" else None
    )
    resolved_task_snapshot = (
        str(validate_grader_file_path(task_snapshot, label="task_snapshot", must_exist=False))
        if task_snapshot is not None else None
    )
    grade_timeout = _resolve_grade_timeout(timeout)

    cfg = judge_config if isinstance(judge_config, dict) else {}
    judge_model = str(cfg.get("model") or cfg.get("model_id") or "")
    judge_base_url = str(cfg.get("base_url") or "")
    judge_api_key = str(cfg.get("api_key") or "")
    attempt_id = uuid.uuid4().hex
    cmd = [
        _PYTHON, "-m", "ce_runner.grader_runner",
        "--grading-attempt-id", attempt_id,
        "--trace", resolved_trace,
        "--task-yaml", resolved_task_yaml,
        "--judge-model", judge_model,
        "--judge-base-url", judge_base_url,
    ]
    # Other local users can read argv. grader_runner accepts the key from here.
    grader_env = os.environ.copy()
    if judge_api_key:
        grader_env["JUDGE_API_KEY"] = judge_api_key
    if resolved_env_snapshot is not None:
        cmd.extend(["--env-snapshot", resolved_env_snapshot])
    if resolved_task_snapshot is not None:
        cmd.extend(["--task-snapshot", resolved_task_snapshot])
    if expected_grader_sha256 is not None:
        cmd.extend(["--expected-grader-sha256", expected_grader_sha256])

    err_log = os.path.join(
        os.path.dirname(resolved_trace),
        f"grader_{Path(resolved_trace).stem}.err.log",
    )
    trace_before, trace_id = _grading_source(resolved_trace)
    try:
        with open(err_log, "wb") as ef:
            rc = _run_isolated_subprocess(
                cmd,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=ef,
                env=grader_env,
                timeout=grade_timeout,
            ).returncode
    except _SUBPROCESS_TIMEOUT_EXPIRED:
        timeout_label = _format_timeout_seconds(grade_timeout)
        timeout_msg = f"grader subprocess timed out after {timeout_label}s"
        log(f"  [ERROR] {timeout_msg}; see {err_log}")
        try:
            needs_newline = False
            if os.path.exists(err_log) and os.path.getsize(err_log) > 0:
                with open(err_log, "rb") as ef:
                    ef.seek(-1, os.SEEK_END)
                    needs_newline = ef.read(1) != b"\n"
            with open(err_log, "ab") as ef:
                if needs_newline:
                    ef.write(b"\n")
                ef.write(f"[ERROR] {timeout_msg}\n".encode("utf-8"))
        except OSError:
            pass
        if (
            trace_before is not None
            and _grading_source(resolved_trace) == (trace_before, trace_id)
        ):
            scores, _ = _read_grading_scores(
                resolved_trace,
                expected_trace_id=trace_id,
                expected_attempt_id=attempt_id,
                ignore_grade_from=trace_before,
            )
            if _grading_source(resolved_trace) != (trace_before, trace_id):
                scores, _ = _read_grading_scores(None)
        else:
            scores, _ = _read_grading_scores(None)
        scores["error"] = f"grader_timeout_after_{timeout_label}s"
        return scores
    except OSError as exc:
        # No grade is attributable to this launch. Only the original
        # converted trace can supply usage and a link for the failed trial.
        if trace_before is None or not trace_id:
            raise
        scores, _ = _read_grading_scores(
            resolved_trace,
            expected_trace_id=trace_id,
            expected_attempt_id=attempt_id,
            ignore_grade_from=trace_before,
        )
        if _grading_source(resolved_trace) != (trace_before, trace_id):
            raise
        scores["error"] = str(exc).strip() or type(exc).__name__
        return scores

    # Cleanup judgement (tightened):
    #   rc != 0                                  -> keep, [ERROR]
    #   rc == 0, empty                           -> delete (clean run)
    #   rc == 0, contains signal keywords        -> keep, [WARNING]
    #       (judge retried/recovered, or library traceback printed; want it visible)
    #   rc == 0, non-empty but only noise        -> delete
    #       (e.g. deprecation/resource warnings - no debug value)
    _SIGNAL_PATTERNS = (
        "[judge-retry]", "traceback", "error", "exception",
        "429", "timeout", "ratelimit", "rate_limit", "rate limit",
    )
    try:
        size = os.path.getsize(err_log)
        if rc != 0:
            log(f"  [ERROR] grader subprocess failed (rc={rc}); see {err_log}")
        elif size == 0:
            os.remove(err_log)
        else:
            with open(err_log, "rb") as ef:
                head = ef.read(64 * 1024).decode("utf-8", errors="replace").lower()
            if any(p in head for p in _SIGNAL_PATTERNS):
                log(f"  [WARNING] grader stderr non-empty (judge retries/warnings); "
                    f"see {err_log}")
            else:
                os.remove(err_log)
    except OSError:
        pass

    # On an explicit conflict any replacement belongs to another writer.
    # Do not import its grade or token counts into this trial.
    if rc == getattr(os, "EX_TEMPFAIL", 75):
        scores, _ = _read_grading_scores(None)
        scores["error"] = f"grader_rc_{rc}"
        return scores

    # The grader publishes by replacing the file. A failed regrade may leave
    # an older result in place, even if the original file's timestamp changed.
    scores, grading_result_seen = _read_grading_scores(
        resolved_trace if trace_before is not None else None,
        expected_trace_id=trace_id,
        expected_attempt_id=attempt_id,
        ignore_grade_from=trace_before if rc else None,
    )
    if not grading_result_seen:
        scores["error"] = f"grader_rc_{rc}" if rc else "grader_result_unavailable"
    return scores
