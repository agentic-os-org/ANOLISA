#!/usr/bin/env python3
"""Forward Cosh events to the shared task and intent drift adapter."""

import json
import os
import shutil
import sys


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


def main() -> None:
    """Preserve the native hook streams when invoking the V2 adapter."""
    enabled = (
        os.environ.get("ASC_INTENT_DRIFT_MODE") in {"observe", "block"}
        or os.environ.get("ASC_INTENT_DRIFT_AUDIT") == "1"
    )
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
            [
                "agent-sec-cli",
                "--timeout-ms",
                "4000",
                "intent",
                "drift-hook",
                "--host",
                "cosh",
                *(["--guardian"] if bind_guardian else []),
            ],
        )
    except OSError:
        message = "Intent drift check unavailable." if enabled else ""
        if guardian:
            message += " Guardian task unavailable. Manual approval retained."
        print(json.dumps({"systemMessage": message.strip()}))


if __name__ == "__main__":
    main()
