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

"""Agent execution: run openclaw agent via CLI or HTTP API."""

from __future__ import annotations

import base64
import errno
import json
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ._common import (MAX_ENV_TIMEOUT_S, OPENCLAW_CONFIG, SESSIONS_DIR,
                       _agent_sessions_dir, _resolve_openclaw_config_path,
                       load_task_yaml, log, parse_nonnegative_int_env,
                       parse_positive_float_env)
from .session_files import SessionSnapshot, read_session_id
from . import session_order

_INITIAL_OPENCLAW_CONFIG = OPENCLAW_CONFIG


def _resolve_agent_openclaw_config() -> str:
    """Resolve the active OpenClaw config path for multimodal gateway calls."""
    if OPENCLAW_CONFIG is not None and OPENCLAW_CONFIG != _INITIAL_OPENCLAW_CONFIG:
        override = str(os.fspath(OPENCLAW_CONFIG)).strip()
        if override:
            return os.path.expanduser(override)
    return _resolve_openclaw_config_path()


# ── Last-error reporting (per-thread) ────────────────────────────────────────
#
# run_agent / _run_agent_continue / _run_first_turn_via_api keep their
# return-type as a session-file string (or "" on failure) for backwards
# compatibility with existing callers and tests.  When they return "" the
# caller can read ``last_agent_error()`` to learn *why* — e.g. an HTTP 4xx
# from the multimodal endpoint, a CLI non-zero exit, an actual timeout, or
# a missing session file.  The state is thread-local because run_agent is
# invoked concurrently from batch_runner's ThreadPoolExecutor.

_tls = threading.local()


def last_agent_error() -> str:
    """Return the most recent failure reason on this thread (or "")."""
    return getattr(_tls, "reason", "") or ""


def _set_agent_error(reason: str) -> None:
    _tls.reason = reason or ""


def _clear_agent_error() -> None:
    _tls.reason = ""


# ── HTTP API (multimodal) ────────────────────────────────────────────────────

def _completion_payload_error(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    if payload.get("error") is not None:
        return "http_stream_error"
    # A truncated reply can still be followed by a usage chunk and [DONE].
    choices = payload.get("choices")
    if isinstance(choices, list) and any(
        isinstance(choice, dict)
        and choice.get("finish_reason") in ("length", "content_filter")
        for choice in choices
    ):
        return "http_stream_incomplete"
    return ""


def _completion_error(response: httpx.Response) -> str:
    """Check the gateway's terminal evidence before looking up its transcript."""
    body = response.read()
    media_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type == "application/json":
        try:
            payload = json.loads(body)
        except ValueError:
            return "http_stream_incomplete"
        if error := _completion_payload_error(payload):
            return error
        if not isinstance(payload, dict) or not payload.get("choices"):
            return "http_stream_incomplete"
        return ""

    # OpenClaw can send a top-level error followed by [DONE] under HTTP 200.
    # Split on SSE line endings only, keeping Unicode separators in model text.
    try:
        data = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "http_stream_incomplete"
    data = data.replace("\r\n", "\n").replace("\r", "\n")
    for event in data.split("\n\n"):
        fields = [line[5:].lstrip(" ") for line in event.split("\n") if line.startswith("data:")]
        if not fields:
            continue
        value = "\n".join(fields).strip()
        if value == "[DONE]":
            return ""
        try:
            payload = json.loads(value)
        except ValueError:
            return "http_stream_incomplete"
        if error := _completion_payload_error(payload):
            return error
    return "http_stream_incomplete"


def _gateway_credentials() -> tuple[int, str]:
    from .infra import _config_object, _gateway_settings

    try:
        with open(_resolve_agent_openclaw_config(), encoding="utf-8") as f:
            config = json.load(f)
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError(f"cannot read OpenClaw config ({type(exc).__name__})") from exc

    gateway = _gateway_settings(config)
    if "port" not in gateway:
        raise ValueError("missing gateway.port")
    auth = _config_object(gateway.get("auth"), "gateway.auth")
    token = auth.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
        raise ValueError("gateway.auth.token must be a nonempty visible ASCII token")
    return gateway["port"], token


def _gateway_client(timeout: httpx.Timeout) -> httpx.Client:
    import inspect

    # Some injected transports expose only a timeout keyword. Check the
    # factory signature without catching errors from client construction.
    try:
        factory = inspect.signature(httpx.Client)
    except (TypeError, ValueError):
        factory = None
    if factory is not None:
        try:
            factory.bind(timeout=timeout, trust_env=False)
        except TypeError:
            return httpx.Client(timeout=timeout)
    return httpx.Client(timeout=timeout, trust_env=False)


def _run_first_turn_via_api(text: str,
                             image_attachments: list,
                             text_attachments: list,
                             timeout: int, agent_id: str | None,
                             task_dir: str) -> str:
    """Run first agent turn via HTTP API for multimodal tasks with image attachments.

    Uses POST /v1/chat/completions (OpenAI-compatible) to send images as
    data URIs.  After the call, finds the new session entry in sessions.json
    by comparing ``updatedAt`` timestamps. Verify that the transcript itself
    changed during this request, even when the index was updated.

    *text_attachments* are inlined as additional ``text`` content blocks
    after the prompt text so mixed image/text payloads survive a single
    multimodal request without crashing the model on non-image data.

    *timeout* caps the total wall-clock time (seconds) for all HTTP attempts
    combined, honouring the user-supplied ``--timeout`` CLI flag.  Per-read
    inactivity is still governed by ``CE_RUNNER_HTTP_INACTIVITY_S``.

    Returns the session file path or empty string on failure.
    """
    try:
        gateway_port, auth_token = _gateway_credentials()
    except ValueError as exc:
        reason = f"http_config_error: {exc}"
        _set_agent_error(reason)
        log(f"  [ERROR] {reason}")
        return ""

    # Build multimodal content array
    content: list[dict] = [{"type": "text", "text": text}]
    for attachment in image_attachments:
        img_path = Path(attachment)
        if not img_path.is_absolute():
            img_path = (Path(task_dir) / attachment).resolve()
        if not img_path.exists():
            log(f"  [WARNING] attachment not found, skipping: {img_path}")
            continue
        mime_type = mimetypes.guess_type(str(img_path))[0]
        if not mime_type or not mime_type.startswith("image/"):
            log(f"  [WARNING] unrecognised image MIME, skipping: {img_path}")
            continue
        try:
            data = img_path.read_bytes()
        except OSError as exc:
            log(f"  [WARNING] failed to read image attachment {img_path}: {exc}")
            continue
        b64 = base64.b64encode(data).decode()
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:{mime_type};base64,{b64}"},
        })

    for attachment in text_attachments:
        txt_path = Path(attachment)
        if not txt_path.is_absolute():
            txt_path = (Path(task_dir) / attachment).resolve()
        if not txt_path.exists():
            log(f"  [WARNING] attachment not found, skipping: {txt_path}")
            continue
        try:
            body = txt_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            log(f"  [WARNING] failed to read text attachment {txt_path}: {exc}")
            continue
        content.append({
            "type": "text",
            "text": f"\n\n--- attachment: {txt_path.name} ---\n{body}",
        })

    model = f"openclaw/{agent_id}" if agent_id else "openclaw/main"
    sessions_dir = _agent_sessions_dir(agent_id) if agent_id else SESSIONS_DIR
    # openclaw normalises agent IDs to lowercase in sessions.json keys
    agent_prefix = (agent_id or "main").lower()
    key_prefix = f"agent:{agent_prefix}:openai:"

    body = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "stream": True,
    }

    inactivity_s = parse_positive_float_env("CE_RUNNER_HTTP_INACTIVITY_S", 120.0)
    max_retries = parse_nonnegative_int_env("CE_RUNNER_HTTP_MAX_RETRIES", 5)
    payload_bytes = len(json.dumps(body))
    n_images = len(image_attachments)
    n_text = len(text_attachments)
    attachment_sizes: list[int] = []
    for att in list(image_attachments) + list(text_attachments):
        ap = Path(att) if Path(att).is_absolute() else (Path(task_dir) / att).resolve()
        try:
            attachment_sizes.append(ap.stat().st_size)
        except OSError:
            attachment_sizes.append(-1)
    endpoint = f"127.0.0.1:{gateway_port}/v1/chat/completions"
    diag_tpl = (
        f"class={{cls}} wall={{wall:.1f}}s attempt={{attempt}} read_s={{read_s}} "
        f"endpoint={endpoint} model={model} "
        f"payload_bytes={payload_bytes} n_images={n_images} n_text={n_text} "
        f"attachment_sizes={attachment_sizes}"
    )
    _clear_agent_error()

    _RETRYABLE = (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.WriteTimeout)

    last_exc: BaseException | None = None
    succeeded = False
    t0 = time.monotonic()
    deadline = t0 + timeout
    for attempt in range(1, max_retries + 2):  # max_retries+1 total attempts
        if attempt > 1:
            backoff = 2 ** min(attempt - 1, 30)
            if time.monotonic() + backoff > deadline:
                log(f"  [WARNING] Wall-clock timeout ({timeout}s) reached, "
                    f"aborting before attempt {attempt}")
                break
            log(f"  [RETRY] attempt {attempt}/{max_retries + 1} after {backoff}s backoff")
            time.sleep(backoff)

        # Each retry must exclude transcripts left by a timed-out attempt.
        max_ts_before = _max_updated_at_for_prefix(sessions_dir, key_prefix)
        before = SessionSnapshot(Path(sessions_dir))
        if time.monotonic() > deadline:
            log(f"  [WARNING] Wall-clock timeout ({timeout}s) exceeded")
            break

        # Read timeout: fixed for the first 3 attempts (quick probe of
        # transient stalls), then doubles from attempt 4 onward to accommodate
        # genuinely slow upstream paths.  With inactivity_s=120:
        #   attempts 1-3: 120s, attempt 4: 240s, 5: 480s, 6: 960s
        read_s = min(
            inactivity_s * (2 ** min(max(attempt - 3, 0), 10)),
            MAX_ENV_TIMEOUT_S,
        )
        http_timeout = httpx.Timeout(
            connect=30.0,
            read=read_s,
            write=120.0,
            pool=5.0,
        )
        t_attempt = time.monotonic()
        try:
            with (
                _gateway_client(http_timeout) as client,
                client.stream(
                    "POST",
                    f"http://127.0.0.1:{gateway_port}/v1/chat/completions",
                    json=body,
                    headers={
                        "Authorization": f"Bearer {auth_token}",
                        "Content-Type": "application/json",
                    },
                ) as resp,
            ):
                resp.raise_for_status()
                failure = _completion_error(resp)
                if failure:
                    _set_agent_error(failure)
                    log(f"  [ERROR] Multimodal gateway failed: {failure}")
                    return ""
            last_exc = None
            succeeded = True
            break
        except httpx.HTTPStatusError as exc:
            wall = time.monotonic() - t_attempt
            body_text = ""
            try:
                body_text = (exc.response.text or "")[:200]
            except Exception:
                pass
            ctx = diag_tpl.format(cls=type(exc).__name__, wall=wall,
                                  attempt=attempt, read_s=read_s)
            reason = f"http_status_{exc.response.status_code}: {body_text} {ctx}"
            log(f"  [ERROR] HTTP API /v1/chat/completions failed: {reason}")
            _set_agent_error(reason)
            return ""
        except _RETRYABLE as exc:
            wall = time.monotonic() - t_attempt
            ctx = diag_tpl.format(cls=type(exc).__name__, wall=wall,
                                  attempt=attempt, read_s=read_s)
            log(f"  [WARNING] HTTP stall ({type(exc).__name__}) attempt "
                f"{attempt}/{max_retries + 1} wall={wall:.0f}s")
            last_exc = exc
            continue
        except httpx.RequestError as exc:
            wall = time.monotonic() - t_attempt
            ctx = diag_tpl.format(cls=type(exc).__name__, wall=wall,
                                  attempt=attempt, read_s=read_s)
            reason = f"http_error: {exc!r} {ctx}"
            log(f"  [ERROR] HTTP API /v1/chat/completions failed: {reason}")
            _set_agent_error(reason)
            return ""

    if last_exc is not None:
        wall = time.monotonic() - t0
        ctx = diag_tpl.format(cls=type(last_exc).__name__, wall=wall,
                              attempt=attempt, read_s=read_s)
        reason = f"http_timeout_after_{wall:.0f}s {ctx}"
        log(f"  [ERROR] HTTP API exhausted {max_retries + 1} attempts, "
            f"last error: {type(last_exc).__name__} {ctx}")
        _set_agent_error(reason)
        return ""

    # Deadline exceeded without a successful response.  A response that
    # finished streaming after the deadline is kept: the gateway has already
    # run the whole turn and written its session.
    if not succeeded:
        wall = time.monotonic() - t0
        reason = f"http_wall_clock_timeout_{wall:.0f}s (limit={timeout}s)"
        _set_agent_error(reason)
        return ""

    session_file = _find_new_session_by_timestamp(before, key_prefix, max_ts_before)
    if not session_file:
        session_file = before.latest(key_prefix)
    if not session_file:
        _set_agent_error("session_file_missing")
    return session_file


def _session_updates(
    directory: Path, key_prefix: str
) -> Iterator[tuple[int | float, dict]]:
    """Read the same usable timestamps before and after each gateway attempt."""
    import math

    try:
        with open(directory / "sessions.json", encoding="utf-8") as f:
            index = json.load(f)
    except (OSError, ValueError, RecursionError):
        return

    if not isinstance(index, dict):
        return
    for key, entry in index.items():
        if not key.startswith(key_prefix) or not isinstance(entry, dict):
            continue
        ts = entry.get("updatedAt")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            continue
        if isinstance(ts, float) and not math.isfinite(ts):
            continue
        if ts > 0:
            yield ts, entry


def _max_updated_at_for_prefix(sessions_dir: str, key_prefix: str) -> int | float:
    updates = _session_updates(Path(sessions_dir), key_prefix)
    return max((ts for ts, _ in updates), default=0)


def _find_new_session_by_timestamp(
    before: SessionSnapshot, key_prefix: str, after_ts: float
) -> str:
    """Find a session file via sessions.json by looking for new entries
    whose ``updatedAt`` is strictly greater than *after_ts*.

    Retries briefly because sessions.json may not be flushed to disk
    immediately after the API response is sent.
    """
    for _ in range(10):
        best_ts = after_ts
        best_sid = ""
        for ts, entry in _session_updates(before.directory, key_prefix):
            sid = entry.get("sessionId")
            if not isinstance(sid, str) or not sid.strip() or not sid.isprintable():
                continue
            if ts > best_ts:
                best_ts = ts
                best_sid = sid

        session = before.by_id(best_sid)
        if session:
            return session

        time.sleep(0.1)

    return ""


# ── CLI agent ────────────────────────────────────────────────────────────────


def _read_err_tail(err_log: str, n: int = 200) -> str:
    """Best-effort tail of *err_log* (last *n* chars), single line, stripped.

    Used to embed CLI failure context into the structured error reason.
    """
    try:
        with open(err_log, "rb") as f:
            try:
                f.seek(-n, os.SEEK_END)
            except OSError:
                f.seek(0)
            data = f.read()
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace").strip()
    # Collapse newlines so reason fits on one log line.
    return " ".join(text.split())[-n:]


_SIGKILL: int | None = getattr(signal, "SIGKILL", None)


def _capture_process_group(proc: subprocess.Popen) -> int | None:
    """Capture *proc*'s process group ID while it is still unreaped."""
    getpgid = getattr(os, "getpgid", None)
    pid = getattr(proc, "pid", None)
    if getpgid is None or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        pgid = getpgid(pid)
    except (ProcessLookupError, OSError):
        return None
    return pgid if isinstance(pgid, int) and not isinstance(pgid, bool) and pgid > 0 else None


def _is_proc_running(proc: subprocess.Popen) -> bool:
    """Return True when *proc* exposes ``poll()`` and has not been reaped."""
    poll = getattr(proc, "poll", None)
    return callable(poll) and poll() is None


def _signal_process_group(
    proc: subprocess.Popen,
    sig: int | None,
    *,
    pgid: int | None = None,
) -> None:
    """Best-effort signal of a CLI process group (or *proc* when non-POSIX).

    Using a pre-captured *pgid* avoids calling ``os.getpgid(proc.pid)`` after
    ``proc`` has been reaped, when ``proc.pid`` either no longer exists
    (leaking grandchildren) or may have been recycled to an unrelated process.
    """
    killpg = getattr(os, "killpg", None)
    if killpg is not None and sig is not None:
        target_pgid = pgid
        if target_pgid is None and _is_proc_running(proc):
            target_pgid = _capture_process_group(proc)
        if target_pgid is not None and target_pgid > 0:
            try:
                killpg(target_pgid, sig)
                return
            except ProcessLookupError:
                return
            except OSError:
                pass
    if _is_proc_running(proc):
        action = getattr(
            proc, "terminate" if sig == signal.SIGTERM else "kill", None
        )
        if callable(action):
            try:
                action()
            except (ProcessLookupError, OSError):
                pass


def _terminate_process_group(
    proc: subprocess.Popen,
    pgid: int | None = None,
) -> None:
    """Best-effort SIGKILL of the CLI process group to reap orphan grandchildren.

    The CLI is launched with ``start_new_session=True`` so it becomes a process
    group leader; killing the whole group ensures any background workers it
    spawned do not survive as orphans.  ProcessLookupError/OSError are ignored
    because the group may already be gone.
    """
    _signal_process_group(proc, _SIGKILL, pgid=pgid)


def _wait_agent_cli(
    proc: subprocess.Popen,
    proc_timeout: int,
    timeout_label: str,
) -> bool:
    """Wait for a CLI subprocess and always reap its process group.

    Captures the process group ID before ``communicate()`` reaps *proc* so
    ``finally`` can still ``SIGKILL`` surviving background grandchildren without
    querying ``os.getpgid()`` on a reaped (or recycled) PID, and reaps *proc*
    on interruption (such as ``KeyboardInterrupt``) to avoid zombies.
    """
    pgid: int | None = None
    timed_out = False
    try:
        pgid = _capture_process_group(proc)
        proc.communicate(timeout=proc_timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        log(f"  [WARNING] {timeout_label} timed out after {proc_timeout}s")
        _signal_process_group(proc, signal.SIGTERM, pgid=pgid)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            _signal_process_group(proc, _SIGKILL, pgid=pgid)
            proc.wait()
    finally:
        # Reap any background grandchildren the CLI may have left behind.
        _signal_process_group(proc, _SIGKILL, pgid=pgid)
        if _is_proc_running(proc):
            wait = getattr(proc, "wait", None)
            if callable(wait):
                try:
                    wait()
                except OSError:
                    pass
    return timed_out


# The tested npm release predates --message-file. Supply only a path to
# exec, then restore --message in the CLI process. A second exec would hit
# the same argument limit. The prompt is data, never part of the program.
_PINNED_CLI = """
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
const value = process.argv.indexOf("--message") + 1;
process.argv[value] = readFileSync(process.argv[value], "utf8");
process.env.OPENCLAW_NO_RESPAWN = "1";
await import(pathToFileURL(process.argv[1]).href);
"""


def _pinned_cli_entry() -> Path | None:
    """Recognize only the standard npm entry point of the tested legacy CLI."""
    executable = shutil.which("openclaw")
    if not executable:
        return None
    entry = Path(executable).resolve()
    if entry.name != "openclaw.mjs":
        return None
    try:
        manifest = json.loads(entry.with_name("package.json").read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict) or manifest.get("name") != "openclaw":
        return None
    return entry if manifest.get("version") == "2026.4.22" else None


@contextmanager
def _agent_cli(
    session_id: str,
    message: str,
    timeout: int,
    agent_id: str | None,
    result_path: str,
    err_log: str,
) -> Iterator[subprocess.Popen | None]:
    """Keep the prompt file alive until the caller has reaped the CLI."""
    flags = ["--thinking", "high", "--timeout", str(timeout), "--json"]
    if agent_id:
        flags.extend(["--agent", agent_id])
    target = ["agent", "--session-id", session_id]
    cmd = ["openclaw", *target, "--message", message, *flags]
    with open(result_path, "w") as out, open(err_log, "w") as err:
        try:
            proc = subprocess.Popen(cmd, stdout=out, stderr=err, start_new_session=True)
        except OSError as exc:
            if exc.errno != errno.E2BIG:
                raise
        else:
            yield proc
            return

        # Only exec rejected the argument list. Never replay a started turn.
        with tempfile.TemporaryDirectory(prefix="ce-prompt-") as folder:
            path = Path(folder) / "message.txt"
            path.write_bytes(message.encode("utf-8"))
            entry = _pinned_cli_entry()
            if entry is None:
                cmd = ["openclaw", *target, "--message-file", str(path), *flags]
            else:
                node = ["node", "--input-type=module", "--eval", _PINNED_CLI, "--"]
                cmd = [*node, str(entry), *target, "--message", str(path), *flags]
            try:
                proc = subprocess.Popen(
                    cmd, stdout=out, stderr=err, start_new_session=True
                )
            except OSError as exc:
                if exc.errno != errno.E2BIG:
                    raise
                _set_agent_error("cli_argument_list_too_long")
                yield None
                return
            yield proc


def run_agent(session_id: str, task_yaml: str, timeout: int,
              agent_id: str | None = None) -> str:
    """Run openclaw agent and return session file path (or empty on failure).

    When the task prompt includes attachments (images), the first turn is sent
    via the HTTP /v1/chat/completions API so that images are correctly
    recognised by the model.  Text-only tasks use the CLI ``--message`` path.

    When *agent_id* is provided, the agent command uses ``--agent <id>`` so
    the gateway routes the request to the correct isolated agent (with its
    own MCP tool allowlist).
    """
    task = load_task_yaml(task_yaml)
    prompt = task.get("prompt", {})
    text = prompt if isinstance(prompt, str) else prompt.get("text", "")
    attachments = prompt.get("attachments", []) if isinstance(prompt, dict) else []

    task_dir = str(Path(task_yaml).parent)
    image_attachments: list = []
    text_attachments: list = []
    for attachment in attachments:
        att_path = Path(attachment)
        if not att_path.is_absolute():
            att_path = (Path(task_dir) / attachment).resolve()
        if not att_path.exists():
            log(f"  [WARNING] attachment not found, skipping: {att_path}")
            continue
        mime_type, _ = mimetypes.guess_type(str(att_path))
        if (mime_type or "").startswith("image/"):
            image_attachments.append(attachment)
        else:
            text_attachments.append(attachment)

    _clear_agent_error()

    if image_attachments:
        # Mixed or image-only: still go via multimodal HTTP API.
        return _run_first_turn_via_api(text, image_attachments,
                                       text_attachments, timeout, agent_id,
                                       task_dir)

    # ── Text-only path (CLI behaviour, with inlined text attachments) ──────
    message = text
    for attachment in text_attachments:
        att_path = Path(attachment)
        if not att_path.is_absolute():
            att_path = (Path(task_dir) / attachment).resolve()
        try:
            body = att_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            log(f"  [WARNING] failed to read text attachment {att_path}: {exc}")
            continue
        message = (
            f"{message}\n\n--- attachment: {att_path.name} ---\n{body}"
        )
    result_path = f"/tmp/openclaw_agent_result_{session_id}.json"
    err_log = f"/tmp/openclaw_agent_{session_id}.err"

    # Process timeout = agent timeout + 60s grace for gateway response + cleanup
    proc_timeout = timeout + 60

    sessions_dir = _agent_sessions_dir(agent_id) if agent_id else SESSIONS_DIR
    before = SessionSnapshot(Path(sessions_dir))
    with _agent_cli(
        session_id, message, timeout, agent_id, result_path, err_log
    ) as proc:
        if proc is None:
            return ""
        timed_out = _wait_agent_cli(proc, proc_timeout, "Agent process")

    rc = proc.returncode
    if timed_out:
        _set_agent_error(f"cli_timeout_after_{proc_timeout}s")
        return ""
    elif rc is not None and rc != 0:
        _set_agent_error(f"cli_exit_{rc}: {_read_err_tail(err_log)}")
        return ""

    result_json = _completed_cli_result(result_path)
    if result_json is None:
        return ""

    # Extract actual session ID and find the session file
    actual_session_id = _extract_session_id_from_result(result_json)
    session_file = _find_session_file(
        session_id, before, reported_id=actual_session_id, first_turn=True
    )
    if not session_file and not last_agent_error():
        _set_agent_error("session_file_missing")
    return session_file


def _cli_reply(output: str) -> dict[str, Any]:
    """Read a gateway or embedded reply among line-oriented diagnostics."""
    decoder = json.JSONDecoder()
    pos = 0
    while pos < len(output):
        if output[pos].isspace():
            pos += 1
            continue
        # Decode a whole record, including pretty-printed objects. Never
        # search inside a log message or a payload for a nested reply.
        if output[pos] in "{[":
            try:
                data, pos = decoder.raw_decode(output, pos)
            except json.JSONDecodeError:
                pass
            else:
                if isinstance(data, dict) and "level" not in data:
                    reply = data.get("result", data)
                    meta = reply.get("meta") if isinstance(reply, dict) else None
                    if isinstance(meta, dict) and any(
                        key in meta
                        for key in ("agentMeta", "aborted", "stopReason", "error")
                    ):
                        return reply
        newline = output.find("\n", pos)
        if newline == -1:
            break
        pos = newline + 1
    return {}


def _completed_cli_result(result_path: str) -> dict[str, Any] | None:
    """Return None for an explicit turn failure, even when the CLI exited zero."""
    try:
        with open(result_path, encoding="utf-8-sig") as f:
            reply = _cli_reply(f.read())
    except (OSError, ValueError, RecursionError):
        # Keep transcript lookup for CLI versions without usable JSON.
        return {}

    meta = reply.get("meta", {})
    reason = meta.get("stopReason")
    error = meta.get("error")
    kind = error.get("kind") if isinstance(error, dict) else None
    if meta.get("aborted") is True or reason == "aborted":
        reason = "aborted"
    elif isinstance(kind, str) and kind.strip():
        reason = "error"
    if reason in session_order.FAILED_STOP_REASONS:
        _set_agent_error(f"cli_turn_{reason}")
        return None
    return reply


def _extract_session_id_from_result(result_json: dict[str, Any]) -> str:
    agent_meta = result_json.get("meta", {}).get("agentMeta")
    sid = agent_meta.get("sessionId") if isinstance(agent_meta, dict) else None
    return sid if isinstance(sid, str) else ""


def _find_session_file(
    session_id: str,
    before: SessionSnapshot,
    *,
    reported_id: str = "",
    first_turn: bool = False,
) -> str:
    """Match the CLI session even when a concurrent run writes a newer file."""
    expected = reported_id or session_id
    direct = before.by_id(expected)
    if direct:
        recorded = read_session_id(Path(direct))
        return direct if not recorded or recorded == expected else ""
    return before.cli_fallback(
        expected, allow_generated=not reported_id, first_turn=first_turn
    )


def _get_last_assistant_has_tool_calls(session_file: str) -> bool | None:
    """Return None for no reply and raise FailedTurn for a failed reply."""

    def has_tool_calls(msg: dict) -> bool:
        content = msg.get("content")
        return isinstance(content, list) and any(
            isinstance(block, dict) and block.get("type") == "toolCall"
            for block in content
        )

    def turn(msg: dict) -> dict | None:
        # An empty row cannot answer a prompt or clear a pending tool call.
        if (
            msg["role"] == "user"
            or session_order.failed_stop_reason(msg)
            or has_tool_calls(msg)
            or (session_order.message_text(msg) or "").strip()
        ):
            return msg
        return None

    latest = session_order.latest_value(session_file, turn, None)
    if latest is None or latest["role"] == "user":
        return None
    # Check after ordering so a completed retry can supersede a failure.
    reason = session_order.failed_stop_reason(latest)
    if reason:
        raise session_order.FailedTurn(reason)
    return has_tool_calls(latest)


def _build_conversation_for_user_agent(session_file: str) -> list:
    """Keep file order unless every dialogue message has a usable time."""
    messages = []
    timed = True
    try:
        for instant, msg in session_order.dialogue_messages(session_file):
            if instant is None:
                timed = False
            if (
                session_order.failed_stop_reason(msg)
                in session_order.INTERRUPTED_STOP_REASONS
            ):
                continue
            text = session_order.message_text(msg)
            if text and (msg["role"] == "user" or text.strip()):
                messages.append((instant, {"role": msg["role"], "text": text}))
    except session_order.InvalidHistory:
        return []
    except (OSError, ValueError):
        timed = False
    if timed:
        messages.sort(key=lambda row: row[0])
    return [message for _, message in messages]


def _call_user_agent_llm(ua_config: dict, persona: str,
                          conversation: list) -> str | None:
    """Call the UserAgent LLM to generate a simulated user response.

    Uses the same prompt format as claw-eval's UserAgent class.
    Returns the response text, or None if user is satisfied ([DONE]).

    An unreachable UA endpoint (missing openai package, blank reply, or
    every retry exhausted) also returns None but records the reason via
    ``_set_agent_error`` so callers can distinguish an outage from
    satisfaction instead of grading a truncated dialogue.
    """
    import random

    _clear_agent_error()

    system_prompt = f"""你是一个模拟用户。你的任务是根据以下人设与AI助手进行对话。

## 你的人设
{persona}

## 规则
1. 始终保持人设角色，用自然口语回复，不要暴露你是AI
2. 根据助手的提问如实回答（基于你的人设信息）
3. 如果助手问了你人设中没有的信息，说"不太清楚具体数字"或类似自然回复
4. 如果助手已经给出了完整的计算结果和建议，且你没有更多问题，输出 [DONE]
5. 如果你对回答满意或助手已充分回答了你的问题，输出 [DONE]
6. 回复要简短自然，像真实用户一样（1-3句话）
"""

    # Format transcript
    lines = []
    for msg in conversation:
        if msg["role"] == "user":
            text = msg["text"]
            if text.startswith("[user_agent]"):
                text = text[len("[user_agent]"):].strip()
            lines.append(f"[用户]: {text}")
        elif msg["role"] == "assistant":
            lines.append(f"[助手]: {msg['text']}")
    transcript = "\n".join(lines)

    user_msg = (
        f"以下是到目前为止的对话：\n\n{transcript}\n\n"
        "请根据你的人设回复助手的最新消息。如果你满意了就输出 [DONE]。"
    )

    try:
        from openai import OpenAI
    except ImportError:
        log("[WARNING] openai package not available for UserAgent")
        _set_agent_error("user_agent_llm_unavailable: openai package missing")
        return None

    try:
        client = OpenAI(
            api_key=ua_config["api_key"],
            base_url=ua_config["base_url"],
        )
    except Exception as exc:
        detail = type(exc).__name__
        log(f"[WARNING] UserAgent OpenAI client initialization failed: {detail}")
        _set_agent_error(f"user_agent_llm_init_failed: {detail}")
        return None

    max_retries = 10
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            resp = client.chat.completions.create(
                model=ua_config["model_id"],
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_msg},
                ],
                temperature=0.7,
                max_tokens=65536,
            )
            choice = resp.choices[0]
            # Even a partial reply can contain [DONE]. Check the provider's
            # termination reason before interpreting or forwarding any text.
            reason = getattr(choice, "finish_reason", None)
            if reason in ("length", "content_filter"):
                _set_agent_error(f"user_agent_llm_incomplete: {reason}")
                return None
            text = (choice.message.content or "").strip()
            if "[DONE]" in text:
                return None
            if text:
                return text
            _set_agent_error("user_agent_llm_empty_response")
            return None
        except Exception as exc:
            last_exc = exc
            delay = min(2 ** (attempt + 1), 16) + random.uniform(0, 1)
            log(f"  [user-agent-retry] {type(exc).__name__}, "
                f"attempt {attempt + 1}/{max_retries}, waiting {delay:.1f}s ...")
            time.sleep(delay)

    detail = type(last_exc).__name__ if last_exc else "unknown"
    _set_agent_error(f"user_agent_llm_failed_after_{max_retries}_retries: {detail}")
    return None


def _run_agent_continue(session_id: str, message: str, timeout: int,
                        agent_id: str | None = None, *, transcript_id: str | None = None) -> str:
    """Continue an existing openclaw agent session with a new message.

    Returns session file path or empty string on failure.
    """
    result_path = f"/tmp/openclaw_agent_result_{session_id}_cont.json"
    err_log = f"/tmp/openclaw_agent_{session_id}_cont.err"

    # The gateway may choose its own session ID. Keep the trial ID for log cleanup.
    target_id = transcript_id or session_id
    proc_timeout = timeout + 60

    _clear_agent_error()
    # A previous round already created the target. The gateway may also
    # return a different ID, so take the snapshot before each continuation.
    sessions_dir = _agent_sessions_dir(agent_id) if agent_id else SESSIONS_DIR
    before = SessionSnapshot(Path(sessions_dir))
    with _agent_cli(
        target_id, message, timeout, agent_id, result_path, err_log
    ) as proc:
        if proc is None:
            return ""
        timed_out = _wait_agent_cli(proc, proc_timeout, "Agent continue process")

    rc = proc.returncode
    if timed_out:
        _set_agent_error(f"cli_timeout_after_{proc_timeout}s")
        return ""
    elif rc is not None and rc != 0:
        _set_agent_error(f"cli_exit_{rc}: {_read_err_tail(err_log)}")
        return ""

    result_json = _completed_cli_result(result_path)
    if result_json is None:
        return ""

    actual_id = _extract_session_id_from_result(result_json)
    session_file = _find_session_file(target_id, before, reported_id=actual_id)
    if not session_file and not last_agent_error():
        _set_agent_error("session_file_missing")
    return session_file


_CJK_RUN = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+)")


def _tokenize(text: str) -> set[str]:
    """Split *text* into a token set for similarity comparison.

    English words are split on whitespace.  CJK runs are decomposed into
    character bigrams (mirroring the agentsight loop-detector strategy) so
    that overlap reflects phrase-level similarity rather than the near-100%
    character-set overlap that raw ``set(text)`` produces for Chinese.
    """
    tokens: set[str] = set()
    for word in text.split():
        parts = _CJK_RUN.split(word)
        if len(parts) == 1:
            tokens.add(word.lower())
            continue
        # Captured runs occupy odd positions. Keep quantities and identifiers
        # between them without forming bigrams across those boundaries.
        for run in parts[1::2]:
            if len(run) == 1:
                tokens.add(run)
            else:
                tokens.update(a + b for a, b in zip(run, run[1:]))
        for part in parts[::2]:
            if any(ch.isalnum() for ch in part):
                tokens.add(part.lower())
    return tokens


def _is_repetitive(reply: str, history: list[str], threshold: float = 0.7) -> bool:
    """Check if reply is too similar to any previous UA reply (token overlap)."""
    reply_tokens = _tokenize(reply)
    for prev in history:
        prev_tokens = _tokenize(prev)
        if not reply_tokens or not prev_tokens:
            continue
        overlap = len(reply_tokens & prev_tokens) / max(len(reply_tokens), len(prev_tokens))
        if overlap >= threshold:
            return True
    return False


@dataclass
class DialogueProgress:
    """Evidence from one trial, retained until its trace is converted."""

    rounds: int = 0
    done: bool = False


def run_agent_with_user_agent(session_id: str, task_yaml: str, timeout: int,
                               ua_config: dict,
                               agent_id: str | None = None, *,
                               progress: DialogueProgress | None = None) -> str:
    """Run openclaw agent with multi-round UserAgent dialogue support.

    For C tasks (user_agent enabled), implements:
    1. Initial agent run with task prompt
    2. If agent finishes without tool calls, invoke UserAgent LLM
    3. If UserAgent responds, continue agent with UserAgent's reply
    4. Repeat until UserAgent says [DONE] or max_rounds reached

    Returns session file path.
    """
    task = load_task_yaml(task_yaml)
    ua_task_cfg = task.get("user_agent", {})
    persona = ua_task_cfg.get("persona", "")
    max_rounds = ua_task_cfg.get("max_rounds", 8)

    # Step 1: Initial run
    log(f"  [user-agent] Starting multi-round dialogue (max_rounds={max_rounds})")
    session_file = run_agent(session_id, task_yaml, timeout, agent_id=agent_id)
    if not session_file:
        return ""

    # Multi-round loop
    ua_replies: list[str] = []
    repetition_count = 0
    previous_conversation = None

    # Check the initial turn and every continuation, including the last
    # permitted one. A fresh transcript can end at the user's question.
    for completed in range(max_rounds + 1):
        try:
            pending_tools = _get_last_assistant_has_tool_calls(session_file)
        except session_order.FailedTurn as exc:
            _set_agent_error(f"dialogue_turn_{exc}")
            return ""
        # A file update or session rotation can replay the previous answer.
        # Compare the visible history, not the answer alone. A new question
        # can legitimately receive the same words, even on the last round.
        conversation = _build_conversation_for_user_agent(session_file)
        if pending_tools is None or (
            not pending_tools and conversation == previous_conversation
        ):
            _set_agent_error("dialogue_reply_missing")
            return ""
        if progress is not None:
            progress.rounds = completed
        if completed == max_rounds:
            break
        if pending_tools:
            log(f"  [user-agent] Agent still has tool calls, unexpected end")
            break

        round_num = completed + 1
        previous_conversation = conversation
        log(f"  [user-agent] Round {round_num}/{max_rounds}: calling UserAgent LLM...")

        ua_reply = _call_user_agent_llm(ua_config, persona, conversation)

        if ua_reply is None:
            ua_error = last_agent_error()
            if ua_error:
                # UA endpoint outage (missing openai package, blank reply, or
                # exhausted retries) — fail the trial so both callers mark it
                # errored instead of grading a truncated dialogue as satisfied.
                log(f"  [user-agent] UserAgent LLM failed at round "
                    f"{round_num} ({ua_error})")
                return ""
            if progress is not None:
                progress.done = True
            log(f"  [user-agent] User satisfied ([DONE]) at round {round_num}")
            break

        if _is_repetitive(ua_reply, ua_replies):
            repetition_count += 1
            if repetition_count >= 2:
                log(f"  [user-agent] Repetitive replies detected ({repetition_count}x), "
                    f"stopping at round {round_num}")
                break
        else:
            repetition_count = 0

        ua_replies.append(ua_reply)
        log(f"  [user-agent] Round {round_num}: {ua_reply[:100]}...")

        # Continue agent session with UserAgent's reply
        ua_message = f"[user_agent]\n{ua_reply}"
        path = Path(session_file)
        session_file = _run_agent_continue(
            session_id,
            ua_message,
            timeout,
            agent_id=agent_id,
            transcript_id=read_session_id(path) or path.stem,
        )
        if not session_file:
            log(f"  [user-agent] Failed to continue session at round {round_num}")
            break

    return session_file
