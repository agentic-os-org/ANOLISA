#!/usr/bin/env python3
"""Forward Cosh events to the shared task and intent drift adapter."""

import json
import os
import select
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_REGISTRY_LIMIT = 1024 * 1024
_OUTPUT_LIMIT = 64 * 1024
_DRIFT_TIMEOUT = 4.5
_DRIFT_COMMAND = [
    "agent-sec-cli",
    "--timeout-ms",
    "4000",
    "intent",
    "drift-hook",
    "--host",
    "cosh",
]


def _trusted_cli(executable: str | None) -> str:
    """Keep the turn prompt out of executables selected by a writable PATH entry."""
    if not executable:
        raise OSError("missing CLI")
    executable = os.path.realpath(executable)
    location = executable
    while location != "/":
        metadata = os.stat(location)
        if metadata.st_uid != 0 or metadata.st_mode & 0o022:
            raise OSError("untrusted CLI")
        location = os.path.dirname(location)
    return executable


def _drift_cli() -> str:
    """Resolve the installed adapter without consulting a rejected PATH entry."""
    for directory in ("/usr/local/bin", "/usr/bin"):
        try:
            return _trusted_cli(shutil.which("agent-sec-cli", path=directory))
        except OSError:
            continue
    raise OSError("no trusted drift adapter")


def _enabled() -> bool:
    return (
        os.environ.get("ASC_INTENT_DRIFT_MODE") in {"observe", "block"}
        or os.environ.get("ASC_INTENT_DRIFT_AUDIT") == "1"
    )


def _shell_drift_disabled() -> bool:
    """Mirror Cosh's persistent Agent hook switch for the composed shell check."""
    # Cosh filters standalone hooks by name, but only dispatches sandbox-guard
    # here. Follow cosh-core/src/state.rs, including its default on invalid state.
    override = os.environ.get("COSH_STATES_DIR")
    try:
        if override is not None:
            states = Path(override)
        else:
            home = os.environ.get("COSH_HOME")
            states = (Path(home) if home else Path.home() / ".copilot-shell") / "states"
        fd = os.open(states / "hooks.json", os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return False
            raw = source.read(_REGISTRY_LIMIT + 1)
            if len(raw) > _REGISTRY_LIMIT:
                return False
            state = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError, RuntimeError):
        return False
    disabled = state.get("disabled") if isinstance(state, dict) else None
    return (
        isinstance(disabled, list)
        and all(isinstance(name, str) for name in disabled)
        and "intent-drift" in disabled
    )


def _run_shell_drift(event: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    """Bound both child pipes before their contents reach the host hook."""
    pending = memoryview(json.dumps(event, ensure_ascii=False).encode())
    deadline = time.monotonic() + _DRIFT_TIMEOUT
    with subprocess.Popen(
        _DRIFT_COMMAND,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    ) as child:
        try:
            assert child.stdin and child.stdout and child.stderr
            writers = [child.stdin]
            readers = [child.stdout, child.stderr]
            outputs = {pipe: bytearray() for pipe in readers}
            remaining = _OUTPUT_LIMIT
            while readers or writers:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    raise TimeoutError
                ready, writable, _ = select.select(readers, writers, [], timeout)
                for pipe in ready:
                    chunk = pipe.read(min(8192, remaining + 1))
                    if not chunk:
                        readers.remove(pipe)
                        continue
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError("drift output exceeds limit")
                    outputs[pipe].extend(chunk)
                if writable:
                    # A child may write its verdict before consuming all input.
                    try:
                        sent = child.stdin.write(pending[: select.PIPE_BUF])
                        pending = pending[sent:]
                    except BrokenPipeError:
                        pending = pending[:0]
                    if not pending:
                        child.stdin.close()
                        writers.clear()
            code = child.wait(timeout=deadline - time.monotonic())
            return subprocess.CompletedProcess(
                child.args,
                code,
                outputs[child.stdout].decode(),
                outputs[child.stderr].decode(),
            )
        finally:
            if child.poll() is None:
                child.kill()


def check_shell(event: dict[str, Any]) -> tuple[bool, str]:
    """Run the shell pre-check once, before the sandbox can submit a proposal."""
    if not _enabled() or _shell_drift_disabled():
        return False, ""
    try:
        result = _run_shell_drift(event)
        if result.returncode == 2:
            return True, result.stderr.strip() or "Intent drift blocked the command."
        if result.returncode == 0:
            output = json.loads(result.stdout)
            if isinstance(output, dict) and isinstance(
                output.get("systemMessage", ""), str
            ):
                return False, output.get("systemMessage", "")
    except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError):
        pass
    # Drift failures remain advisory. The sandbox still makes its own decision.
    return False, "Intent drift check unavailable."


def main() -> None:
    """Preserve the native hook streams when invoking the V2 adapter."""
    enabled = _enabled()
    # Tool hooks never need an extra CLI invocation for Guardian.
    turn = sys.argv[1:] == ["--turn"]
    guardian = (
        turn
        and os.environ.get("AGENT_SEC_COSH_SANDBOX_ALL_SHELL", "").strip().lower()
        in {"1", "true"}
        and os.environ.get("AGENT_SEC_COSH_SANDBOX_PERMISSION_SOURCE") == "command"
        and os.environ.get("AGENT_SEC_COSH_SANDBOX_APPROVAL_MODE") in {"auto", "shadow"}
    )
    if not (enabled or guardian):
        while sys.stdin.buffer.read(65536):
            pass
        print("{}")
        return
    try:
        # Replace the wrapper so the host receives the CLI's exit status and streams.
        bind_guardian = guardian
        executable = "agent-sec-cli"
        if turn:
            try:
                executable = _trusted_cli(shutil.which("agent-sec-cli"))
            except OSError:
                if not enabled:
                    raise
                # Do not retry the rejected executable with a different set of flags.
                executable = _drift_cli()
                bind_guardian = False
        os.execvp(  # noqa: S606 - Executable and arguments are fixed.
            executable,
            [*_DRIFT_COMMAND, *(["--guardian"] if bind_guardian else [])],
        )
    except OSError:
        message = "Intent drift check unavailable." if enabled else ""
        if guardian:
            message += " Guardian task unavailable. Manual approval retained."
        print(json.dumps({"systemMessage": message.strip()}))


if __name__ == "__main__":
    main()
