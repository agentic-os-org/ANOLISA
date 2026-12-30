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

"""OpenClaw local CLI client."""

from __future__ import annotations

import json
import math
import os
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from swe_runner.agents import AgentNotFoundError, AgentTimeoutError
from swe_runner.agents.openclaw.config import build_openclaw_profile_env
from swe_runner.common.commands import run_command
from swe_runner.common.path_validation import has_control_chars, resolve_directory_path, resolve_file_path

# The OpenClaw CLI enforces its own ``--timeout`` budget and exits gracefully
# when the budget is exhausted. The subprocess watchdog must be strictly
# larger than that budget: it starts counting at process spawn while the CLI
# starts counting later (after interpreter startup and session loading), so an
# equal-value watchdog always fires first and discards the CLI's structured
# timeout output. The grace margin lets a well-behaved CLI finish its own
# budget and report its result; the watchdog only catches a CLI that ignores
# its budget or hangs outright.
_TIMEOUT_GRACE_SECONDS = 60
_MAX_PARTIAL_OUTPUT_CHARS = 4096


def _require_non_blank(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip() or has_control_chars(value):
        raise ValueError(f"OpenClaw {name} must be a non-empty string without control characters")
    return value


def _resolve_cli_executable(cli_path: str | Path) -> str:
    if not isinstance(cli_path, (str, os.PathLike)):
        raise ValueError("OpenClaw cli_path must be a non-empty string without control characters")
    raw = os.fspath(cli_path)
    if not isinstance(raw, str) or not raw.strip() or has_control_chars(raw):
        raise ValueError("OpenClaw cli_path must be a non-empty string without control characters")
    separators = tuple(sep for sep in (os.sep, os.altsep) if sep)
    if raw.endswith(separators):
        raise ValueError(f"OpenClaw cli_path must be a file path, not a directory path: {raw!r}")
    is_path_like = raw.startswith("~") or raw in {".", ".."} or any(sep in raw for sep in separators)
    if not is_path_like:
        return raw
    resolved = resolve_file_path(raw, label="cli_path")
    if raw.startswith("~") or str(Path(raw)).startswith("~"):
        return str(resolved)
    return raw


def _validate_prompt(prompt: object) -> str:
    """Validate the prompt before it enters the CLI argv vector."""
    if not isinstance(prompt, str):
        raise ValueError(f"OpenClaw prompt must be a string, got {type(prompt).__name__}")
    if "\x00" in prompt:
        raise ValueError("OpenClaw prompt must not contain NUL bytes")
    return prompt


def _validate_timeout(timeout: int | float) -> int | float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(f"OpenClaw timeout must be a positive finite number, got {timeout!r}")
    return timeout


@dataclass(frozen=True)
class OpenClawRunOutcome:
    raw_output: str
    duration_seconds: float
    returncode: int
    error: str | None = None


def _status_values(obj: object, field: str) -> Iterator[object]:
    if isinstance(obj, tuple):
        for name, value in obj:
            if name == field:
                yield value


def _reported_turn_error(stdout: str) -> str | None:
    """Recognize explicit failures in a single local --json response."""
    try:
        # Keep duplicate fields so a later value cannot mask an abort.
        # Only objects become tuples. Arrays and quoted replies stay opaque.
        reply = json.loads(stdout.removeprefix("\ufeff"), object_pairs_hook=tuple)
    except (ValueError, RecursionError):
        # Legacy CLI output can be plain text. Keep its exit-code semantics.
        return None

    for meta in _status_values(reply, "meta"):
        if any(value is True for value in _status_values(meta, "aborted")):
            return "OpenClaw local reported meta.aborted=true"
        for reason in _status_values(meta, "stopReason"):
            if reason in ("error", "aborted"):
                return f"OpenClaw local reported meta.stopReason={reason}"
        for error in _status_values(meta, "error"):
            if any(isinstance(kind, str) and kind.strip() for kind in _status_values(error, "kind")):
                return "OpenClaw local reported a turn error (meta.error.kind)"
    return None


class OpenClawClient:
    """Run one OpenClaw embedded-agent turn through ``openclaw agent --local``."""

    def __init__(
        self,
        *,
        profile: str,
        agent_id: str,
        cli_path: str | Path = "openclaw",
        config_path: Path | str | None = None,
        state_dir: Path | str | None = None,
    ) -> None:
        self._profile = _require_non_blank("profile", profile)
        self._agent_id = _require_non_blank("agent_id", agent_id)
        self._cli_path = _resolve_cli_executable(cli_path)
        self._config_path = (
            Path(os.path.abspath(resolve_file_path(config_path, label="config_path")))
            if config_path is not None
            else None
        )
        self._state_dir = (
            Path(os.path.abspath(resolve_directory_path(state_dir, label="state_dir")))
            if state_dir is not None
            else None
        )

    def run_prompt(
        self,
        prompt: str,
        *,
        session_id: str,
        timeout: int,
        max_steps: int,
    ) -> OpenClawRunOutcome:
        del max_steps
        validated_prompt = _validate_prompt(prompt)
        _require_non_blank("session_id", session_id)
        validated_timeout = _validate_timeout(timeout)
        cmd = [
            self._cli_path,
            "--profile",
            self._profile,
            "agent",
            "--local",
            "--json",
            "--agent",
            self._agent_id,
            "--session-id",
            session_id,
            "--message",
            validated_prompt,
            "--timeout",
            str(validated_timeout),
        ]

        start_time = time.monotonic()
        try:
            result = run_command(
                cmd,
                env=build_openclaw_profile_env(
                    config_path=self._config_path,
                    state_dir=self._state_dir,
                ),
                # Watchdog = CLI budget + grace so the CLI's own timeout handling
                # wins the race and its output is preserved (see constant above).
                timeout=validated_timeout + _TIMEOUT_GRACE_SECONDS,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.TimeoutExpired as exc:
            raise AgentTimeoutError(
                f"OpenClaw local agent timed out after {validated_timeout}s"
                f" (+{_TIMEOUT_GRACE_SECONDS}s watchdog grace); partial output: {_partial_output(exc)}"
            ) from None
        except FileNotFoundError:
            raise AgentNotFoundError(f"'{self._cli_path}' not found in PATH") from None
        except OSError as exc:
            raise AgentNotFoundError(f"Failed to execute '{self._cli_path}': {exc}") from None

        duration = round(time.monotonic() - start_time, 2)
        combined_output = result.output
        if result.returncode != 0:
            error: str | None = (
                combined_output
                if combined_output.strip()
                else f"OpenClaw local exited with return code {result.returncode}"
            )
        else:
            error = _reported_turn_error(result.stdout)
        return OpenClawRunOutcome(
            raw_output=combined_output,
            duration_seconds=duration,
            returncode=result.returncode,
            error=error,
        )


def _partial_output(exc: subprocess.TimeoutExpired) -> str:
    """Return bounded output captured before the watchdog killed the CLI."""
    parts: list[str] = []
    for stream_name in ("stdout", "stderr"):
        captured = getattr(exc, stream_name, None)
        if isinstance(captured, bytes):
            captured = captured.decode("utf-8", errors="replace")
        if isinstance(captured, str) and captured.strip():
            parts.append(captured.strip())
    combined = "\n".join(parts)
    if not combined:
        return "<none captured>"
    if len(combined) > _MAX_PARTIAL_OUTPUT_CHARS:
        omitted = len(combined) - _MAX_PARTIAL_OUTPUT_CHARS
        return f"... [truncated {omitted} chars]\n{combined[-_MAX_PARTIAL_OUTPUT_CHARS:]}"
    return combined
