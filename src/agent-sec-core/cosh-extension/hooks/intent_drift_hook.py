#!/usr/bin/env python3
"""Run the opt-in SecCore intent drift hooks for Cosh."""

import json
import os
import sys


def main() -> None:
    """Preserve the native hook streams when invoking the V2 adapter."""
    enabled = (
        os.environ.get("ASC_INTENT_DRIFT_MODE") in {"observe", "block"}
        or os.environ.get("ASC_INTENT_DRIFT_AUDIT") == "1"
    )
    if not enabled:
        while sys.stdin.buffer.read(65536):
            pass
        print("{}")
        return
    try:
        # Replace the wrapper so the host receives the CLI's exit status and streams.
        os.execvp(  # noqa: S606 - Executable and arguments are fixed.
            "agent-sec-cli",
            [
                "agent-sec-cli",
                "--timeout-ms",
                "4000",
                "intent",
                "drift-hook",
                "--host",
                "cosh",
            ],
        )
    except OSError:
        print(json.dumps({"systemMessage": "Intent drift check unavailable."}))


if __name__ == "__main__":
    main()
