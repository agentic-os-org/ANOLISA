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

"""Adapter for the cosh CLI tool."""

import contextlib
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from swe_runner.agents import (
    AgentAdapter,
    AgentNotFoundError,
    AgentStepLimitError,
    AgentTimeoutError,
    PreparedAgentRun,
    register_agent,
)
from swe_runner.common.commands import CommandResult, run_command
from swe_runner.common.dataset_registry import expand_home_path
from swe_runner.common.models import AgentResult, Settings, SWEInstance
from swe_runner.common.path_validation import NonDirectoryPathError, has_control_chars
from swe_runner.run.io.artifacts import RunArtifacts
from swe_runner.run.prompting.prompt_resources import validate_instance_id, validate_prompt_resources
from swe_runner.run.prompting.prompts import build_prompt
from swe_runner.run.workspace.docker import DockerManager
from swe_runner.run.workspace.docker_refs import get_docker_image_name
from swe_runner.run.workspace.git import get_git_revision

logger = logging.getLogger(__name__)

STEP_LIMIT_EXIT_CODE = 53


DEFAULT_MIN_CONTAINER_SLEEP_SECONDS = 7200
CONTAINER_SLEEP_HEADROOM_SECONDS = 600


def _has_surrogate_chars(value: str) -> bool:
    for char in value:
        if 0xD800 <= ord(char) <= 0xDFFF:
            return True
    return False


def _escape_prompt_for_argv(prompt: object) -> str:
    if not isinstance(prompt, str):
        raise ValueError(f"cosh prompt must be a string, got {type(prompt).__name__}")
    parts: list[str] = []
    for char in prompt:
        if char == "\x00":
            parts.append("\\x00")
        elif 0xD800 <= ord(char) <= 0xDFFF:
            parts.append(f"\\u{ord(char):04x}")
        else:
            parts.append(char)
    return "".join(parts)


def _log_safe_text(value: str) -> str:
    parts: list[str] = []
    for char in value:
        if char == "\\":
            parts.append("\\\\")
        elif char == "\n":
            parts.append("\\n")
        elif char == "\r":
            parts.append("\\r")
        elif char == "\t":
            parts.append("\\t")
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            parts.append(f"\\x{ord(char):02x}")
        else:
            parts.append(char)
    return "".join(parts)


def _build_cosh_command(cosh_path: str, max_turns: int, prompt: str) -> list[str]:
    cmd = [cosh_path, "--yolo"]
    if max_turns > 0:
        cmd.extend(["--max-session-turns", str(max_turns)])
    cmd.append(prompt)
    return cmd


def _has_directory_path_syntax(raw: str) -> bool:
    seps = tuple(sep for sep in (os.sep, os.altsep) if sep)
    if raw in {"~", ".", ".."} or raw.endswith(seps):
        return True
    for sep in seps:
        if raw.endswith((f"{sep}.", f"{sep}..")):
            return True
    return False


def _resolve_cosh_executable(cosh_path: str | Path) -> str:
    """Validate *cosh_path* syntax and expand leading ``~`` without trimming literal spaces."""
    if not isinstance(cosh_path, (str, os.PathLike)):
        raise ValueError(f"cosh_path must be a path string or Path, got {type(cosh_path).__name__}")
    raw = os.fspath(cosh_path)
    if not isinstance(raw, str):
        raise ValueError(f"cosh_path must be a non-empty path without control characters: {raw!r}")
    if has_control_chars(raw):
        raise ValueError(f"cosh_path must not contain control characters: {raw!r}")
    if _has_surrogate_chars(raw):
        raise ValueError(f"cosh_path must not contain surrogate code points: {raw!r}")
    if not raw.strip():
        raise ValueError(f"cosh_path must be a non-empty path without control characters: {raw!r}")
    if _has_directory_path_syntax(raw):
        raise ValueError(f"cosh_path must be a file path, not a directory path: {raw!r}")
    if raw.startswith("~"):
        return str(expand_home_path(raw))
    path = Path(raw)
    if str(path).startswith("~"):
        return str(Path.cwd() / path)
    return raw


def _cosh_container_timeout(agent_timeout: int) -> str:
    """Ensure the background container outlives the configured agent timeout."""
    budget = max(
        DEFAULT_MIN_CONTAINER_SLEEP_SECONDS,
        max(0, int(agent_timeout)) + CONTAINER_SLEEP_HEADROOM_SECONDS,
    )
    return f"{budget}s"


def _format_nonzero_exit_error(result: CommandResult) -> str:
    """Build a concise failure diagnostic for a non-zero cosh exit."""
    detail = result.stderr.strip() or result.stdout.strip()
    if detail:
        return f"cosh exited with return code {result.returncode}: {detail}"
    return f"cosh exited with return code {result.returncode}"


def _cosh_exists(cosh_path: str) -> bool:
    """Return whether the configured cosh executable can be found."""
    try:
        if os.path.isfile(cosh_path):
            return True
        return shutil.which(cosh_path) is not None
    except (OSError, ValueError):
        return False


def _work_dir_exists(work_dir: Path) -> bool:
    """Return whether the working directory exists, treating probe errors as absent."""
    try:
        return os.path.isdir(work_dir)
    except OSError:
        return False


def _is_missing_work_dir(exc: OSError, work_dir: Path, cosh_path: str) -> bool:
    """Return whether a launch failure came from the working directory."""
    filename = exc.filename
    missing_target = Path(filename) if isinstance(filename, (str, os.PathLike)) and filename else None
    if missing_target == work_dir:
        return True
    return _cosh_exists(cosh_path) and not _work_dir_exists(work_dir)


def _launch_error(exc: OSError | NonDirectoryPathError, work_dir: Path, cosh_path: str) -> Exception:
    """Build the domain error for a cosh launch failure."""
    if isinstance(exc, NonDirectoryPathError) or _is_missing_work_dir(exc, work_dir, cosh_path):
        return FileNotFoundError(f"Agent working directory does not exist: {work_dir}")
    return AgentNotFoundError(f"'{cosh_path}' not found in PATH")


class CoshAdapter(AgentAdapter):
    """Adapter for the cosh CLI tool."""

    def __init__(self, cosh_path: str | Path = "cosh") -> None:
        self._cosh_path = _resolve_cosh_executable(cosh_path)

    @property
    def name(self) -> str:
        return "cosh"

    def prepare(self, instance: SWEInstance, settings: Settings) -> PreparedAgentRun:
        validate_instance_id(instance.instance_id)
        validate_prompt_resources(
            instance.instance_id,
            use_skill=settings.agent.use_skill,
            skills_dir=settings.agent.skills_dir,
            use_per_case_prompt=settings.agent.per_case_prompt,
            prompts_dir=settings.agent.prompts_dir,
        )
        image_name = get_docker_image_name(instance)
        docker = DockerManager(
            image_name,
            instance_id=instance.instance_id,
            container_timeout=_cosh_container_timeout(settings.agent.timeout),
            pull_registry=settings.agent.docker_pull_registry,
        )
        work_dir = docker.start()
        try:
            base_revision = get_git_revision(work_dir)
            prompt = _escape_prompt_for_argv(
                build_prompt(
                    instance,
                    work_dir,
                    docker.container_name,
                    agent_name=self.name,
                    use_skill=settings.agent.use_skill,
                    skills_dir=settings.agent.skills_dir,
                    use_per_case_prompt=settings.agent.per_case_prompt,
                    prompts_dir=settings.agent.prompts_dir,
                )
            )
            return PreparedAgentRun(
                instance=instance,
                settings=settings,
                work_dir=work_dir,
                prompt=prompt,
                timeout=settings.agent.timeout,
                max_turns=settings.agent.step_limit,
                base_revision=base_revision,
                metadata=RunArtifacts(docker_image_name=image_name).to_metadata(),
                cleanup_callbacks=[docker.cleanup],
            )
        except BaseException:
            try:
                docker.cleanup(timeout=0)
            except BaseException:
                with contextlib.suppress(BaseException):
                    logger.exception("COSH_PREPARE_CLEANUP_FAILED instance=%s", instance.instance_id)
            raise

    def run(self, prepared: PreparedAgentRun) -> AgentResult:
        prompt = _escape_prompt_for_argv(prepared.prompt)
        work_dir = prepared.work_dir
        timeout = prepared.timeout
        max_turns = prepared.max_turns
        instance_id = prepared.instance.instance_id
        thread_name = threading.current_thread().name

        cmd = _build_cosh_command(self._cosh_path, max_turns, prompt)

        logger.info(
            "COSH_AGENT_START instance=%s thread=%s cwd=%s timeout=%ss max_turns=%s",
            instance_id,
            thread_name,
            work_dir,
            timeout,
            max_turns,
        )
        logger.debug(
            "COSH_AGENT_COMMAND instance=%s cmd=%s",
            instance_id,
            " ".join(_log_safe_text(part) for part in cmd),
        )

        start_time = time.monotonic()
        try:
            result = run_command(
                cmd,
                cwd=work_dir,
                timeout=timeout,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.TimeoutExpired:
            raise AgentTimeoutError(f"Agent timed out after {timeout}s") from None
        except (OSError, NonDirectoryPathError) as exc:
            raise _launch_error(exc, Path(work_dir), self._cosh_path) from None

        duration = time.monotonic() - start_time
        raw_output = result.output
        logger.info(
            "COSH_AGENT_END instance=%s thread=%s returncode=%s duration=%.2fs",
            instance_id,
            thread_name,
            result.returncode,
            duration,
        )

        if result.returncode == STEP_LIMIT_EXIT_CODE:
            raise AgentStepLimitError(f"Agent reached step limit (exit code {STEP_LIMIT_EXIT_CODE})")

        success = result.returncode == 0
        error = None if success else _format_nonzero_exit_error(result)

        return AgentResult(
            raw_output=raw_output,
            patch=None,  # Core extracts patches
            success=success,
            duration_seconds=round(duration, 2),
            error=error,
        )


register_agent("cosh", CoshAdapter)
