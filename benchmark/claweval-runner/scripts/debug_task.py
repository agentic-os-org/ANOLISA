#!/usr/bin/env python3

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

"""Debug mode: setup task environment without running agent.

Builds the full task environment (MCP config, mock services, gateway, sandbox
container) then pauses for manual interaction. User can connect via CLI or
HTTP API to inspect tools, send messages, and debug agent behavior.

Usage:
    python scripts/debug_task.py T001zh_email_triage

    # Custom config / sandbox image
    python scripts/debug_task.py T001zh_email_triage --config claw-eval/config.yaml
    python scripts/debug_task.py T001zh_email_triage --sandbox-image claw-eval-agent:latest
"""

import argparse
import json
import math
import os
import shlex
import signal
import sys
import time
from pathlib import Path

import yaml

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
sys.path.insert(0, str(_REPO_ROOT / "src"))

# claw-eval source for sandbox mode (SandboxConfig / SandboxRunner / TaskDefinition)
_CLAW_EVAL_SRC = _REPO_ROOT / "claw-eval" / "src"
if _CLAW_EVAL_SRC.is_dir():
    sys.path.insert(0, str(_CLAW_EVAL_SRC))

from ce_runner._common import (OPENCLAW_CONFIG, _PYTHON, _REPO_DIR,  # noqa: E402
                                _agent_sessions_dir, load_config,
                                load_task_yaml, log, resolve_cli_path,
                                resolve_config_file_path, validate_task_id)
from ce_runner.infra import (check_gateway, cleanup_config,  # noqa: E402
                             cleanup_mock_services, configure_tools,
                             kill_mcp_bridges, reset_services, restart_gateway,
                             start_mock_services)
from ce_runner.run_task import _cli_path_arg, _sandbox_image_arg, get_model_config  # noqa: E402
from ce_runner.sandbox_helpers import (resolve_sandbox_image,  # noqa: E402
                                       validate_sandbox_image)
from ce_runner.worker_paths import (has_control_chars,  # noqa: E402
                                    resolve_openclaw_config_target,
                                    validate_file_path)

_INITIAL_OPENCLAW_CONFIG = OPENCLAW_CONFIG
_MCP_VERIFY_TIMEOUT = 30.0


def _configure_stdio_safe() -> None:
    """Keep Unicode status lines printable under legacy console encodings.

    When the active stream encoding cannot represent arbitrary Unicode (for
    example ascii, cp936 or cp1252), switch the stream to UTF-8. Otherwise
    keep the caller-selected encoding and only relax encode errors.
    """
    probe = "邮件€😀"
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        encoding = getattr(stream, "encoding", None)
        try:
            if encoding:
                try:
                    probe.encode(encoding)
                except (UnicodeEncodeError, LookupError):
                    reconfigure(encoding="utf-8", errors="replace")
                else:
                    reconfigure(errors="replace")
            else:
                reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def _validate_mcp_verify_timeout(timeout: object) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("timeout must be a positive finite number")
    value = float(timeout)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout must be a positive finite number")
    return value


def _resolve_debug_sessions_dir(agent_id: str, openclaw_config_path: str) -> str:
    """Resolve the sessions directory matching *openclaw_config_path*."""
    if openclaw_config_path:
        state_dir = Path(os.path.abspath(openclaw_config_path)).parent
        return str(state_dir / "agents" / agent_id.lower() / "sessions")
    return _agent_sessions_dir(agent_id)

# ── MCP tool verification ────────────────────────────────────────────────────

def verify_mcp_tools(
    task_yaml: str,
    *,
    timeout: float = _MCP_VERIFY_TIMEOUT,
) -> list[str] | None:
    """Start MCP server via stdio and verify tool discovery.

    Returns list of tool names on success, None on failure or timeout.
    """
    verified_timeout = _validate_mcp_verify_timeout(timeout)
    if isinstance(task_yaml, (str, os.PathLike)) and has_control_chars(
        os.fsdecode(os.fspath(task_yaml))
    ):
        raise ValueError("task_yaml must not contain control characters")
    resolved_task_yaml = str(validate_file_path(task_yaml, label="task_yaml", must_exist=True))
    try:
        from mcp.client.session import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client
        import asyncio
    except ImportError:
        log("  [WARN] mcp package not installed, skipping tool verification")
        log("  [WARN] Install: pip install mcp")
        return None

    async def _discover() -> list[str]:
        params = StdioServerParameters(
            command=_PYTHON,
            args=[
                "-m", "ce_runner.mcp_mock_services",
                "--task-yaml", resolved_task_yaml,
                "--mcp-only",
                "--no-start-services",
            ],
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.list_tools()
                return [t.name for t in result.tools]

    async def _check() -> list[str] | None:
        try:
            return await asyncio.wait_for(_discover(), timeout=verified_timeout)
        except TimeoutError:
            log(f"  [ERROR] MCP tool verification timed out after {verified_timeout:g}s")
            return None
        except Exception as e:
            log(f"  [ERROR] MCP tool verification failed: {e}")
            return None

    try:
        return asyncio.run(_check())
    except Exception as e:
        log(f"  [ERROR] MCP verification error: {e}")
        return None


# ── Debug mode ───────────────────────────────────────────────────────────────

def _resolve_debug_openclaw_config() -> str:
    """Resolve active OpenClaw config path, honoring overrides and env vars."""
    if OPENCLAW_CONFIG != _INITIAL_OPENCLAW_CONFIG:
        if OPENCLAW_CONFIG is None:
            raise ValueError("OPENCLAW_CONFIG must not be empty")
        if isinstance(OPENCLAW_CONFIG, (str, os.PathLike)) and has_control_chars(
            os.fsdecode(os.fspath(OPENCLAW_CONFIG))
        ):
            raise ValueError("OPENCLAW_CONFIG must not contain control characters")
        return str(validate_file_path(OPENCLAW_CONFIG, label="OPENCLAW_CONFIG"))
    raw_env = os.environ.get("OPENCLAW_CONFIG")
    if raw_env is not None and has_control_chars(raw_env):
        raise ValueError("OPENCLAW_CONFIG must not contain control characters")
    return str(resolve_openclaw_config_target())


def _cleanup_debug_resources(state: dict) -> None:
    """Best-effort teardown of container, bridges, config, and mock services."""
    pending: BaseException | None = None
    steps = []
    if state.get("runner") is not None and state.get("handle") is not None:
        steps.append(("stop_container", lambda: state["runner"].stop_container(state["handle"])))
    if state.get("ctx") is not None:
        steps.append(("kill_mcp_bridges", lambda: kill_mcp_bridges(state.get("task_yaml"))))
        steps.append((
            "cleanup_config",
            lambda: cleanup_config(context=state["ctx"], config_path=state["config_path"]),
        ))
    if state.get("services_started"):
        steps.append(("cleanup_mock_services", cleanup_mock_services))
    for label, action in steps:
        try:
            outcome = action()
            if label == "stop_container":
                if outcome is False:
                    log("  [warn] stop_container: failed to stop container")
                else:
                    log("  Container: stopped")
        except Exception as e:
            log(f"  [warn] {label}: {e}")
        except BaseException as exc:
            if pending is None:
                pending = exc
    if pending is not None:
        raise pending


def _resolve_debug_task(task_path: object) -> tuple[str, str]:
    """Resolve an explicit task path or a contained task name under claw-eval/tasks."""
    try:
        resolved_path = resolve_cli_path(task_path, label="task path")
        if resolved_path is None:
            raise ValueError("task path must not be blank")
        direct = Path(resolved_path)
        candidate: Path | None = None
        from_tasks_root = False
        tasks_root = (_REPO_DIR / "claw-eval" / "tasks").resolve()
        if direct.exists():
            candidate = direct
        elif not (direct.is_absolute() or direct.drive or direct.root):
            for probe in (tasks_root / direct / "task.yaml", tasks_root / direct):
                if probe.exists() and probe.resolve().is_relative_to(tasks_root):
                    candidate = probe
                    from_tasks_root = True
                    break
        if candidate is None:
            log(f"[ERROR] Task not found: {resolved_path}")
            sys.exit(1)
        task_yaml = candidate / "task.yaml" if candidate.is_dir() else candidate
        if from_tasks_root and not task_yaml.resolve().is_relative_to(tasks_root):
            log(f"[ERROR] Task path escapes tasks directory: {resolved_path}")
            sys.exit(1)
        if not task_yaml.is_file():
            log(f"[ERROR] task.yaml not found: {task_yaml}")
            sys.exit(1)
        return str(task_yaml), str(task_yaml.parent)
    except (OSError, RuntimeError, ValueError) as exc:
        log(f"[ERROR] Invalid task path {task_path!r}: {exc}")
        sys.exit(1)


def run_debug(args):
    """Setup task environment and wait for manual interaction."""
    task_path = args.task
    raw_config_path = getattr(args, "config", None)
    raw_sandbox_image = getattr(args, "sandbox_image", None)

    try:
        sandbox_image = (
            None
            if raw_sandbox_image is None
            else validate_sandbox_image(raw_sandbox_image)
        )
    except ValueError as exc:
        log(f"[ERROR] Invalid --sandbox-image: {exc}")
        sys.exit(1)

    task_yaml, task_dir = _resolve_debug_task(task_path)

    try:
        task = load_task_yaml(task_yaml)
        task_id = validate_task_id(task.get("task_id"))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        log(f"[ERROR] Invalid task YAML {task_yaml}: {exc}")
        sys.exit(1)

    try:
        config_path = resolve_config_file_path(raw_config_path)
        if config_path is not None and not Path(config_path).is_file():
            raise FileNotFoundError(f"config file not found: {config_path}")
        raw_cfg = load_config(config_path) if config_path is not None else {}
    except (OSError, ValueError, yaml.YAMLError) as exc:
        log(f"[ERROR] Invalid --config file {raw_config_path!r}: {exc}")
        sys.exit(1)
    cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    model_config = get_model_config(cfg)
    try:
        openclaw_config_path = _resolve_debug_openclaw_config()
    except (OSError, RuntimeError, ValueError) as exc:
        log(f"[ERROR] Invalid OpenClaw config path: {exc}")
        sys.exit(1)

    log("=" * 60)
    log(f"  Debug Mode: {task_id}")
    log(f"  YAML:       {task_yaml}")
    log(f"  Mode:       sandbox (always)")
    log("=" * 60)

    # Phase 1: Check gateway
    gateway_port = check_gateway(openclaw_config_path)
    if not gateway_port:
        log("[ERROR] openclaw gateway is not running")
        sys.exit(1)
    log(f"  Gateway:    running on port {gateway_port}")

    state: dict = {
        "runner": None,
        "handle": None,
        "ctx": None,
        "config_path": openclaw_config_path,
        "task_yaml": task_yaml,
        "services_started": False,
    }
    try:
        _run_debug_session(
            state=state,
            task=task,
            task_id=task_id,
            task_yaml=task_yaml,
            task_dir=task_dir,
            model_config=model_config,
            gateway_port=gateway_port,
            openclaw_config_path=openclaw_config_path,
            sandbox_image=sandbox_image,
        )
    finally:
        if any(state[k] for k in ("handle", "ctx", "services_started")):
            log("\n  Cleaning up...")
            _cleanup_debug_resources(state)
            log("  Done.")


def _run_debug_session(
    *,
    state: dict,
    task: dict,
    task_id: str,
    task_yaml: str,
    task_dir: str,
    model_config: dict,
    gateway_port: int,
    openclaw_config_path: str,
    sandbox_image: str | None,
) -> None:
    import threading

    # Phase 2: Start Docker container and inject sandbox files (no-op for empty file_list)
    sandbox_url = None
    runner = None
    handle = None
    try:
        from claw_eval.config import SandboxConfig
        from claw_eval.models.task import TaskDefinition
        from claw_eval.runner.sandbox_runner import SandboxRunner
    except ImportError as e:
        log(f"[ERROR] claw_eval not importable for sandbox mode: {e}")
        sys.exit(1)

    try:
        image = resolve_sandbox_image(sandbox_image)
        runner = SandboxRunner(SandboxConfig(image=image))
        state["runner"] = runner
        run_id = f"debug-{task_id}-{int(time.time())}-{os.getpid()}"
        log(f"  [sandbox] Starting container claw-agent-{run_id}...")
        handle = runner.start_container(run_id=run_id)
        state["handle"] = handle
        sandbox_url = handle.sandbox_url

        task_def = TaskDefinition.from_yaml(task_yaml)
        n_injected = runner.inject_files(handle, task_def, task_dir=task_dir)
        expected = len(task_def.sandbox_files) if task_def.sandbox_files else 0
        log(f"  Container:  claw-agent-{handle.run_id} → {sandbox_url}")
        log(f"  Files:      {n_injected}/{expected} injected")
        if expected and n_injected < expected:
            log(f"  [WARN] only {n_injected}/{expected} files injected")
    except Exception as e:
        log(f"[ERROR] Sandbox container startup failed: {e}")
        sys.exit(1)

    # Phase 3: Configure MCP (sandbox_url=None → gateway-only registration)
    agent_id, _injector, ctx = configure_tools(
        task_yaml, sandbox_url=sandbox_url, config_path=openclaw_config_path,
    )
    state["ctx"] = ctx
    log(f"  Agent ID:   {agent_id}")

    # Phase 4: Start mock services
    state["services_started"] = True
    try:
        cleanup_mock_services()
        start_mock_services(task_yaml, task_dir)
        # The pinned services record successful health probes in their audit.
        reset_services(task_yaml, after_start=True)
    except Exception as e:
        log(f"[ERROR] Mock service startup/reset failed: {e}")
        sys.exit(1)
    log("  Mock services: started")

    # Phase 5: Restart gateway
    if not restart_gateway(openclaw_config_path, gateway_port):
        log("[ERROR] Gateway restart timed out")
        sys.exit(1)
    log("  Gateway:      restarted")

    # Phase 6: Verify MCP tools (mock MCP only — sandbox MCP tools are fixed)
    log("\n  Verifying MCP tool discovery...")
    tools = verify_mcp_tools(task_yaml)
    if tools is None:
        log("  [WARN] Could not verify MCP tools")
    elif tools:
        log(f"  Found {len(tools)} mock MCP tools:")
        for t in tools:
            log(f"    ✓ mcp:{ctx.mcp_name}:{t}")
    else:
        log("  No mock MCP tools registered for this task (tools: [])")

    if ctx.sandbox_mcp_name:
        log(f"  Sandbox MCP tools (bridged to container):")
        for t in ("Bash", "Read", "Write", "Edit", "Glob", "Grep"):
            log(f"    ✓ mcp:{ctx.sandbox_mcp_name}:{t}")

    # Phase 7: Print connection info
    session_id = f"debug-{task_id}-{int(time.time())}-{os.getpid()}"
    raw_model_id = model_config.get("model_id", "")
    model_id = raw_model_id if isinstance(raw_model_id, str) else ""
    prompt_field = task.get("prompt", {})
    raw_prompt = (
        prompt_field.get("text", "")
        if isinstance(prompt_field, dict)
        else prompt_field
    )
    prompt_text = raw_prompt if isinstance(raw_prompt, str) else ""

    print(f"\n{'=' * 60}")
    print(f"  Debug Session Ready")
    print(f"{'=' * 60}")
    print(f"  Task:      {task_id}")
    print(f"  Gateway:   http://127.0.0.1:{gateway_port}")
    print(f"  Agent ID:  {agent_id}")
    print(f"  Session:   {session_id}")
    if model_id:
        print(f"  Model:     {model_id}")
    if sandbox_url:
        print(f"  Sandbox:   {sandbox_url}")
        if handle is not None:
            print(f"  Container: claw-agent-{handle.run_id}")
    print()
    print(f"  Connect via CLI:")
    print(f"    openclaw agent --session-id {shlex.quote(session_id)} --agent {shlex.quote(agent_id)}")
    print()
    if model_id:
        api_payload = json.dumps(
            {
                "model": model_id,
                "messages": [{"role": "user", "content": prompt_text[:50]}],
            },
            ensure_ascii=False,
        )
        print(f"  Or send messages via API:")
        print(f"    curl -s -X POST http://127.0.0.1:{gateway_port}/v1/chat/completions \\")
        print(f"      -H 'Content-Type: application/json' \\")
        print(f"      -d {shlex.quote(api_payload)}")
        print()
    if sandbox_url:
        print(f"  Test container directly:")
        print(f"    curl -s --noproxy 127.0.0.1 -X POST \\")
        print(f"      -H 'Content-Type: application/json' \\")
        print(f"      -d '{{\"command\": \"hostname\", \"timeout_seconds\": 5}}' \\")
        print(f"      {sandbox_url}/exec")
        print()
    sessions_dir = _resolve_debug_sessions_dir(agent_id, openclaw_config_path)
    print(f"  Check sessions:")
    print(f"    ls {shlex.quote(sessions_dir)}")
    print(f"{'=' * 60}")
    print(f"  Press Ctrl+C to exit and cleanup")
    print(f"{'=' * 60}\n")

    # Wait for interrupt
    stop_event = threading.Event()

    def handler(sig, frame):
        log("\n  Exiting debug mode...")
        stop_event.set()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)

    try:
        while not stop_event.is_set():
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass


def main():
    _configure_stdio_safe()
    parser = argparse.ArgumentParser(
        description="Debug mode: setup task environment without running agent",
        allow_abbrev=False,
    )
    parser.add_argument(
        "task",
        type=_cli_path_arg("task"),
        help="Task ID or path (e.g. T001zh_email_triage)",
    )
    parser.add_argument(
        "--sandbox-image",
        type=_sandbox_image_arg,
        default=None,
        help="Docker image for sandbox container (default: claw-eval-agent:latest)",
    )
    parser.add_argument("--config", type=_cli_path_arg("config path"), default=None,
                        help="Path to config.yaml")

    args = parser.parse_args()
    run_debug(args)


if __name__ == "__main__":
    main()
