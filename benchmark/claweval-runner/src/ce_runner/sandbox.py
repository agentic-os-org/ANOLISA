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

"""Sandbox (Docker-based) task execution."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import pathlib
import stat
import sys
import tempfile
import time
import unicodedata
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable

import httpx

from .agent import DialogueProgress, last_agent_error, run_agent, run_agent_with_user_agent
from ._common import DEFAULT_AGENT_TIMEOUT_S, load_task_yaml, log, validate_task_id
from .json_validation import loads_for_rewrite
from .sandbox_helpers import resolve_sandbox_image, sandbox_run_id
from .snapshot_images import sandbox_reference_paths
from .user_agent_config import (
    load_user_agent_settings,
    user_agent_dialogue_enabled,
)
from .worker_paths import has_control_chars, validate_dir_path, validate_file_path

if TYPE_CHECKING:
    from claw_eval.models.task import TaskDefinition
    from claw_eval.runner.sandbox_runner import ContainerHandle, SandboxRunner


_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_INVALID_FILENAME_CHARS = frozenset('<>:"|?*')


def _reject_unsafe_write_target(path: Path) -> None:
    """Reject existing symlink or directory targets before atomic replacement."""
    if not os.path.lexists(path):
        return
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Refusing to overwrite symlink target: {path}")
    if stat.S_ISDIR(st.st_mode):
        raise ValueError(f"Refusing to overwrite directory target: {path}")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write *data* atomically via temp file + fsync + replace, rejecting symlinks."""
    _reject_unsafe_write_target(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        _reject_unsafe_write_target(path)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _encode_json(payload: object) -> bytes:
    """Encode *payload* as UTF-8 JSON, rejecting unencodable text upfront."""
    try:
        return json.dumps(
            payload, indent=2, ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("JSON payload contains invalid UTF-8 surrogates") from None


def _atomic_write_json(path: Path, payload: object) -> None:
    """Write *payload* as UTF-8 JSON atomically via temp file + fsync + replace."""
    _reject_unsafe_write_target(path)
    _atomic_write_bytes(path, _encode_json(payload))


def _resolve_snapshot_timeout(task_data: dict) -> float:
    """Return a valid positive finite snapshot timeout in seconds (default 10.0)."""
    env_cfg = task_data.get("environment")
    raw = env_cfg.get("env_snapshot_timeout", 10.0) if isinstance(env_cfg, dict) else 10.0
    if isinstance(raw, bool) or raw is None:
        return 10.0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 10.0
    if not math.isfinite(val) or val <= 0:
        return 10.0
    return val


def _decode_json_object(resp: httpx.Response, endpoint: str) -> tuple[dict | None, str | None]:
    """Decode *resp* as a JSON dict and surface HTTP >= 400 or schema errors cleanly."""
    status_code = getattr(resp, "status_code", 200)
    try:
        payload = loads_for_rewrite(resp.content)
    except Exception as exc:
        if isinstance(status_code, int) and status_code >= 400:
            return None, f"{endpoint} returned HTTP {status_code}: {exc}"
        return None, f"{endpoint} returned invalid JSON: {exc}"

    if not isinstance(payload, dict):
        if isinstance(status_code, int) and status_code >= 400:
            return (
                None,
                f"{endpoint} returned HTTP {status_code}: expected JSON object, "
                f"got {type(payload).__name__}",
            )
        return None, f"{endpoint} returned unexpected JSON {type(payload).__name__}"

    if isinstance(status_code, int) and status_code >= 400:
        detail = (
            payload.get("error")
            or payload.get("detail")
            or payload.get("message")
            or f"HTTP {status_code}"
        )
        return None, f"{endpoint} returned HTTP {status_code}: {detail}"

    return payload, None


def trial_error_message(exc: Exception) -> str:
    # Dispatch and aggregation use a nonempty error to identify failed trials.
    message = str(exc)
    return message if message.strip() else type(exc).__name__


def _normalize_read_response(data: dict) -> dict:
    """Convert media-format /read responses to the standard encoding/content format.

    The /read endpoint returns a media-format response for image files
    (with "frames" containing image_b64) instead of the simple
    {"encoding": "base64", "content": ...} that save_env_snapshot and graders
    (VisualGraderMixin.collect_screenshots_from_snapshot) expect. Extract the
    raw image data from the first valid frame so downstream consumers see a
    uniform schema. Non-media or error responses are returned unchanged.
    """
    if (
        not isinstance(data, dict)
        or data.get("encoding")
        or data.get("error")
        or data.get("status") == "error"
    ):
        return data
    frames = data.get("frames")
    if isinstance(frames, list):
        for frame in frames:
            if isinstance(frame, dict):
                image_b64 = frame.get("image_b64")
                if isinstance(image_b64, str) and image_b64:
                    return {
                        "content": image_b64,
                        "encoding": "base64",
                        "mime_type": frame.get("mime_type") or "image/png",
                    }
    return data


def _file_capture_error(message: str) -> dict:
    # A successful /read can also return an error, e.g. a missing answer.
    # Keep that task outcome distinct from a response we could not collect.
    return {"error": message, "capture_failed": True}


def _normalize_sandbox_url(sandbox_url: object) -> str:
    """Validate *sandbox_url* and strip surrounding whitespace and trailing slashes."""
    if not isinstance(sandbox_url, str) or has_control_chars(sandbox_url):
        raise ValueError(
            "sandbox_url must be a valid URL string without control characters"
        )
    base_url = sandbox_url.strip().rstrip("/")
    if not base_url:
        raise ValueError("sandbox_url must not be empty")
    return base_url


def _read_snapshot_file(client: httpx.Client, sandbox_url: str, path: str) -> dict:
    try:
        base_url = _normalize_sandbox_url(sandbox_url)
        response = client.post(f"{base_url}/read", json={"path": path})
        data, error = _decode_json_object(response, "/read")
        if error is not None:
            return _file_capture_error(error)
        return _normalize_read_response(data)
    except (httpx.HTTPError, OSError, ValueError) as exc:
        return _file_capture_error(trial_error_message(exc))


def collect_env_snapshot(sandbox_url: str, task_data: dict) -> dict:
    """Collect environment data from sandbox container after agent loop.

    Runs env_snapshot_commands and reads declared outputs and grader PNGs.
    """
    base_url = _normalize_sandbox_url(sandbox_url)
    task_data = task_data if isinstance(task_data, dict) else {}
    timeout = _resolve_snapshot_timeout(task_data)
    client = httpx.Client(timeout=max(timeout + 5.0, 15.0), trust_env=False)
    snapshot: dict = {}

    raw_commands = task_data.get("env_snapshot_commands")
    commands = raw_commands if isinstance(raw_commands, list) else []
    raw_files = task_data.get("env_snapshot_files")
    file_patterns = raw_files if isinstance(raw_files, list) else []

    try:
        # Run commands first (they may generate files we need to collect)
        for cmd in commands:
            if not isinstance(cmd, str) or not cmd.strip() or "\x00" in cmd:
                err = f"Invalid env_snapshot command: {cmd!r}"
                snapshot[f"cmd:{cmd}"] = {"error": err}
                log(f"  [WARNING] env_snapshot command failed: {err}")
                continue
            try:
                resp = client.post(
                    f"{base_url}/exec",
                    json={"command": cmd, "timeout_seconds": timeout},
                )
                cmd_result, err = _decode_json_object(resp, "/exec")
                if err is not None:
                    snapshot[f"cmd:{cmd}"] = {"error": err}
                    log(f"  [WARNING] env_snapshot command failed: {cmd}: {err}")
                    continue
                snapshot[f"cmd:{cmd}"] = cmd_result
                exit_code = cmd_result.get("exit_code", "?")
                stderr = str(cmd_result.get("stderr") or "")[:200]
                log(f"  [env_snapshot] cmd exit={exit_code}: {cmd[:80]}")
                if stderr:
                    log(f"  [env_snapshot]   stderr: {stderr}")
            except Exception as exc:
                snapshot[f"cmd:{cmd}"] = {"error": str(exc)}
                log(f"  [WARNING] env_snapshot command failed: {cmd}: {exc}")

        # Collect files
        for pattern in file_patterns:
            if (
                not isinstance(pattern, str)
                or not pattern.strip()
                or has_control_chars(pattern)
            ):
                err = f"Invalid env_snapshot file pattern: {pattern!r}"
                snapshot[f"file:{pattern}"] = _file_capture_error(err)
                log(f"  [WARNING] env_snapshot file failed: {err}")
                continue
            try:
                if "*" in pattern or "?" in pattern:
                    resp = client.post(
                        f"{base_url}/glob",
                        json={"pattern": pattern, "max_files": 50},
                    )
                    glob_result, err = _decode_json_object(resp, "/glob")
                    if err is not None:
                        snapshot[f"file:{pattern}"] = _file_capture_error(err)
                        log(f"  [WARNING] env_snapshot file failed: {pattern}: {err}")
                        continue
                    glob_error = glob_result.get("error")
                    glob_status = glob_result.get("status")
                    if glob_error or (
                        isinstance(glob_status, str)
                        and glob_status.strip().lower() == "error"
                    ):
                        raw_err = (
                            glob_error.strip()
                            if isinstance(glob_error, str)
                            else glob_error
                        )
                        detail = (
                            raw_err
                            or glob_result.get("detail")
                            or glob_result.get("message")
                            or "error status"
                        )
                        err = f"/glob returned error: {detail}"
                        snapshot[f"file:{pattern}"] = _file_capture_error(err)
                        log(f"  [WARNING] env_snapshot file failed: {pattern}: {err}")
                        continue
                    raw_file_list = glob_result.get("files")
                    if not isinstance(raw_file_list, list):
                        err = (
                            f"/glob returned invalid 'files' field "
                            f"({type(raw_file_list).__name__})"
                        )
                        snapshot[f"file:{pattern}"] = _file_capture_error(err)
                        log(f"  [WARNING] env_snapshot file failed: {pattern}: {err}")
                        continue
                    log(
                        f"  [env_snapshot] glob '{pattern}' -> {len(raw_file_list)} file(s)"
                    )
                    for f_entry in raw_file_list:
                        if (
                            not isinstance(f_entry, dict)
                            or not isinstance(f_entry.get("path"), str)
                            or not f_entry["path"].strip()
                            or has_control_chars(f_entry["path"])
                        ):
                            snapshot[f"file:{pattern}"] = _file_capture_error(
                                "/glob returned a malformed file entry"
                            )
                            log(
                                f"  [WARNING] env_snapshot glob '{pattern}' skipped "
                                f"malformed entry: {f_entry!r}"
                            )
                            continue
                        entry_path = f_entry["path"]
                        snapshot[f"file:{entry_path}"] = _read_snapshot_file(
                            client, base_url, entry_path
                        )
                else:
                    result = _read_snapshot_file(client, base_url, pattern)
                    snapshot[f"file:{pattern}"] = result
                    if result.get("capture_failed"):
                        log(
                            f"  [WARNING] env_snapshot file failed: {pattern}: {result['error']}"
                        )
            except Exception as exc:
                snapshot[f"file:{pattern}"] = _file_capture_error(
                    trial_error_message(exc)
                )
                log(f"  [WARNING] env_snapshot file failed: {pattern}: {exc}")

        # These files arrive after the agent exits. A declared output or
        # glob may already have captured a reference under the same key.
        for path in sandbox_reference_paths(task_data.get("sandbox_grader_files")):
            key = f"file:{path}"
            if key not in snapshot:
                snapshot[key] = _read_snapshot_file(client, base_url, path)
    finally:
        client.close()

    return snapshot


def _read_local_grader_file(task_root: Path, rel_path: object) -> bytes | None:
    """Validate and read a regular file strictly inside *task_root*.

    Returns ``None`` when a valid in-bounds relative path does not exist, so
    optional grader files remain skippable. Raises ``ValueError`` for invalid
    paths, traversal or symlink escapes, and non-regular files.
    """
    if not isinstance(rel_path, str):
        raise ValueError(
            "local_grader_files entry must be a string path, "
            f"got {type(rel_path).__name__}"
        )
    if (
        not rel_path
        or not rel_path.strip()
        or has_control_chars(rel_path)
        or rel_path.endswith(("/", "\\"))
    ):
        raise ValueError(f"Invalid local_grader_files path: {rel_path!r}")

    rel_posix = PurePosixPath(rel_path)
    rel_win = pathlib.PureWindowsPath(rel_path)
    if (
        rel_posix.is_absolute()
        or rel_posix.root
        or rel_win.is_absolute()
        or rel_win.drive
        or rel_win.root
        or not rel_posix.parts
        or ".." in rel_posix.parts
        or ".." in rel_win.parts
    ):
        raise ValueError(
            f"local_grader_files path must be relative to task directory: {rel_path!r}"
        )

    try:
        resolved = (task_root / rel_path).resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError(
            f"local_grader_files path cannot be resolved: {rel_path!r}: {exc}"
        ) from exc

    if resolved == task_root or not resolved.is_relative_to(task_root):
        raise ValueError(
            f"local_grader_files path escapes task directory: {rel_path!r}"
        )

    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(resolved, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(
            f"local_grader_files entry cannot be opened: {rel_path!r}: {exc}"
        ) from exc

    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(
                f"local_grader_files entry must be a regular file: {rel_path!r}"
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            return fh.read()
    finally:
        if fd >= 0:
            os.close(fd)


def attach_local_grader_files(
    env_snapshot: dict,
    task_def: TaskDefinition,
    task_dir: str,
    *,
    expected_sha256: dict[str, str | None] | None = None,
) -> None:
    """Populate host-side local grader files into *env_snapshot* before saving."""
    raw_files = getattr(task_def, "local_grader_files", None)
    if raw_files is None:
        raw_files = []
    if not isinstance(raw_files, (list, tuple)):
        raise ValueError(
            "local_grader_files must be a list or tuple, "
            f"got {type(raw_files).__name__}"
        )
    if expected_sha256 is not None and set(raw_files) != expected_sha256.keys():
        raise ValueError("Local grader file list changed after selection")
    if not raw_files:
        return

    try:
        task_root = validate_dir_path(task_dir, label="task_dir").resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError(
            f"Invalid task directory for local_grader_files: {exc}"
        ) from exc

    entries: dict[str, dict[str, str]] = {}
    for rel_path in raw_files:
        data = _read_local_grader_file(task_root, rel_path)
        if expected_sha256 is not None:
            digest = None if data is None else hashlib.sha256(data).hexdigest()
            if digest != expected_sha256[rel_path]:
                raise ValueError(
                    f"Local grader file changed after selection: {rel_path}"
                )
        if data is not None:
            entries[f"local_file:{rel_path}"] = {
                "encoding": "base64",
                "content": base64.b64encode(data).decode(),
            }
    env_snapshot.update(entries)


def _ensure_safe_snapshot_dir(snapshot_dir: Path) -> None:
    """Ensure *snapshot_dir* exists as a real directory, rejecting symlinks."""
    try:
        st = os.lstat(snapshot_dir)
    except FileNotFoundError:
        snapshot_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(snapshot_dir)
        except FileExistsError:
            st = os.lstat(snapshot_dir)
        else:
            return
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"snapshot directory must not be a symlink: {snapshot_dir}")
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"snapshot directory path is not a directory: {snapshot_dir}")


def _sanitize_snapshot_filename(file_path: str) -> str | None:
    """Return a safe, cross-platform basename for an extracted snapshot binary."""
    if not isinstance(file_path, str):
        return None
    raw_name = PurePosixPath(file_path.replace("\\", "/")).name
    if raw_name in ("", ".", ".."):
        return None

    meaningful = "".join(
        ch for ch in raw_name
        if unicodedata.category(ch) != "Cc" and ch not in _INVALID_FILENAME_CHARS
    ).strip(" .")
    if not meaningful:
        return None

    cleaned = "".join(
        "_" if (unicodedata.category(ch) == "Cc" or ch in _INVALID_FILENAME_CHARS) else ch
        for ch in raw_name
    ).rstrip(" .")
    if cleaned in ("", ".", ".."):
        return None

    first_segment = cleaned.split(".", 1)[0].strip(" ").upper()
    if first_segment in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def save_env_snapshot(snapshot: dict, trace_path: str, task_id: str) -> str:
    """Save env_snapshot to JSON file alongside the trace. Returns the JSON path."""
    resolved_trace = validate_file_path(trace_path, label="trace_path")
    if not snapshot:
        return ""

    snapshot_dir = resolved_trace.parent / f"{resolved_trace.stem}_snapshot"
    payload = {**snapshot, "env_snapshot_id": snapshot_dir.name}
    encoded = _encode_json(payload)
    _ensure_safe_snapshot_dir(snapshot_dir)

    # Save the full snapshot as JSON for grader
    snapshot_json_path = snapshot_dir / "env_snapshot.json"
    # Each attempt has its own capture directory, even for the same trial.
    _atomic_write_bytes(snapshot_json_path, encoded)

    # Also save binary files (screenshots, etc.) without clobbering env_snapshot.json
    # or duplicate basenames from distinct sandbox directories.
    used_names: set[str] = {"env_snapshot.json"}
    for key, entry in sorted(snapshot.items()):
        if not key.startswith("file:"):
            continue
        file_path = key[len("file:"):]
        if not (
            isinstance(entry, dict)
            and entry.get("encoding") == "base64"
            and isinstance(entry.get("content"), str)
            and entry["content"]
        ):
            continue
        filename = _sanitize_snapshot_filename(file_path)
        if filename is None:
            continue

        candidate = filename
        if candidate.lower() in used_names:
            p_name = PurePosixPath(filename)
            stem = p_name.stem or filename
            suffix = p_name.suffix
            counter = 2
            while True:
                candidate = f"{stem}_{counter}{suffix}"
                if candidate.lower() not in used_names:
                    break
                counter += 1

        out_path = snapshot_dir / candidate
        try:
            decoded = base64.b64decode(entry["content"], validate=True)
        except (binascii.Error, ValueError) as exc:
            log(
                f"  [WARNING] Skipping invalid base64 snapshot artifact "
                f"{file_path!r}: {exc}"
            )
            continue

        _atomic_write_bytes(out_path, decoded)
        used_names.add(candidate.lower())

    return str(snapshot_json_path)


def inject_sandbox_files(
    runner: SandboxRunner,
    handle: ContainerHandle,
    task_def: TaskDefinition,
    task_dir: str,
    *,
    grader: bool = False,
) -> None:
    """Check the successful upload count before using the sandbox."""
    if grader:
        field = "sandbox_grader_files"
        files = getattr(task_def, field, None)
        injected = runner.inject_grader_files(handle, task_def, task_dir=task_dir)
    else:
        field = "sandbox_files"
        files = getattr(task_def, field, None)
        if not files:
            # SandboxRunner uses the legacy manifest only without sandbox_files.
            field = "environment.fixtures"
            files = getattr(getattr(task_def, "environment", None), "fixtures", None)
        injected = runner.inject_files(handle, task_def, task_dir=task_dir)

    # A rejected write can leave a partial workspace without raising.
    if files and injected < len(files):
        raise RuntimeError(f"Incomplete {field} injection ({injected}/{len(files)})")


def _close_runner_resources(runner: object) -> None:
    """Close *runner* or its initialized client if a callable ``.close()`` exists."""
    close = getattr(runner, "close", None)
    if callable(close):
        try:
            close()
        except Exception as exc:
            log(f"  [sandbox] WARN: runner.close failed during teardown: {exc}")
        return
    runner_dict = getattr(runner, "__dict__", None)
    if not isinstance(runner_dict, dict):
        return
    closed_ids: set[int] = set()
    for attr in ("client", "_client", "_docker_client"):
        resource = runner_dict.get(attr)
        res_close = getattr(resource, "close", None)
        if resource is None or id(resource) in closed_ids or not callable(res_close):
            continue
        closed_ids.add(id(resource))
        try:
            res_close()
        except Exception as exc:
            log(f"  [sandbox] WARN: runner.{attr}.close failed during teardown: {exc}")


def execute_task_sandbox(task_yaml: str, task_dir: str, trace_dir: str,
                         model_config: dict, sandbox_image: str | None = None,
                         timeout: int = DEFAULT_AGENT_TIMEOUT_S,
                         gateway_port: int = 0,
                         ua_config: dict = None,
                         config_path: str | Path | None = None,
                         skip_cleanup_dirs: bool = False,
                         *, on_unarchived_session: Callable[[str], None] | None = None) -> dict:
    """Execute a sandbox task using openclaw agent with Docker container."""
    resolved_image = resolve_sandbox_image(sandbox_image)
    task_yaml = str(validate_file_path(task_yaml, label="task_yaml", must_exist=True))
    task_dir = str(validate_dir_path(task_dir, label="task_dir", must_exist=True))
    trace_dir = str(validate_dir_path(trace_dir, label="trace_dir"))
    if config_path is not None:
        config_path = str(validate_file_path(config_path, label="config_path"))
    from .infra import (_resolve_config_path, cleanup_mock_services,
                        configure_tools, kill_mcp_bridges, reset_services,
                        restart_gateway, start_mock_services, UserBusError)
    from claw_eval.config import SandboxConfig
    from claw_eval.models.task import TaskDefinition
    from claw_eval.runner.sandbox_runner import SandboxRunner

    task_def = TaskDefinition.from_yaml(task_yaml)
    task_id = validate_task_id(task_def.task_id)
    raw_task_data = load_task_yaml(task_yaml)
    task_data = raw_task_data if isinstance(raw_task_data, dict) else {}

    try:
        # --- Start Docker container ---
        sandbox_cfg = SandboxConfig(
            image=resolved_image,
        )
        runner = SandboxRunner(sandbox_cfg)

        run_id = sandbox_run_id(
            task_id, suffix=f"-{int(time.time())}-{os.getpid()}"
        )
        log(f"  [sandbox] Starting container claw-agent-{run_id}...")
        try:
            handle = runner.start_container(run_id=run_id)
        except BaseException:
            try:
                _close_runner_resources(runner)
            except BaseException as close_exc:
                log(
                    "  [sandbox] WARN: runner close interrupted during startup "
                    f"cleanup: {type(close_exc).__name__}"
                )
            raise
        injector = None
        tool_ctx = None
        succeeded = False
        session_file = None

        try:
            sandbox_url = handle.sandbox_url

            # --- Inject task files ---
            inject_sandbox_files(runner, handle, task_def, task_dir)

            # --- Configure MCP with sandbox bridge ---
            if config_path is not None:
                agent_id, injector, tool_ctx = configure_tools(
                    task_yaml, sandbox_url=sandbox_url, config_path=config_path
                )
            else:
                agent_id, injector, tool_ctx = configure_tools(
                    task_yaml, sandbox_url=sandbox_url
                )
            cleanup_mock_services()
            start_mock_services(task_yaml, task_dir)
            # The pinned services record successful health probes in their audit.
            reset_services(task_yaml, after_start=True)

            active_config_path = _resolve_config_path(config_path, context=tool_ctx)
            try:
                if not restart_gateway(active_config_path, gateway_port):
                    return {"task_id": task_id, "error": "Gateway restart timed out"}
            except UserBusError as e:
                return {"task_id": task_id, "error": f"Gateway user-bus check failed: {e}"}
            except RuntimeError as e:
                return {"task_id": task_id, "error": f"Gateway restart failed: {e}"}

            # Reserve a common stem for snapshots and any pre-conversion archive.
            snapshot_stem = f"{task_id}_{os.urandom(4).hex()}"
            temp_trace_path = os.path.join(trace_dir, f"{snapshot_stem}.jsonl")

            # --- Run openclaw agent ---
            session_id = f"claweval-{task_id}-{int(time.time())}-{os.getpid()}"

            # Use multi-round dialogue for user_agent tasks
            ua_enabled = user_agent_dialogue_enabled(
                load_user_agent_settings(task_data), ua_config
            )
            dialogue = DialogueProgress() if ua_enabled else None
            if dialogue is not None:
                if config_path is not None:
                    session_file = run_agent_with_user_agent(
                        session_id, task_yaml, timeout, ua_config,
                        agent_id=agent_id, progress=dialogue,
                        config_path=active_config_path,
                    )
                else:
                    session_file = run_agent_with_user_agent(
                        session_id, task_yaml, timeout, ua_config,
                        agent_id=agent_id, progress=dialogue,
                    )
            else:
                if config_path is not None:
                    session_file = run_agent(
                        session_id, task_yaml, timeout,
                        agent_id=agent_id, config_path=active_config_path,
                    )
                else:
                    session_file = run_agent(
                        session_id, task_yaml, timeout,
                        agent_id=agent_id,
                    )

            if not session_file:
                return {"task_id": task_id, "error": last_agent_error() or "No session file found"}

            # --- Inject grader-only files AFTER agent loop ---
            inject_sandbox_files(runner, handle, task_def, task_dir, grader=True)

            # --- Collect env snapshot + host local grader files before destroying container ---
            env_snapshot = collect_env_snapshot(sandbox_url, task_data)
            attach_local_grader_files(env_snapshot, task_def, task_dir)
            env_snapshot_path = save_env_snapshot(env_snapshot, temp_trace_path, task_id)

            # An empty capture still belongs to this run. Without a path the
            # converter would query the service again after teardown.
            audit_data_path = ""
            if task_data.get("services"):
                from .session_trace_converter import fetch_audit_data

                audit = fetch_audit_data(task_data)
                audit_path = (
                    Path(trace_dir) / "audit_snapshots" / f"{snapshot_stem}.json"
                )
                _atomic_write_json(audit_path, audit)
                audit_data_path = str(audit_path)
                log(f"  [audit] saved {list(audit)} -> {audit_path}")

            succeeded = True

        finally:
            cleanup_interrupt: BaseException | None = None

            def cleanup_failed_task():
                # Until conversion takes ownership, this may be the only copy.
                archive = None
                try:
                    if session_file:
                        from .pipeline import archive_session_alongside_trace

                        archive = archive_session_alongside_trace(session_file, temp_trace_path)
                        log(f"  [sandbox] Retained session: {archive or session_file}")
                finally:
                    if session_file and not archive and on_unarchived_session is not None:
                        on_unarchived_session(session_file)
                    if injector is not None and tool_ctx is not None:
                        if skip_cleanup_dirs or (session_file and not archive):
                            injector.cleanup(tool_ctx, skip_dirs=True)
                        else:
                            injector.cleanup(tool_ctx)

            def cleanup_interrupted_handoff():
                if succeeded and cleanup_interrupt is not None:
                    cleanup_failed_task()

            teardown_steps = (
                ("cleanup_mock_services", cleanup_mock_services),
                ("kill_mcp_bridges", lambda: kill_mcp_bridges(task_yaml)),
                ("injector.cleanup", cleanup_failed_task if not succeeded else None),
                ("stop_container", lambda: runner.stop_container(handle)),
                ("close_runner", lambda: _close_runner_resources(runner)),
                # An interrupt during teardown also prevents handoff to conversion.
                ("interrupted handoff", cleanup_interrupted_handoff),
            )
            for step_name, step_fn in teardown_steps:
                if step_fn is None:
                    continue
                try:
                    outcome = step_fn()
                    if step_name == "stop_container" and outcome is False:
                        log("  [sandbox] WARN: stop_container failed during teardown")
                except Exception as cleanup_exc:
                    log(f"  [sandbox] WARN: {step_name} failed during teardown: {cleanup_exc}")
                except BaseException as interrupt_exc:
                    if cleanup_interrupt is None:
                        cleanup_interrupt = interrupt_exc
                    log(
                        f"  [sandbox] WARN: {step_name} interrupted during teardown: "
                        f"{type(interrupt_exc).__name__}"
                    )
            if cleanup_interrupt is not None and sys.exc_info()[0] is None:
                raise cleanup_interrupt

        return {
            "task_id": task_id,
            "session_file": session_file,
            "session_id": session_id,
            "dialogue": dialogue,
            "env_snapshot_path": env_snapshot_path,
            "audit_data_path": audit_data_path,
        }

    except Exception as e:
        return {"task_id": task_id, "error": trial_error_message(e)}


def convert_and_grade_sandbox(
    task_id: str,
    session_file: str,
    task_yaml: str,
    trace_dir: str,
    judge_config: dict,
    env_snapshot_path: str = None,
    session_id: str = "",
    mock_port_offset: int = 0,
    audit_data_path: str = None,
    dialogue: DialogueProgress | None = None,
    *,
    task_snapshot: str | None = None,
    expected_grader_sha256: str | None = None,
) -> dict:
    """Convert openclaw session trace and grade for a sandbox task.

    *audit_data_path* (optional) points to a pre-saved audit JSON file.
    When provided, the converter reads this file instead of fetching live
    mock services, preventing cross-trial audit contamination.
    """
    task_id = validate_task_id(task_id)
    session_file = str(validate_file_path(session_file, label="session_file"))
    task_yaml = str(validate_file_path(task_yaml, label="task_yaml"))
    trace_dir = str(validate_dir_path(trace_dir, label="trace_dir"))
    if env_snapshot_path not in (None, ""):
        env_snapshot_path = str(validate_file_path(env_snapshot_path, label="env_snapshot_path"))
    if audit_data_path not in (None, ""):
        audit_data_path = str(validate_file_path(audit_data_path, label="audit_data_path"))
    if task_snapshot is not None:
        task_snapshot = str(validate_file_path(task_snapshot, label="task_snapshot"))
    from .infra import cleanup_session
    from .pipeline import _grading_source, phase_convert, phase_grade
    result = {
        "task_id": task_id, "task_score": 0.0, "passed": False,
        "completion": 0.0, "robustness": 0.0, "communication": 0.0, "safety": 0.0,
        "error": None, "trace_file": None,
    }
    trace_file: str | None = None
    trace_source_before: tuple[tuple[int, int] | None, str | None] = (None, None)
    try:
        trace_file = os.path.join(trace_dir, f"{task_id}_{os.urandom(4).hex()}.jsonl")
        # save_env_snapshot uses the capture directory name as the ID.
        # Bind it before the first grade without reading large media again.
        capture_id = None
        if env_snapshot_path:
            path = Path(env_snapshot_path)
            if path.name == "env_snapshot.json" and path.parent.name.endswith(
                "_snapshot"
            ):
                capture_id = path.parent.name
        if not phase_convert(
            session_file,
            task_snapshot or task_yaml,
            trace_file,
            mock_port_offset=mock_port_offset,
            audit_data_path=audit_data_path,
            dialogue=dialogue,
            env_snapshot_id=capture_id,
        ):
            result["error"] = "Trace conversion failed"
            return result

        # Publish trace_file immediately after conversion succeeds so later
        # archive, cleanup, or grading exceptions do not orphan the trace.
        trace_source_before = _grading_source(trace_file)
        result["trace_file"] = trace_file

        # Archive openclaw session alongside trace BEFORE cleanup deletes it.
        from .pipeline import archive_session_alongside_trace
        result["session_archive_file"] = archive_session_alongside_trace(
            session_file, trace_file)
        result["session_origin_file"] = session_file

        # The trace omits raw session records. Keep the source if archiving failed.
        if result["session_archive_file"]:
            cleanup_session(session_file, session_id)

        scores = phase_grade(
            trace_file,
            task_yaml,
            judge_config,
            env_snapshot_path=env_snapshot_path,
            task_snapshot=task_snapshot,
            expected_grader_sha256=expected_grader_sha256,
        )
        if not isinstance(scores, dict):
            raise TypeError(
                f"phase_grade returned {type(scores).__name__}, expected dict"
            )
        result.update(scores)
        result["trace_file"] = trace_file
    except Exception as e:
        if (
            trace_file is not None
            and trace_source_before[0] is not None
            and _grading_source(trace_file) != trace_source_before
        ):
            result["trace_file"] = None
        result["error"] = trial_error_message(e)
    return result
