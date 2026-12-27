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

"""Send a prompt to an agent in a fully-setup task environment and print the response.

Replicates the environment setup of debug_task.py (gateway, sandbox, MCP,
mock services) but instead of pausing for interactive use, sends a single
prompt, waits for the agent to finish, prints the assistant's reply, then
cleans up.

Usage:
    python scripts/prompt_task.py
    python scripts/prompt_task.py T001zh_email_triage
    python scripts/prompt_task.py T001zh_email_triage --prompt "查看邮件列表"
    python scripts/prompt_task.py T002_calendar_query --prompt "今天的日程是什么"
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
sys.path.insert(0, str(_REPO_ROOT / "src"))

# claw-eval source for sandbox mode
_CLAW_EVAL_SRC = _REPO_ROOT / "claw-eval" / "src"
if _CLAW_EVAL_SRC.is_dir():
    sys.path.insert(0, str(_CLAW_EVAL_SRC))

from ce_runner import session_order
from ce_runner._common import (OPENCLAW_CONFIG, load_task_yaml, log, _REPO_DIR)
from ce_runner.infra import (configure_tools, cleanup_mock_services,
                              kill_mcp_bridges, reset_services,
                              start_mock_services, restart_gateway,
                              cleanup_config, check_gateway)
from ce_runner.skill_generator import (  # noqa: E402
    _expand_openclaw_path as _expand_path,
    _has_available_home,
    _validate_config_target,
)

DEFAULT_TASK = "T001zh_email_triage"
DEFAULT_PROMPT = "查看邮件列表"
DEFAULT_TIMEOUT = 300

_INITIAL_OPENCLAW_CONFIG = OPENCLAW_CONFIG


def resolve_openclaw_config_path(config_path: str | Path | None = None) -> Path:
    """Resolve openclaw.json path: explicit arg > patched global > env > default."""
    if config_path is not None:
        return _expand_path(config_path, label="--config")
    if OPENCLAW_CONFIG != _INITIAL_OPENCLAW_CONFIG:
        if OPENCLAW_CONFIG is None:
            raise ValueError("OPENCLAW_CONFIG must not be empty")
        return _expand_path(OPENCLAW_CONFIG, label="OPENCLAW_CONFIG")
    raw_env = os.environ.get("OPENCLAW_CONFIG")
    if raw_env is not None and raw_env.strip():
        return _expand_path(raw_env, label="OPENCLAW_CONFIG")
    if not _has_available_home():
        raise ValueError(
            "Cannot resolve default openclaw config path: home directory is unavailable or blank"
        )
    return _expand_path(OPENCLAW_CONFIG, label="OPENCLAW_CONFIG")


def _parse_assistant_response(session_file: str) -> str:
    """Extract the last assistant text from the latest OpenClaw turn."""
    def reply(msg: dict) -> str | None:
        # A reused session can end before this prompt has an answer.
        if msg["role"] == "user" or session_order.failed_stop_reason(msg):
            return ""
        return session_order.message_text(msg)

    return session_order.latest_value(
        session_file,
        reply,
        "",
        compact=True,
        on_error=lambda exc: log(f"  [ERROR] Failed to parse session file: {exc}"),
    )


def _resolve_sessions_dir(
    agent_id: str,
    config_path: str | Path | None,
    resolved_config: Path,
) -> Path:
    """Resolve the agent sessions directory, honoring explicit/patched/env config isolation."""
    raw_env = os.environ.get("OPENCLAW_CONFIG")
    if (
        (config_path is not None and os.fsdecode(os.fspath(config_path)).strip())
        or OPENCLAW_CONFIG != _INITIAL_OPENCLAW_CONFIG
        or (raw_env is not None and raw_env.strip())
    ):
        return resolved_config.parent / "agents" / agent_id.lower() / "sessions"
    from ce_runner._common import _agent_sessions_dir

    return Path(_agent_sessions_dir(agent_id))


def _send_prompt(
    prompt: str,
    agent_id: str,
    timeout: int,
    config_path: str | Path | None = None,
) -> str:
    """Send a prompt via HTTP API and return the session file path."""
    import httpx

    from ce_runner.session_files import SessionSnapshot

    resolved_config = resolve_openclaw_config_path(config_path)
    sessions_directory = _resolve_sessions_dir(agent_id, config_path, resolved_config)
    before = SessionSnapshot(sessions_directory)

    with open(resolved_config, encoding="utf-8-sig") as f:
        oc_config = json.load(f)

    gateway_port = oc_config["gateway"]["port"]
    auth_token = oc_config["gateway"]["auth"]["token"]

    model = f"openclaw/{agent_id}"
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
    }

    api_timeout = timeout + 120
    log(f"  Sending prompt: {prompt}")
    log(f"  Model: {model}  Timeout: {api_timeout}s")

    try:
        resp = httpx.post(
            f"http://127.0.0.1:{gateway_port}/v1/chat/completions",
            json=body,
            headers={
                "Authorization": f"Bearer {auth_token}",
                "Content-Type": "application/json",
            },
            timeout=api_timeout,
            trust_env=False,
        )
        resp.raise_for_status()
    except httpx.TimeoutException:
        log(f"  [ERROR] HTTP API call timed out after {api_timeout}s")
        return ""
    except httpx.HTTPError as exc:
        log(f"  [ERROR] HTTP API call failed: {exc}")
        return ""

    session = before.latest()
    if session:
        return session
    log(f"  [ERROR] No fresh session file observed for agent {agent_id}")
    return ""


def main():
    parser = argparse.ArgumentParser(
        description="Send a prompt to an agent in a task environment and print the response",
    )
    parser.add_argument("task", nargs="?", default=DEFAULT_TASK,
                        help=f"Task ID (default: {DEFAULT_TASK})")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT,
                        help=f"Prompt to send (default: {DEFAULT_PROMPT!r})")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                        help=f"Agent timeout in seconds (default: {DEFAULT_TIMEOUT})")
    parser.add_argument("--sandbox-image", default=None,
                        help="Docker image for sandbox container (default: claw-eval-agent:latest)")
    parser.add_argument(
        "--config", "-c", default=None,
        help="Path to openclaw.json (default: $OPENCLAW_CONFIG or ~/.openclaw/openclaw.json)",
    )

    args = parser.parse_args()
    if args.timeout <= 0:
        log(f"[ERROR] --timeout must be a positive integer, got {args.timeout}")
        sys.exit(1)

    try:
        resolved_config = resolve_openclaw_config_path(args.config)
        _validate_config_target(resolved_config, args.config)
    except (OSError, ValueError) as exc:
        log(f"[ERROR] Invalid OpenClaw config path: {exc}")
        sys.exit(1)
    resolved_config_str = str(resolved_config)

    task_path = args.task
    sandbox_image = args.sandbox_image
    prompt = args.prompt
    timeout = args.timeout

    # Resolve task
    task_yaml = str(Path(task_path))
    if not Path(task_yaml).exists():
        task_yaml = str(_REPO_DIR / "claw-eval" / "tasks" / task_path / "task.yaml")
    if not Path(task_yaml).exists():
        task_yaml = str(_REPO_DIR / "claw-eval" / "tasks" / task_path)
    if not Path(task_yaml).exists():
        log(f"[ERROR] Task not found: {task_path}")
        sys.exit(1)
    if Path(task_yaml).is_dir():
        task_yaml = os.path.join(task_yaml, "task.yaml")
    if not Path(task_yaml).is_file():
        log(f"[ERROR] task.yaml not found: {task_yaml}")
        sys.exit(1)

    task = load_task_yaml(task_yaml)
    task_id = task["task_id"]
    task_dir = str(Path(task_yaml).parent)

    log("=" * 60)
    log(f"  Prompt Task: {task_id}")
    log(f"  YAML:        {task_yaml}")
    log(f"  Prompt:      {prompt}")
    log("=" * 60)

    # Phase 1: Check gateway
    gateway_port = check_gateway(resolved_config_str)
    if not gateway_port:
        log("[ERROR] openclaw gateway is not running")
        sys.exit(1)
    log(f"  Gateway:    running on port {gateway_port}")

    # Phase 2: Start Docker container
    sandbox_url = None
    runner = None
    handle = None
    ctx = None
    services_started = False
    session_file = ""
    try:
        from claw_eval.config import SandboxConfig
        from claw_eval.models.task import TaskDefinition
        from claw_eval.runner.sandbox_runner import SandboxRunner

        image = sandbox_image or "claw-eval-agent:latest"
        runner = SandboxRunner(SandboxConfig(image=image))
        run_id = f"prompt-{task_id}-{int(time.time())}-{os.getpid()}"
        log(f"  [sandbox] Starting container claw-agent-{run_id}...")
        handle = runner.start_container(run_id=run_id)
        sandbox_url = handle.sandbox_url

        task_def = TaskDefinition.from_yaml(task_yaml)
        n_injected = runner.inject_files(handle, task_def, task_dir=task_dir)
        expected = len(task_def.sandbox_files) if task_def.sandbox_files else 0
        log(f"  Container:  claw-agent-{handle.run_id} -> {sandbox_url}")
        log(f"  Files:      {n_injected}/{expected} injected")

        # Phase 3: Configure MCP
        agent_id, _injector, ctx = configure_tools(
            task_yaml,
            sandbox_url=sandbox_url,
            config_path=resolved_config_str,
        )
        log(f"  Agent ID:   {agent_id}")

        # Phase 4: Start mock services
        services_started = True
        cleanup_mock_services()
        start_mock_services(task_yaml, task_dir)
        # The pinned services record successful health probes in their audit.
        reset_services(task_yaml, after_start=True)
        log("  Mock services: started")

        # Phase 5: Restart gateway
        if not restart_gateway(resolved_config_str, gateway_port):
            log("[ERROR] Gateway restart timed out")
            sys.exit(1)
        log("  Gateway:      restarted")

        # Phase 6: Send prompt and collect response
        log("\n  Sending prompt to agent...")
        session_file = _send_prompt(
            prompt,
            agent_id,
            timeout,
            config_path=resolved_config,
        )

        response = ""
        if session_file:
            response = _parse_assistant_response(session_file)

    except ImportError as e:
        log(f"[ERROR] claw_eval not importable for sandbox mode: {e}")
        sys.exit(1)
    except Exception as e:
        log(f"[ERROR] {e}")
        sys.exit(1)
    finally:
        # Phase 7: Cleanup — guaranteed regardless of exception / sys.exit
        if runner is not None and handle is not None:
            try:
                runner.stop_container(handle)
                log("  Container: stopped")
            except Exception as e:
                log(f"  [warn] stop_container: {e}")
        if ctx is not None:
            try:
                kill_mcp_bridges(task_yaml)
            except Exception as e:
                log(f"  [warn] kill_mcp_bridges: {e}")
            try:
                cleanup_config(context=ctx, config_path=resolved_config_str)
            except Exception as e:
                log(f"  [warn] cleanup_config: {e}")
        if services_started:
            try:
                cleanup_mock_services()
            except Exception as e:
                log(f"  [warn] cleanup_mock_services: {e}")

    # Print result
    print("\n" + "=" * 60)
    print("  RESPONSE")
    print("=" * 60)
    if response:
        print(response)
    else:
        print("  [no response]")
    print("=" * 60)

    if session_file:
        print(f"\n  Session file: {session_file}")

    sys.exit(0 if response else 1)


if __name__ == "__main__":
    main()
