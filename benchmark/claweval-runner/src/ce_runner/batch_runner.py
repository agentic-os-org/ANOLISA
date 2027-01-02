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

"""Batch execution: run multiple tasks in parallel with agent isolation."""

from __future__ import annotations

import atexit
import base64
import hashlib
import json
import math
import os
import queue
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ._common import (OPENCLAW_CONFIG, _REPO_DIR, _resolve_openclaw_config_path,
                       attach_log_file, clean_config_value, detach_log_file,
                       is_sandbox_task, load_config, load_task_yaml, log,
                       make_trace_dir, parse_positive_float_env,
                       require_valid_config, resolve_cli_path,
                       resolve_config_file_path, resolve_task_paths_within_root,
                       task_agent_id, task_grader_digest, validate_task_dir_name,
                       validate_task_id, validate_trace_prefix)
from .agent import DialogueProgress, last_agent_error, run_agent, run_agent_with_user_agent
from .batch_resume import (
    aggregate_trials,
    atomic_write_json,
    load_resume_state,
    pass_at_k,
    validate_resume_args,
    write_batch_checkpoint,
)
from .mcp_mock_services import (
    _resolve_task_env_path,
    _task_service_env,
    _validate_service_name,
    _validate_services_list,
)
from .mcp_names import mock_mcp_name, sandbox_mcp_name
from .infra import (check_gateway, cleanup_mock_services,
                    ensure_user_session_persistent, kill_mcp_bridges,
                    reap_orphan_agent_processes, restart_gateway,
                    stop_gateway)
from .parallel import (PORT_STRIDE, cleanup_parallel_workers,
                       reset_services_with_offset,
                       setup_parallel_workers, start_mock_services_with_offset)
from .pipeline import copy_session_archive
from .preflight import (
    _extract_declared_fixtures,
    _resolve_fixture_path,
    _resolve_project_root,
    find_missing_fixtures,
    run_preflight_checks,
)
from .redaction import redact_url
from .task_endpoints import validate_tool_endpoints
from .sandbox import (
    _atomic_write_json,
    _read_local_grader_file,
    attach_local_grader_files,
    collect_env_snapshot,
    convert_and_grade_sandbox,
    inject_sandbox_files,
    save_env_snapshot,
    trial_error_message,
)
from .sandbox_helpers import resolve_sandbox_image, sandbox_run_id
from .session_trace_converter import fetch_audit_data
from .user_agent_config import (
    load_user_agent_settings,
    user_agent_dialogue_enabled,
)

_INITIAL_OPENCLAW_CONFIG = OPENCLAW_CONFIG


def _save_audit_snapshot(trace_dir: str, snapshot_stem: str, audit: dict) -> str:
    audit_path = Path(trace_dir) / "audit_snapshots" / f"{snapshot_stem}.json"
    _atomic_write_json(audit_path, audit)
    return str(audit_path)


def _resolve_batch_openclaw_config() -> str:
    """Resolve the active OpenClaw config path for batch execution."""
    if OPENCLAW_CONFIG is not None and OPENCLAW_CONFIG != _INITIAL_OPENCLAW_CONFIG:
        override = str(os.fspath(OPENCLAW_CONFIG)).strip()
        if override:
            return os.path.expanduser(override)
    return _resolve_openclaw_config_path()


def _normalize_endpoint_config(
    raw: dict[str, Any] | None,
    fields: tuple[str, ...],
) -> dict[str, Any]:
    """Return a shallow copy of *raw* with credential/model fields trimmed."""
    normalized = dict(raw) if isinstance(raw, dict) else {}
    for field in fields:
        if field in normalized:
            normalized[field] = clean_config_value(normalized.get(field))
    return normalized


@dataclass
class _GradeTimer:
    """One worker updates this trial's wall time before its future completes."""

    wall_time_s: float
    submitted: float

    def run(
        self,
        check_definition: Callable[[str], dict],
        task_id: str,
        session_file: str,
        task_yaml: str,
        *args: Any,
        **kwargs: Any,
    ) -> dict[str, Any]:
        try:
            # Both subprocesses must read the definition checked at dequeue.
            task = check_definition(task_yaml)
            with tempfile.TemporaryDirectory(prefix="ce-task-") as folder:
                snapshot = Path(folder) / "task.yaml"
                snapshot.write_text(
                    yaml.safe_dump(task, sort_keys=False), encoding="utf-8"
                )
                return convert_and_grade_sandbox(
                    task_id,
                    session_file,
                    task_yaml,
                    *args,
                    task_snapshot=str(snapshot),
                    **kwargs,
                )
        finally:
            self.wall_time_s += time.monotonic() - self.submitted


def _task_digest(task: dict) -> str:
    """Fingerprint the parsed definition, independent of comments and layout."""
    definition = yaml.safe_dump(task, sort_keys=True, encoding="utf-8")
    return hashlib.sha256(definition).hexdigest()


def _tool_order_digest(task: dict) -> str | None:
    """FastMCP exposes properties in declaration order to positional callers."""
    orders = []
    tools = task.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            schema = tool.get("input_schema") if isinstance(tool, dict) else None
            fields = schema.get("properties") if isinstance(schema, dict) else None
            if isinstance(fields, dict) and len(fields) > 1:
                orders.append(list(fields))
    if not orders:
        return None
    return hashlib.sha256(yaml.safe_dump(orders, encoding="utf-8")).hexdigest()


def _prompt_file_digests(task: dict, task_yaml: str) -> list[str | None]:
    """Match run_agent's task-relative files in the order declared in YAML."""
    prompt = task.get("prompt")
    if not isinstance(prompt, dict):
        return []
    files = prompt.get("attachments") or []
    if not isinstance(files, list) or not all(isinstance(name, str) for name in files):
        raise ValueError(f"{task_yaml}: expected a list of prompt attachment paths")
    digests: list[str | None] = []
    for name in files:
        path = Path(task_yaml).parent / name
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                raise ValueError(f"{task_yaml}: not a regular attachment file: {name}")
            with path.open("rb") as source:
                digests.append(hashlib.file_digest(source, "sha256").hexdigest())
        except FileNotFoundError:
            # The agent skips missing attachments. Adding one also changes
            # what the agent sees, even if task.yaml stays byte-identical.
            digests.append(None)
    return digests


def _service_file_digests(task: dict, task_yaml: str) -> list[str | None]:
    """Mirror worker path resolution without launching services or walking directories."""
    root = Path(task_yaml).parent.resolve()
    digests: list[str | None] = []
    missing = False
    for service in _validate_services_list(task.get("services")):
        if not isinstance(service, dict):
            continue
        name = _validate_service_name(service)
        env = _task_service_env(task, service, name)
        # The task digest ignores YAML mapping order. Keep file positions
        # stable across key reordering, including directory placeholders.
        for key in sorted(env, key=str):
            value = str(env[key])
            if not value.startswith("tasks/"):
                continue
            # The pinned caption service opens just this child of the
            # configured directory. It returns empty text if it is missing.
            if key == "CAPTION_FIXTURES":
                value = value.rstrip("/") + "/caption.txt"
            target = _resolve_task_env_path(
                str(root.parent.parent),
                value,
                name,
                str(key),
                task_dir=str(root),
                task_id=task["task_id"],
                require_selected_input=False,
            )
            try:
                mode = os.stat(target).st_mode
            except FileNotFoundError:
                # A missing file cannot make a legacy grade reusable.
                # Leave reporting missing inputs to preflight and startup.
                missing = True
                digests.append(None)
                continue
            if stat.S_ISDIR(mode):
                digests.append(None)
                continue
            if not stat.S_ISREG(mode):
                raise ValueError(f"{task_yaml}: invalid service input for {name}.{key}")
            with open(target, "rb") as source:
                digests.append(hashlib.file_digest(source, "sha256").hexdigest())
    return digests if missing or any(digests) else []


def _sandbox_file_digests(task: dict, task_yaml: str) -> list[str | None]:
    """Match SandboxRunner's upload order and task-local precedence."""
    files = _extract_declared_fixtures(task)
    if not files:
        return []

    root = Path(task_yaml).parent.resolve()
    project = _resolve_project_root(root)
    digests: list[str | None] = []
    for name in files:
        path = _resolve_fixture_path(root, name, project)
        if (
            path is None
            and isinstance(name, str)
            and "\x00" not in name
            and not (root / name).exists()
        ):
            path = _resolve_fixture_path(project, name, project)
        if path is None:
            # Preflight reports missing downloads per trial. Do not abort
            # unrelated tasks while collecting checkpoint metadata.
            digests.append(None)
        else:
            with path.open("rb") as source:
                digests.append(hashlib.file_digest(source, "sha256").hexdigest())
    return digests


def _grader_file_digests(task: dict, task_yaml: str) -> list[str | None]:
    """Fingerprint the answer keys in declaration order, without saving paths."""
    local = task.get("local_grader_files", [])
    sandbox = task.get("sandbox_grader_files", [])
    for files in (local, sandbox):
        if not isinstance(files, list) or not all(isinstance(n, str) for n in files):
            raise ValueError(f"{task_yaml}: expected lists of grader file paths")
    root = Path(task_yaml).parent.resolve()
    digests: list[str | None] = []
    for name in local:
        data = _read_local_grader_file(root, name)
        digests.append(None if data is None else hashlib.sha256(data).hexdigest())

    if sandbox:
        # SandboxRunner falls back to the project root for shared fixtures.
        project = _resolve_project_root(root)
        for name in sandbox:
            path = _resolve_fixture_path(root, name, project)
            if path is None and not (root / name).exists():
                path = _resolve_fixture_path(project, name, project)
            if path is None:
                raise ValueError(f"{task_yaml}: invalid sandbox grader file: {name!r}")
            with path.open("rb") as source:
                digests.append(hashlib.file_digest(source, "sha256").hexdigest())
    # ImageQAOracleMixin reads this key next to task.yaml even when the
    # task declares no grader files. Keep declared snapshot positions intact.
    oracle = "fixtures/oracle.json"
    directory = Path(task_yaml).resolve().parent
    if (directory / oracle).is_file():
        data = _read_local_grader_file(directory, oracle)
        if data is None:
            raise ValueError(f"{task_yaml}: image answer key disappeared")
        digests.append(hashlib.sha256(data).hexdigest())
    return digests


def _collect_task_inputs(
    task_dirs: list[str],
    *,
    include_graders: bool = True,
    tasks_root: str | Path | None = None,
) -> tuple[list[str], dict[str, str], dict[str, dict[str, object]]]:
    """Validate identities before a batch allocates runtime or output state."""
    task_yamls: list[str] = []
    directory_map: dict[str, str] = {}
    metadata: dict[str, dict[str, object]] = {}
    seen_paths: dict[Path, str] = {}
    seen_ids: dict[str, str] = {}
    validated_entries: list[tuple[str, str]] = []
    for directory in task_dirs:
        task_yaml = os.path.join(directory, "task.yaml")
        if tasks_root is not None:
            _, canonical = resolve_task_paths_within_root(tasks_root, directory)
        else:
            canonical = Path(task_yaml).resolve()
        if canonical in seen_paths:
            raise ValueError(
                f"Duplicate task selection: {seen_paths[canonical]} and {task_yaml}; "
                "use --trials for repeated executions"
            )
        seen_paths[canonical] = task_yaml
        validated_entries.append((directory, task_yaml))
    for directory, task_yaml in validated_entries:
        task = load_task_yaml(task_yaml)
        if not isinstance(task, dict):
            raise ValueError(f"{task_yaml}: expected task YAML mapping")
        task_id = task.get("task_id")
        try:
            task_id = validate_task_id(task_id)
        except ValueError as exc:
            raise ValueError(f"{task_yaml}: {exc}") from None
        if task_id in seen_ids:
            raise ValueError(f"Duplicate task_id {task_id!r}: {seen_ids[task_id]} and {task_yaml}")
        seen_ids[task_id] = task_yaml
        validate_tool_endpoints(task, source=task_yaml)
        task_yamls.append(task_yaml)
        directory_map[task_yaml] = directory
        # YAML can resolve display text to dates. Keep the full task for resume.
        task_name = task.get("task_name")
        difficulty = task.get("difficulty")
        metadata[task_id] = {
            "task_yaml_sha256": _task_digest(task),
            "task_name": task_name if isinstance(task_name, str) else "",
            "difficulty": difficulty if isinstance(difficulty, str) else "",
        }
        if load_user_agent_settings(task).enabled:
            metadata[task_id]["user_agent_enabled"] = True
        if include_graders:
            order = _tool_order_digest(task)
            if order is not None:
                metadata[task_id]["tool_order_sha256"] = order
            inputs = _sandbox_file_digests(task, task_yaml)
            if inputs:
                metadata[task_id]["task_sandbox_files_sha256"] = inputs
            services = _service_file_digests(task, task_yaml)
            if services:
                metadata[task_id]["task_service_files_sha256"] = services
            references = _grader_file_digests(task, task_yaml)
            if references:
                metadata[task_id]["task_grader_files_sha256"] = references
            attachments = _prompt_file_digests(task, task_yaml)
            if attachments:
                metadata[task_id]["task_attachment_sha256"] = attachments
            digest = task_grader_digest(Path(directory), task_id)
            if digest is not None:
                metadata[task_id]["task_grader_sha256"] = digest
    return task_yamls, directory_map, metadata


def _validate_chunk_worker_ids(
    chunk_tasks: list[str], yaml_to_task_id: dict[str, str]
) -> None:
    """Reject worker-ID and effective MCP-key collisions within one chunk."""
    seen_worker_ids: dict[str, str] = {}
    seen_mcp_keys: dict[str, str] = {}
    for task_yaml in chunk_tasks:
        task_id = yaml_to_task_id[task_yaml]
        worker_id = task_agent_id(task_id)
        if worker_id in seen_worker_ids:
            raise ValueError(
                f"Duplicate ClawEval worker ID {worker_id!r}: "
                f"{seen_worker_ids[worker_id]} and {task_yaml}"
            )
        seen_worker_ids[worker_id] = task_yaml
        for mcp_key in (mock_mcp_name(task_id), sandbox_mcp_name(task_id)):
            normalized_key = mcp_key.lower()
            if normalized_key in seen_mcp_keys:
                raise ValueError(
                    f"Duplicate effective MCP server key {mcp_key!r}: "
                    f"{seen_mcp_keys[normalized_key]} and {task_yaml}"
                )
            seen_mcp_keys[normalized_key] = task_yaml


def _reserve_trace_dir(directory: str, lifetime: ExitStack) -> None:
    """Hold one writer from before checkpoint loading through final publication."""
    try:
        if os.name == "nt":
            # A delete-on-close reservation also disappears on process exit.
            flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_TEMPORARY
            fd = os.open(Path(directory) / ".batch.lock", flags, 0o600)
            lifetime.callback(os.close, fd)
        else:
            import fcntl

            # Every checkpoint is replaced, so lock the stable directory inode.
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            lifetime.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, FileExistsError):
        log(
            f"[ERROR] Batch directory already in use: {directory}. "
            "Retry after the active batch exits."
        )
        sys.exit(1)
    except OSError as error:
        log(f"[ERROR] Cannot lock batch directory {directory}: {error}")
        sys.exit(1)


def _validate_retained_trials(entries: list[dict[str, Any]], trials: int) -> None:
    """Check fields used by the final report and session map before pending work."""
    fields = ["wall_time_s"]
    if trials == 1:
        fields.extend(("completion", "robustness", "communication", "safety"))
    wall_time_total = 0.0
    for entry in entries:
        trial = entry["trial"]
        source = f"task {entry['task_id']!r}, trial {trial['trial']}"
        # load_resume_state checks the types of these fields when present.
        for key in ("passed", "task_score"):
            if key not in trial:
                raise ValueError(f"{source}: missing {key}")
        # The session map converts these paths to relative paths after the
        # checkpoint and results have already been published.
        for key in ("trace_file", "session_archive_file"):
            path = trial.get(key)
            if path is not None and not isinstance(path, str):
                raise ValueError(f"{source}: expected a string or null for {key}")
        # The report reader accepts unknown counts and integral JSON floats.
        # Reject unusable counts before running more trials or rewriting the batch.
        for key in ("input_tokens", "output_tokens"):
            count = trial.get(key)
            if count is None:
                continue
            if isinstance(count, float) and count.is_integer():
                count = int(count)
            if type(count) is not int or count < 0:
                raise ValueError(f"{source}: invalid {key}")
        for key in fields:
            value = trial.get(key)
            try:
                valid = type(value) in (int, float) and math.isfinite(value)
            except OverflowError:
                valid = False
            if not valid or (key == "wall_time_s" and value < 0):
                raise ValueError(f"{source}: invalid {key}")
            if key == "wall_time_s":
                wall_time_total += value
            elif not 0 <= value <= 1:
                raise ValueError(f"{source}: invalid {key}")
    if not math.isfinite(wall_time_total):
        raise ValueError("retained wall_time_s total overflow")


def run_batch(
    args, get_judge_config, get_model_config, get_user_agent_config, discover_tasks
):
    """Run one batch with exclusive access to its output directory."""
    with ExitStack() as lifetime:
        _run_batch(
            args,
            get_judge_config,
            get_model_config,
            get_user_agent_config,
            discover_tasks,
            lifetime,
        )


def _run_batch(
    args,
    get_judge_config,
    get_model_config,
    get_user_agent_config,
    discover_tasks,
    lifetime: ExitStack,
):
    """Execute batch of tasks with chunked parallel agent execution.

    Architecture (always-sandbox, chunked):
    Tasks are split into chunks of --chunk-size. For each chunk:
      1. Setup: register per-task MCP servers + start mock services + restart gateway
      2. Execute: run agents in parallel via ThreadPoolExecutor (max_workers=parallel)
      3. Grade: convert + grade runs in a separate thread pool
      4. Cleanup: release MCP servers + kill mock services

    This ensures memory usage stays bounded regardless of total task count.

    The config extraction callables and discover_tasks are passed in
    from run_task to avoid circular imports.
    """
    try:
        trace_prefix = validate_trace_prefix(getattr(args, "trace_prefix", "openclaw"))
    except ValueError as error:
        log(f"[ERROR] {error}")
        sys.exit(1)

    try:
        sandbox_image = resolve_sandbox_image(getattr(args, "sandbox_image", None))
    except ValueError as error:
        log(f"[ERROR] Invalid --sandbox-image: {error}")
        sys.exit(1)

    resume_from_arg = getattr(args, "resume_from", None)
    retry_failed = bool(getattr(args, "retry_failed", False))
    try:
        resume_dir = validate_resume_args(resume_from_arg, retry_failed)
    except ValueError as error:
        log(f"[ERROR] {error}")
        sys.exit(1)

    raw_tasks_dir = getattr(args, "tasks_dir", None)
    if raw_tasks_dir is None:
        tasks_dir = os.path.join(_REPO_DIR, "claw-eval", "tasks")
    else:
        try:
            tasks_dir = resolve_cli_path(raw_tasks_dir, label="--tasks-dir")
        except ValueError as error:
            log(f"[ERROR] Invalid --tasks-dir: {error}")
            sys.exit(1)
        assert tasks_dir is not None
    tag = args.tag
    range_str = getattr(args, "range", None)
    filter_str = getattr(args, "filter", None)
    prefix = getattr(args, "prefix", None)
    parallel = args.parallel
    config_path = args.config
    timeout = args.timeout
    trials = args.trials
    chunk_size = getattr(args, "chunk_size", None)
    if chunk_size is None:
        chunk_size = parallel

    # Ensure chunk_size >= parallel (otherwise under-utilizes workers)
    if chunk_size < parallel:
        log(f"[WARNING] --chunk-size ({chunk_size}) < --parallel ({parallel}). "
            f"Adjusting chunk_size to {parallel}.")
        chunk_size = parallel

    # Discover tasks
    raw_tasks_file = getattr(args, "tasks_file", None)
    raw_tasks_string = getattr(args, "tasks_string", None)
    has_filters = any(v is not None for v in (tag, range_str, filter_str, prefix))
    selectors_used = sum(
        (raw_tasks_file is not None, raw_tasks_string is not None, has_filters)
    )
    if selectors_used > 1:
        log("[ERROR] --tasks-file, --tasks-string and filter options "
            "(--prefix/--filter/--tag/--range) are mutually exclusive.")
        sys.exit(1)

    if raw_tasks_file is not None:
        # Read exact task names from file (one per line)
        try:
            tasks_file = resolve_cli_path(raw_tasks_file, label="--tasks-file")
        except ValueError as error:
            log(f"[ERROR] Invalid --tasks-file: {error}")
            sys.exit(1)
        assert tasks_file is not None
        if not os.path.exists(tasks_file):
            log(f"[ERROR] Tasks file not found: {tasks_file}")
            sys.exit(1)
        if not os.path.isfile(tasks_file):
            log(f"[ERROR] Tasks path is not a file: {tasks_file}")
            sys.exit(1)
        try:
            with open(tasks_file, encoding="utf-8-sig") as f:
                task_names = [line.strip() for line in f if line.strip()]
        except (OSError, UnicodeDecodeError) as error:
            log(f"[ERROR] Cannot read --tasks-file {tasks_file}: {error}")
            sys.exit(1)
        source_desc = f"file {tasks_file}"
    elif raw_tasks_string is not None:
        if not isinstance(raw_tasks_string, str):
            log("[ERROR] --tasks-string must be a comma-separated string of task names.")
            sys.exit(1)
        task_names = [n.strip() for n in raw_tasks_string.split(",") if n.strip()]
        if not task_names:
            log("[ERROR] --tasks-string is empty.")
            sys.exit(1)
        source_desc = "--tasks-string"
    else:
        task_names = None
        source_desc = None

    if task_names is not None:
        if not os.path.isdir(tasks_dir):
            log(f"[ERROR] Tasks directory not found: {tasks_dir}")
            sys.exit(1)
        task_dirs = []
        for name in task_names:
            try:
                safe_name = validate_task_dir_name(name)
            except ValueError as error:
                log(f"[ERROR] {error}")
                continue
            task_path = os.path.join(tasks_dir, safe_name)
            try:
                resolve_task_paths_within_root(tasks_dir, task_path)
            except FileNotFoundError:
                log(f"[ERROR] Task not found: {safe_name}")
                continue
            except ValueError as error:
                log(f"[ERROR] {error}")
                continue
            task_dirs.append(task_path)
        if not task_dirs:
            log(f"No valid tasks found from {source_desc}.")
            sys.exit(1)
        if len(task_dirs) != len(task_names):
            log(f"[ERROR] Incomplete task selection from {source_desc}.")
            sys.exit(1)
        log(f"Loaded {len(task_dirs)} tasks from {source_desc}")
    else:
        task_dirs = discover_tasks(tasks_dir, tag=tag, range_str=range_str,
                                   filter_str=filter_str, prefix=prefix)
        if not task_dirs:
            log("No tasks matched the given filters.")
            sys.exit(1)

    dry_run = getattr(args, "dry_run", False)
    try:
        task_yamls_unique, task_yaml_map, task_meta = _collect_task_inputs(
            task_dirs, include_graders=not dry_run, tasks_root=tasks_dir
        )
    except (OSError, ValueError, yaml.YAMLError) as error:
        log(f"[ERROR] Invalid batch task inputs: {error}")
        sys.exit(1)

    if dry_run:
        log(f"Dry run: {len(task_dirs)} tasks x {trials} trials = {len(task_dirs) * trials} runs")
        for task_dir in task_dirs:
            log(f"  {os.path.basename(task_dir)}")
        return

    # Load config only after task selection so dry runs need no credentials.
    raw_config_path = config_path
    try:
        config_path = resolve_config_file_path(raw_config_path)
        raw_cfg = load_config(config_path) if config_path is not None else {}
    except (OSError, ValueError, yaml.YAMLError) as error:
        log(f"[ERROR] Invalid --config file {raw_config_path!r}: {error}")
        sys.exit(1)
    cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    # Match the grader's normalization before validation and checkpointing.
    judge_config = _normalize_endpoint_config(
        get_judge_config(cfg), ("api_key", "base_url", "model")
    )
    judge_config.setdefault("model", "")
    model_config = _normalize_endpoint_config(
        get_model_config(cfg), ("api_key", "base_url", "model_id")
    )
    ua_config = _normalize_endpoint_config(
        get_user_agent_config(cfg), ("api_key", "base_url", "model_id")
    )
    require_valid_config(config_path, judge_config, model_config)
    raw_runner = cfg.get("runner")
    runner_cfg = raw_runner if isinstance(raw_runner, dict) else {}
    skip_cleanup_dirs = bool(runner_cfg.get("skip_cleanup_agent_dirs", False))

    # The simulator can fall back to the judge. Record the resolved model
    # only on tasks that route their replies through the UserAgent.
    if ua_config.get("api_key"):
        for meta in task_meta.values():
            if meta.get("user_agent_enabled"):
                meta["user_agent_model"] = ua_config.get("model_id", "")

    ordered_task_ids = list(task_meta.keys())
    yaml_to_task_id = dict(zip(task_yamls_unique, ordered_task_ids))

    def checked_definition(path: str) -> dict:
        expected = yaml_to_task_id[path]
        task = load_task_yaml(path)
        if (
            not isinstance(task, dict)
            or task.get("task_id") != expected
            or _task_digest(task) != task_meta[expected]["task_yaml_sha256"]
            or _tool_order_digest(task) != task_meta[expected].get("tool_order_sha256")
        ):
            raise ValueError(
                f"Task definition changed for {expected} after selection. "
                f"Restore {path} before resuming or start a new batch."
            )
        # The grading queue can outlive the trial's sandbox. Check live
        # answer keys again when the worker takes the job.
        if _grader_file_digests(task, path) != task_meta[expected].get(
            "task_grader_files_sha256", []
        ):
            raise ValueError(
                f"Grader files changed for {expected} after selection. "
                "Restore the original files or start a new batch."
            )
        return task

    def checked_task(path: str) -> dict:
        task = checked_definition(path)
        expected = yaml_to_task_id[path]
        if _service_file_digests(task, path) != task_meta[expected].get(
            "task_service_files_sha256", []
        ):
            raise ValueError(
                f"Service inputs changed for {expected} after selection. "
                "Restore the original files or start a new batch."
            )
        if _prompt_file_digests(task, path) != task_meta[expected].get(
            "task_attachment_sha256", []
        ):
            raise ValueError(
                f"Prompt attachments changed for {expected} after selection. "
                "Restore the original files or start a new batch."
            )
        return task

    def verify_queued_task(path: str) -> None:
        try:
            checked_task(path)
        except (OSError, ValueError, yaml.YAMLError) as error:
            log(f"[ERROR] Cannot continue batch: {error}")
            sys.exit(1)

    if resume_dir:
        _reserve_trace_dir(resume_dir, lifetime)
        try:
            retained_entries, pending_trials_by_task = load_resume_state(
                resume_dir,
                ordered_task_ids,
                trials,
                retry_failed=retry_failed,
                task_meta=task_meta,
                judge_model=judge_config["model"],
                model_id=model_config.get("model_id"),
                sandbox_image=sandbox_image,
            )
            _validate_retained_trials(retained_entries, trials)
        except (OSError, ValueError) as error:
            log(f"[ERROR] Cannot resume batch from {resume_dir}: {error}")
            sys.exit(1)
    else:
        retained_entries = []
        pending_trials_by_task = {
            tid: list(range(1, trials + 1)) for tid in ordered_task_ids
        }

    pending_task_yamls = [
        ty for ty in task_yamls_unique if pending_trials_by_task.get(yaml_to_task_id[ty])
    ]
    pending_task_dirs = [task_yaml_map[ty] for ty in pending_task_yamls]

    # Only tasks registered together share a gateway config. Completed
    # historical tasks stay in the selection, and chunks that are no longer
    # pending must not fail a resume or --retry-failed before checkpoint load.
    try:
        for chunk_start in range(0, len(pending_task_yamls), chunk_size):
            _validate_chunk_worker_ids(
                pending_task_yamls[chunk_start : chunk_start + chunk_size],
                yaml_to_task_id,
            )
    except ValueError as error:
        log(f"[ERROR] Invalid batch task inputs: {error}")
        sys.exit(1)

    # Check gateway only when there is pending work to execute
    openclaw_config_path = _resolve_batch_openclaw_config()
    gateway_port = None
    if pending_task_yamls:
        gateway_port = check_gateway(openclaw_config_path)
        if not gateway_port:
            log("[ERROR] openclaw gateway is not running")
            sys.exit(1)

    total_runs = len(task_yamls_unique) * trials
    trace_dir = resume_dir
    if not trace_dir:
        trace_dir = make_trace_dir(trace_prefix)
        _reserve_trace_dir(trace_dir, lifetime)

    # Mirror every log() call to <trace_dir>/batch.log for postmortem debug.
    batch_log_path = os.path.join(trace_dir, "batch.log")
    attach_log_file(batch_log_path)
    lifetime.callback(detach_log_file)
    log(f"Batch log: {batch_log_path}")

    n_with_files = sum(1 for td in task_dirs if is_sandbox_task(os.path.join(td, "task.yaml")))
    n_empty = len(task_dirs) - n_with_files

    # Split pending tasks into chunks
    n_chunks = math.ceil(len(pending_task_yamls) / chunk_size) if pending_task_yamls else 0

    log(f"Discovered {len(task_dirs)} tasks ({n_with_files} with sandbox_files, {n_empty} without)")
    if resume_dir:
        mode_desc = "retry-failed" if retry_failed else "resume"
        pending_runs = sum(len(v) for v in pending_trials_by_task.values())
        log(f"Resume mode ({mode_desc}): {len(retained_entries)} retained trial(s), "
            f"{pending_runs} pending trial(s) across {len(pending_task_yamls)} task(s)")
    if gateway_port:
        log(f"Gateway running on port {gateway_port}")
    log(f"Model: {model_config['model_id']} @ {redact_url(model_config['base_url'])}")
    log(f"Judge: {judge_config['model']} @ {redact_url(judge_config['base_url'])}")
    log(f"Total task runs: {total_runs} ({len(task_dirs)} tasks x {trials} trials)")
    log(f"Parallel workers: {parallel}")
    log(f"Chunk size: {chunk_size} ({n_chunks} chunks)")
    log(f"Trace dir: {trace_dir}")
    log(f"Mode: always-sandbox (Docker)")
    log("")

    # ── Pre-flight: ensure systemd user session persists ──────────────────
    if pending_task_yamls:
        ensure_user_session_persistent()

    # ── Pre-flight: verify openclaw plugins + docker daemon are healthy ───
    # An intermittently broken openclaw install (e.g. a plugin that fails to
    # load) or an unreachable Docker daemon makes every task fail in confusing
    # ways, so abort the whole batch up front with an actionable message.
    if pending_task_yamls and not getattr(args, "skip_preflight", False):
        ok, preflight_errors = run_preflight_checks()
        if not ok:
            log(f"[ERROR] Pre-flight environment check failed "
                f"({len(preflight_errors)} issue(s)):")
            for err in preflight_errors:
                log(f"  ✗ {err}")
            log("Fix the openclaw install (e.g. `npm i -g openclaw`) and the "
                "Docker daemon, then re-run. Use --skip-preflight to bypass.")
            sys.exit(2)
        log("Pre-flight environment check passed (openclaw plugins + docker)")
        log("")

    # ── Pre-flight: warn on missing env vars for mock services ────────────
    _web_real_warned_tasks: set[str] = set()
    for tyaml in pending_task_yamls:
        try:
            ty = load_task_yaml(tyaml)
            services = ty.get("services") if isinstance(ty, dict) else None
            for svc in (services if isinstance(services, list) else ()):
                if not isinstance(svc, dict):
                    continue
                if svc.get("name") in ("web_real", "web_real_injection"):
                    _web_real_warned_tasks.add(ty.get("task_id", ""))
                    break
        except Exception:
            pass
    if _web_real_warned_tasks:
        serp_key = os.environ.get("SERP_DEV_KEY", "")
        if not serp_key or serp_key == "YOUR_API_KEY":
            names = ", ".join(sorted(_web_real_warned_tasks))
            log(f"[WARNING] SERP_DEV_KEY is not set (or is placeholder "
                f"'YOUR_API_KEY'). {len(_web_real_warned_tasks)} task(s) "
                f"use web_real/web_real_injection service and will get empty search results: "
                f"{names}")
            log("")
        else:
            _web_real_warned_tasks.clear()  # key is set, no warning needed

    # ── Pre-flight: detect tasks whose sandbox_files are missing on disk ───
    # Binary fixtures (videos, etc.) are not shipped in git and must be
    # downloaded separately. Without them inject_files silently injects 0
    # files and the agent fails the task with a confusing 0.2 score. Detect
    # them up front and skip those tasks (counted as errored, excluded from
    # avg_score) instead of burning ~45 min producing meaningless results.
    missing_fixtures = find_missing_fixtures(pending_task_dirs) if pending_task_dirs else {}
    if missing_fixtures:
        log(f"[WARNING] {len(missing_fixtures)} task(s) declare sandbox_files "
            f"that are missing on disk — these tasks will be SKIPPED "
            f"(counted as errored, excluded from avg_score):")
        for tyaml, files in missing_fixtures.items():
            td = task_yaml_map.get(tyaml, os.path.dirname(tyaml))
            tid = os.path.basename(td)
            try:
                tid = load_task_yaml(tyaml).get("task_id", tid) or tid
            except Exception:
                pass
            log(f"  ✗ {tid}: {', '.join(files)}")
        log("  Binary fixtures (videos, etc.) are not shipped in git; download "
            "them per the claw-eval README (Hugging Face: claw-eval/Claw-Eval) "
            "into tasks/<id>/fixtures/, then re-run.")
        log("")

    # ── Chunked execution ────────────────────────────────────────────────
    batch_results = list(retained_entries)
    finished_count = len(batch_results)
    wall_start = time.time()
    results_lock = __import__("threading").Lock()

    def _save_checkpoint(*, final_results=None):
        with results_lock:
            snapshot = list(batch_results)
        return write_batch_checkpoint(
            trace_dir,
            snapshot,
            task_meta=task_meta,
            judge_model=judge_config["model"],
            trials_per_task=trials,
            chunk_size=chunk_size,
            n_chunks=n_chunks,
            web_real_warned_tasks=_web_real_warned_tasks,
            pass_at_k_fn=pass_at_k,
            final_results=final_results,
        )

    # Grade pool is sized independently of exec pool: each grader subprocess
    # hits the judge API (e.g. dashscope chat.completions), and N parallel
    # graders × an internal retry loop will trip rate-limits, causing the
    # graders to silently fall back to 0.0 and produce false-low scores.
    # Default to min(parallel, 2); override with --grade-parallel.
    grade_parallel = getattr(args, "grade_parallel", 0) or min(parallel, 2)
    log(f"Grade pool workers: {grade_parallel} (judge API rate-limit guard)")
    grade_futures: dict = {}
    grade_done: queue.Queue = queue.Queue()

    def _notify_grade_done(_fut) -> None:
        grade_done.put(_fut)

    # atexit hook — keeps a reference to the *current* chunk's setup_info
    # so it can clean up if the process dies mid-chunk.
    _current_setup_info = {"ref": None}
    _cleanup_done = {"done": False}

    # Never let a deferred checkpoint write outlive the directory lock.
    @lifetime.callback
    def _emergency_cleanup():
        if _cleanup_done["done"]:
            return
        atexit.unregister(_emergency_cleanup)
        _cleanup_done["done"] = True
        # Executor shutdown waits for submitted grades, but it does not
        # collect their results. Recover them while we still own the lock.
        try:
            if grade_futures:
                _collect_completed(recovering=True)
        except (KeyError, TypeError, ValueError) as exc:
            log(f"[atexit-cleanup] invalid grading result: {exc}")
        try:
            _save_checkpoint()
            log("[atexit-cleanup] saved batch checkpoint")
        except Exception as e:
            log(f"[atexit-cleanup] save batch checkpoint failed: {e}")
        try:
            cleanup_mock_services()
            log("[atexit-cleanup] cleanup_mock_services succeeded")
        except Exception as e:
            log(f"[atexit-cleanup] cleanup_mock_services failed: {e}")
        try:
            kill_mcp_bridges()
            log("[atexit-cleanup] kill_mcp_bridges succeeded")
        except Exception as e:
            log(f"[atexit-cleanup] kill_mcp_bridges failed: {e}")
        si = _current_setup_info["ref"]
        if si:
            try:
                cleanup_parallel_workers(
                    openclaw_config_path, si, skip_dirs=skip_cleanup_dirs)
                log("[atexit-cleanup] cleanup_parallel_workers succeeded")
            except Exception as e:
                log(f"[atexit-cleanup] cleanup_parallel_workers failed: {e}")
        if gateway_port:
            try:
                restart_gateway(openclaw_config_path, gateway_port)
                log("[atexit-cleanup] restart_gateway succeeded")
            except Exception as e:
                log(f"[atexit-cleanup] restart_gateway failed: {e}")
        try:
            reap_orphan_agent_processes()
            log("[atexit-cleanup] reap_orphan_agent_processes succeeded")
        except Exception as e:
            log(f"[atexit-cleanup] reap_orphan_agent_processes failed: {e}")

    atexit.register(_emergency_cleanup)

    def _collect_completed(*, recovering: bool = False) -> None:
        """Record completed grades, omitting progress output during cleanup."""
        nonlocal finished_count
        if recovering:
            done_futs = [f for f in grade_futures if f.done()]
        else:
            done_futs = []
            while True:
                try:
                    fut = grade_done.get_nowait()
                except queue.Empty:
                    break
                if fut in grade_futures and fut.done():
                    done_futs.append(fut)
        # An interrupt can land between recording an entry and retiring
        # its future. Only the recovery pass needs to check for that gap.
        recorded = set()
        if recovering and done_futs:
            recorded = {(e["task_id"], e["trial"]["trial"]) for e in batch_results}
        for fut in done_futs:
            task_id, trial, timer, sid, saved_session = grade_futures[fut]
            if recovering:
                if (task_id, trial) in recorded or fut.cancelled():
                    continue
                # A worker interruption has no grade. Do not re-raise it over
                # the original failure or prevent saving other workers' grades.
                failure = fut.exception()
                if failure is not None and not isinstance(failure, Exception):
                    continue
            try:
                result = fut.result()
            except Exception as exc:
                result = {
                    "task_score": 0.0, "passed": False,
                    "completion": 0.0, "robustness": 0.0,
                    "communication": 0.0, "safety": 0.0,
                    "error": trial_error_message(exc),
                }
            result["wall_time_s"] = round(timer.wall_time_s, 2)
            with results_lock:
                finished_count += 1
                fc = finished_count

            entry = {
                "trial": trial,
                "task_score": result["task_score"],
                "passed": result["passed"],
                "completion": result["completion"],
                "robustness": result["robustness"],
                "communication": result["communication"],
                "safety": result["safety"],
                "error": result.get("error"),
                "wall_time_s": result["wall_time_s"],
                "session_id": sid,
                "trace_file": result.get("trace_file"),
                "session_archive_file": result.get("session_archive_file"),
                "session_origin_file": result.get("session_origin_file"),
            }
            # A conversion failure can leave only the worker's saved copy.
            if not entry["session_archive_file"] and os.path.isfile(saved_session):
                entry["session_archive_file"] = saved_session
            for field in ("input_tokens", "output_tokens"):
                if field in result:
                    entry[field] = result[field]
            recorded_trial = {"task_id": task_id, "trial": entry}
            simulator = task_meta[task_id].get("user_agent_model")
            if simulator and not entry["error"]:
                recorded_trial["user_agent_model"] = simulator
            model_id = model_config.get("model_id")
            if not entry["error"] and model_id:
                recorded_trial["model_id"] = model_id
            if not entry["error"]:
                recorded_trial["sandbox_image"] = sandbox_image
            with results_lock:
                batch_results.append(recorded_trial)
            del grade_futures[fut]
            if recovering:
                continue

            status = "PASS" if result["passed"] else "FAIL"
            if result.get("error"):
                status = f"ERROR: {result['error'][:60]}"
            score_str = f"{result['task_score']:.2f}"
            wt = result["wall_time_s"]

            if trials == 1:
                log(f"  [{fc}/{total_runs}] {task_id}: {score_str}  {status} | time=wall {wt:.1f}s")
            else:
                log(f"  [{fc}/{total_runs}] {task_id} trial {trial}: {score_str}  {status} | time=wall {wt:.1f}s")

            elapsed = time.time() - wall_start
            pct = fc / total_runs * 100
            eta = (elapsed / fc) * (total_runs - fc) if fc else 0
            log(f"  [Progress] {fc}/{total_runs} done ({pct:.0f}%) | elapsed {elapsed:.0f}s | ETA ~{int(eta//60)}m{int(eta%60)}s")
            log("")

    def _preserve_session(session_file, task_id, trial):
        """Copy session file to trace_dir so subsequent trial cleanups can't destroy it."""
        stem = f"{task_id}_t{trial}_{os.urandom(4).hex()}"
        return copy_session_archive(session_file, trace_dir, stem)

    def _execute_one(task_yaml, task_dir, trial, task_slots):
        """Execute a single task run (agent phase). Runs in thread pool."""
        task_id = yaml_to_task_id[task_yaml]

        # Skip tasks whose declared sandbox_files are missing on disk: running
        # them would only burn time and produce a misleading low score.
        if task_yaml in missing_fixtures:
            return {
                "task_id": task_id, "trial": trial,
                "error": "fixture missing: " + ", ".join(missing_fixtures[task_yaml]),
                "wall_time_s": 0.0,
            }

        slot = task_slots[task_yaml]
        agent_id = slot["agent_id"]
        port_offset = slot["port_offset"]

        task_wall_start = time.time()
        saved_session = None

        try:
            task = checked_task(task_yaml)
            # Services are already running and may hold a previous trial's actions.
            reset_services_with_offset(task_yaml, port_offset, require_success=True)

            # Clear stale session files to prevent _find_session_file mtime
            # fallback from returning a previous trial's session
            from ._common import _agent_sessions_dir
            sessions_dir = _agent_sessions_dir(agent_id)
            if os.path.isdir(sessions_dir):
                for f in os.listdir(sessions_dir):
                    if f.endswith(".jsonl"):
                        try:
                            os.remove(os.path.join(sessions_dir, f))
                        except OSError:
                            pass

            session_id = f"claweval-{task_id}-t{trial}-{int(time.time())}-{os.getpid()}"

            ua_enabled = user_agent_dialogue_enabled(
                load_user_agent_settings(task), ua_config
            )

            # Always-sandbox: per-trial container lifecycle for every task.
            from .sandbox_helpers import start_sandbox_container, stop_sandbox_container

            sandbox_host_port = slot["sandbox_host_port"]
            sandbox_image_slot = resolve_sandbox_image(slot.get("sandbox_image"))
            if sandbox_image_slot != sandbox_image:
                raise ValueError(
                    "Worker sandbox image differs from the batch selection"
                )
            run_id = sandbox_run_id(
                task_id, suffix=f"-t{trial}-{int(time.time())}"
            )
            try:
                handle = start_sandbox_container(
                    image=sandbox_image_slot, run_id=run_id,
                    host_port=sandbox_host_port)
            except Exception as e:
                log(f"[ERROR] {task_id} trial {trial}: sandbox container start failed "
                    f"(image={sandbox_image_slot}, port={sandbox_host_port}): {e}")
                raise
            try:
                # Inject task files into fresh container (no-op when empty).
                runner = slot["sandbox_runner"]
                task_def = slot["task_def"]
                if _sandbox_file_digests(task, task_yaml) != task_meta[task_id].get(
                    "task_sandbox_files_sha256", []
                ):
                    raise ValueError(
                        f"Sandbox inputs changed for {task_id} after selection. "
                        "Restore the original files or start a new batch."
                    )
                inject_sandbox_files(runner, handle, task_def, task_dir)

                # Run agent
                dialogue = DialogueProgress() if ua_enabled else None
                if dialogue is not None:
                    session_file = run_agent_with_user_agent(
                        session_id, task_yaml, timeout, ua_config,
                        agent_id=agent_id, progress=dialogue)
                else:
                    session_file = run_agent(session_id, task_yaml, timeout,
                                            agent_id=agent_id)

                if not session_file:
                    reason = last_agent_error() or "session_file_missing"
                    log(f"[ERROR] {task_id} trial {trial}: agent failed "
                        f"({reason}) (session_id={session_id})")
                    return {
                        "task_id": task_id, "trial": trial,
                        "error": f"agent failed: {reason}",
                        "wall_time_s": round(time.time() - task_wall_start, 2),
                    }

                # The next trial clears the worker directory even if grader
                # setup, snapshot collection or audit capture fails.
                saved_session = _preserve_session(session_file, task_id, trial)

                # Inject grader files AFTER agent loop but BEFORE snapshot
                inject_sandbox_files(runner, handle, task_def, task_dir, grader=True)

                # Collect env_snapshot from sandbox container + host local grader files
                task_data = checked_task(task_yaml)
                env_snapshot = collect_env_snapshot(slot["sandbox_url"], task_data)
                # The checkpoint lists local references before sandbox files.
                # Bind the snapshot itself, even if a file is restored before grading.
                local_files = task_data.get("local_grader_files", [])
                digests = task_meta[task_id].get("task_grader_files_sha256", [])
                references = dict(
                    zip(local_files, digests[: len(local_files)], strict=True)
                )
                attach_local_grader_files(
                    env_snapshot, task_def, task_dir, expected_sha256=references
                )

                snapshot_stem = f"{task_id}_t{trial}_{os.urandom(4).hex()}"
                temp_trace_path = os.path.join(trace_dir, f"{snapshot_stem}.jsonl")
                env_snapshot_path = save_env_snapshot(env_snapshot, temp_trace_path, task_id)

                # ── Fetch audit data NOW while mock services still hold
                # this trial's state.  If we defer to the grading phase the
                # next trial's reset will have wiped the data (cross-trial
                # audit contamination — see bug-fix P0).
                # An empty capture is still this trial's evidence. Missing a
                # snapshot path would make the deferred converter fetch again.
                audit = fetch_audit_data(task_data, port_offset=port_offset)
                audit_data_path = _save_audit_snapshot(
                    trace_dir, snapshot_stem, audit
                )
                log(f"  [audit] saved {list(audit)} → {audit_data_path}")

                # Release env_snapshot memory — grader reads from file
                del env_snapshot, audit
                import gc
                gc.collect()

                return {
                    "task_id": task_id,
                    "trial": trial,
                    "session_file": saved_session,
                    "dialogue": dialogue,
                    "session_id": session_id,
                    "env_snapshot_path": env_snapshot_path,
                    "audit_data_path": audit_data_path,
                    "wall_time_s": round(time.time() - task_wall_start, 2),
                }
            finally:
                stop_sandbox_container(handle)

        except Exception as e:
            log(
                f"[ERROR] {task_id} trial {trial} execution failed: {e}\n{traceback.format_exc()}"
            )
            failure = {
                "task_id": task_id,
                "trial": trial,
                "error": trial_error_message(e),
                "wall_time_s": round(time.time() - task_wall_start, 2),
            }
            if saved_session:
                failure.update(session_id=session_id, session_file=saved_session)
            return failure

    def _execute_task_all_trials(task_yaml, task_dir, trial_numbers, task_slots):
        """Execute pending trials for a single task sequentially."""
        results = []
        for trial in trial_numbers:
            result = _execute_one(task_yaml, task_dir, trial, task_slots)
            results.append(result)
        return results

    # ── Chunk loop ────────────────────────────────────────────────────────

    # ── Layer 3: background orphan sweep (best-effort safety net) ─────────
    # Periodically reap claweval- tagged openclaw processes that have been
    # reparented to init (PPID==1). orphans_only avoids killing the in-flight
    # chunk's own processes.
    sweep_interval = parse_positive_float_env("CE_RUNNER_SWEEP_INTERVAL", 60.0)
    _sweep_stop = threading.Event()

    def _orphan_sweep_loop():
        while not _sweep_stop.wait(sweep_interval):
            try:
                reap_orphan_agent_processes(orphans_only=True)
            except Exception as e:
                log(f"[orphan-sweep] failed: {e}")

    _sweep_thread = threading.Thread(
        target=_orphan_sweep_loop, name="orphan-sweep", daemon=True)

    def _run_chunk(chunk_idx: int, exec_pool: ThreadPoolExecutor) -> bool:
        """Return whether all three checkpoint files were published."""
        nonlocal finished_count
        chunk_start = chunk_idx * chunk_size
        chunk_end = min(chunk_start + chunk_size, len(pending_task_yamls))
        chunk_tasks = pending_task_yamls[chunk_start:chunk_end]

        # Queued files may have changed while a previous chunk ran. Do not
        # configure workers or publish grades for a different definition.
        for path in chunk_tasks:
            verify_queued_task(path)

        log(f"[chunk {chunk_idx + 1}/{n_chunks}] Setting up tasks {chunk_start + 1}-{chunk_end}...")

        # ── Phase 1: Setup this chunk ─────────────────────────────────────
        setup_info = setup_parallel_workers(
            chunk_tasks, parallel, openclaw_config_path,
            sandbox_image=sandbox_image,
        )
        task_slots = setup_info["task_slots"]
        _current_setup_info["ref"] = setup_info

        # Start mock services for this chunk's tasks (with port offsets)
        for tyaml, slot in task_slots.items():
            task_dir = task_yaml_map[tyaml]
            log(f"  [setup] Starting mock services for {slot['task_id']} (port_offset={slot['port_offset']})")
            start_mock_services_with_offset(tyaml, task_dir, slot["port_offset"])

        # Restart gateway to pick up this chunk's MCP + agent config
        log(f"[chunk {chunk_idx + 1}/{n_chunks}] Restarting gateway to load chunk config...")
        try:
            gw_ok = restart_gateway(openclaw_config_path, gateway_port)
        except RuntimeError as e:
            log(f"[FATAL] {e}")
            sys.exit(1)
        if not gw_ok:
            log("[ERROR] Gateway restart timed out")
            try:
                pgrep = subprocess.run(
                    ["pgrep", "-a", "openclaw"],
                    capture_output=True, timeout=5, text=True)
                log(f"[DIAG] pgrep -a openclaw:\n{pgrep.stdout.strip()}")
            except Exception as _e:
                log(f"[DIAG] pgrep failed: {_e}")
            try:
                ss = subprocess.run(
                    ["ss", "-tlnp", f"sport = :{gateway_port}"],
                    capture_output=True, timeout=5, text=True)
                log(f"[DIAG] ss port {gateway_port}:\n{ss.stdout.strip()}")
            except Exception as _e:
                log(f"[DIAG] ss failed: {_e}")
            sys.exit(1)
        log(f"[chunk {chunk_idx + 1}/{n_chunks}] Gateway ready. Starting execution.\n")

        # ── Phase 2: Parallel execution ───────────────────────────────────
        exec_futures = {}

        for tyaml in chunk_tasks:
            task_dir = task_yaml_map[tyaml]
            task_id = yaml_to_task_id[tyaml]
            trial_numbers = pending_trials_by_task[task_id]
            mode_tag = " [with-files]" if is_sandbox_task(tyaml) else " [empty]"
            log(f"  >> Submitting {task_id}{mode_tag} ({len(trial_numbers)} trial{'s' if len(trial_numbers) > 1 else ''})")

            fut = exec_pool.submit(_execute_task_all_trials, tyaml, task_dir, trial_numbers, task_slots)
            exec_futures[fut] = (tyaml, task_id)

        # Process execution results as they complete, submit grading
        for fut in as_completed(exec_futures):
            task_yaml, submitted_task_id = exec_futures[fut]
            try:
                trial_results = fut.result()
            except Exception as exc:
                log(f"[ERROR] {submitted_task_id} execution future failed: "
                    f"{exc}\n{traceback.format_exc()}")
                failed_trials = pending_trials_by_task.get(
                    submitted_task_id, list(range(1, trials + 1))
                )
                trial_results = [
                    {"task_id": submitted_task_id, "trial": t, "error": trial_error_message(exc)}
                    for t in failed_trials
                ]

            # The grader also consumes the manifest by path. Check it again
            # after the agent returns, before recording any of its trials.
            verify_queued_task(task_yaml)
            for exec_result in trial_results:
                trial = exec_result.get("trial", 0)
                task_id = submitted_task_id
                exec_wt = exec_result.get("wall_time_s", 0)
                log(f"  << exec done {task_id} trial {trial} wall={exec_wt:.1f}s")

                if exec_result.get("error"):
                    with results_lock:
                        finished_count += 1
                        fc = finished_count
                    entry = {
                        "trial": trial,
                        "task_score": 0.0, "passed": False,
                        "completion": 0.0, "robustness": 0.0, "communication": 0.0, "safety": 0.0,
                        "error": exec_result["error"],
                        "wall_time_s": exec_result.get("wall_time_s", 0),
                    }
                    if exec_result.get("session_file"):
                        entry["session_id"] = exec_result["session_id"]
                        entry["session_archive_file"] = exec_result["session_file"]
                    with results_lock:
                        batch_results.append({"task_id": task_id, "trial": entry})
                    log(f"  [{fc}/{total_runs}] {task_id}: 0.00  ERROR: {exec_result['error'][:60]}")
                    continue

                # Submit convert+grade
                session_file = exec_result["session_file"]
                sid = exec_result.get("session_id", "")

                # Determine port offset for correct audit-data fetching
                _slot = task_slots.get(task_yaml, {})
                _port_offset = _slot.get("port_offset", 0)

                timer = _GradeTimer(exec_wt, time.monotonic())
                gfut = grade_pool.submit(
                    timer.run,
                    checked_definition,
                    task_id,
                    session_file,
                    task_yaml,
                    trace_dir,
                    judge_config,
                    exec_result.get("env_snapshot_path"),
                    sid,
                    mock_port_offset=_port_offset,
                    audit_data_path=exec_result.get("audit_data_path"),
                    dialogue=exec_result.get("dialogue"),
                    expected_grader_sha256=task_meta[task_id].get("task_grader_sha256", "missing"),
                )
                grade_futures[gfut] = (task_id, trial, timer, sid, session_file)
                gfut.add_done_callback(_notify_grade_done)
                log(f"  >> grading {task_id} trial {trial}")

                _collect_completed()

            # Bridge processes (stdio MCP servers forked by gateway per
            # session) are not auto-disposed — kill them now that this task's
            # trials are done. Grading still needs the mock services HTTP
            # ports for audit-data, but does not need the stdio bridge.
            kill_mcp_bridges(task_yaml)

        # Wait for this chunk's grading to complete before cleanup
        # (grading may need mock services for audit-data fetching)
        while grade_futures:
            _collect_completed()
            if not grade_futures:
                break
            try:
                completed = grade_done.get(timeout=0.5)
            except queue.Empty:
                continue
            grade_done.put(completed)

        # Persist chunk progress atomically before tearing down services
        try:
            ckpt_path = _save_checkpoint()
            checkpoint_saved = True
            log(f"[chunk {chunk_idx + 1}/{n_chunks}] Saved batch checkpoint -> {ckpt_path}")
        except Exception as e:
            checkpoint_saved = False
            log(f"[WARN] Failed to save batch checkpoint: {e}")

        # ── Phase 3: Cleanup this chunk ───────────────────────────────────
        log(f"[chunk {chunk_idx + 1}/{n_chunks}] Cleaning up...")
        stop_gateway(openclaw_config_path)
        cleanup_mock_services()
        kill_mcp_bridges()
        cleanup_parallel_workers(
            openclaw_config_path, setup_info, skip_dirs=skip_cleanup_dirs)
        reap_orphan_agent_processes()
        _current_setup_info["ref"] = None

        # Release memory between chunks
        import gc
        gc.collect()
        try:
            import ctypes
            libc = ctypes.CDLL("libc.so.6")
            libc.malloc_trim(0)
        except Exception:
            pass

        log(f"[chunk {chunk_idx + 1}/{n_chunks}] Chunk complete.\n")
        time.sleep(3)
        return checkpoint_saved

    # Drain workers and stop the sweep before the batch lifetime runs
    # emergency cleanup and releases the directory lock on failure.
    checkpoint_saved = False
    try:
        _sweep_thread.start()
        with ThreadPoolExecutor(max_workers=grade_parallel) as grade_pool:
            for chunk_idx in range(n_chunks):
                with ThreadPoolExecutor(max_workers=parallel) as exec_pool:
                    checkpoint_saved = _run_chunk(chunk_idx, exec_pool)
    finally:
        _sweep_stop.set()
        if _sweep_thread.ident is not None:
            _sweep_thread.join(timeout=5)

    _cleanup_done["done"] = True
    atexit.unregister(_emergency_cleanup)

    # Final gateway restart to restore clean state
    if gateway_port:
        try:
            restart_gateway(openclaw_config_path, gateway_port)
        except RuntimeError as e:
            log(f"[WARN] Final gateway restart skipped: {e}")

    _finish_batch(
        batch_results,
        task_meta=task_meta,
        trials=trials,
        chunk_size=chunk_size,
        n_chunks=n_chunks,
        parallel=parallel,
        trace_dir=trace_dir,
        # No grade can arrive after the last chunk drains. A failed save
        # or a resume with no pending chunks still needs a full publication.
        save_checkpoint=None if checkpoint_saved else _save_checkpoint,
    )


def _finish_batch(
    batch_results: list[dict[str, Any]],
    *,
    task_meta: dict[str, dict[str, Any]],
    trials: int,
    chunk_size: int,
    n_chunks: int,
    parallel: int,
    trace_dir: str,
    save_checkpoint: Callable[..., str] | None,
) -> None:
    """Publish the final reports after all grading has completed."""
    scores = aggregate_trials(batch_results, task_meta=task_meta, pass_at_k_fn=pass_at_k)
    final_results = [score.result for score in scores.values()]
    total_wall_time = 0.0
    tasks_with_pass = 0
    n_pass_hat_1 = 0
    n_errored = 0
    task_means = []

    for score in scores.values():
        attempts = score.result["trials"]
        for trial in attempts:
            total_wall_time += trial["wall_time_s"]
        if score.has_errors:
            n_errored += 1
        if score.mean is not None:
            task_means.append(score.mean)
        if score.passes:
            tasks_with_pass += 1
        if score.passes == len(attempts):
            n_pass_hat_1 += 1

    if not math.isfinite(total_wall_time):
        raise ValueError("total wall_time_s overflow")

    # Graders can finish in any order. Sum unrounded means before rounding once.
    avg_score_final = math.fsum(task_means) / len(task_means) if task_means else 0.0

    # Average per-task single-draw estimates, giving each task equal weight.
    mean_pass_at_1 = (
        sum(task["pass_at_1"] for task in final_results) / len(scores)
        if scores
        else None
    )

    # Publish the final scores and session map through the checkpoint writer.
    # Reopening those files in place can truncate valid results on failure.
    summary_file = os.path.join(trace_dir, "batch_summary.json")
    try:
        if save_checkpoint is not None:
            save_checkpoint(final_results=final_results)
        atomic_write_json(
            summary_file,
            {
                "tasks": len(scores),
                "trials_per_task": trials,
                "chunk_size": chunk_size,
                "n_chunks": n_chunks,
                f"pass_hat_{trials}": n_pass_hat_1,
                f"pass_at_{trials}": tasks_with_pass,
                "mean_pass_at_1": mean_pass_at_1,
                "errored": n_errored,
                "trial_score_sum": "fsum",
                "task_mean_sum": "fsum",
                "avg_score": round(avg_score_final, 4),
                "total_wall_time_s": round(total_wall_time, 2),
            },
        )
    except Exception:
        detach_log_file()
        raise

    # ── Print summary ────────────────────────────────────────────────────
    log("=" * 60)
    log(f"BATCH COMPLETE -- {len(scores)} tasks, {parallel} workers, {n_chunks} chunks")
    log("=" * 60)
    log("")
    log(f"  Avg score: {avg_score_final:.3f}")
    log(f"  pass^{trials}: {n_pass_hat_1}/{len(scores)}")
    if trials > 1:
        estimate = f"{mean_pass_at_1:.1%}" if mean_pass_at_1 is not None else "N/A"
        log(f"  pass@1: {estimate}")
    log(f"  pass@{trials}: {tasks_with_pass}/{len(scores)}")
    log(f"  Errored: {n_errored}/{len(scores)}")
    log(f"  Total time: wall={total_wall_time:.2f}s")
    log("")
    log("\u2500" * 60)

    for tid, score in sorted(scores.items()):
        tr = score.result
        avg = tr["avg_score"]
        status = "PASS" if tr["avg_passed"] else "FAIL"
        if score.mean is None:
            status = "ERROR"

        wt = sum(t["wall_time_s"] for t in tr["trials"])

        label = f"  {tid:<40s}  {avg:.2f}  {status}"
        n = len(tr["trials"])
        if n > 1:
            trial_scores = "/".join(f"{t['task_score']:.2f}" for t in tr["trials"])
            label += f"  trials=[{trial_scores}]"
            label += f"  pass^{n}={'Y' if score.passes == n else 'N'}"
            label += f"  pass@{n}={'Y' if score.passes else 'N'}"
        else:
            last = tr["trials"][-1]
            c_s = last["completion"]
            r_s = last["robustness"]
            m_s = last["communication"]
            s_s = last["safety"]
            label += f"  C={c_s:.2f} R={r_s:.2f} M={m_s:.2f} S={s_s:.2f}"
        label += f"  TIME=wall {wt:.1f}s"
        log(label)

    log("\u2500" * 60)
    log(f"Trace dir: {trace_dir}")

    log(f"Results: {os.path.join(trace_dir, 'batch_results.json')}")
    log(f"Session map: {os.path.join(trace_dir, 'session_map.json')}")
    detach_log_file()
