"""Controlled CLI input for the real Hermes/sec-core short-policy acceptance."""

import json
import os
from pathlib import Path
import sys


def main() -> None:
    command = sys.argv[sys.argv.index("--code") + 1]
    root = Path(os.environ["HERMES_SHORT_ROOT"])
    case = next(
        (
            name
            for name in [
                "shell_allowed",
                "shell_denied",
                "shell_required_failure",
                "shell_changed_after_check",
                "compression_adopted",
                "compression_recoverable_failure",
            ]
            if name in command
        ),
        "unknown",
    )
    with (root / "short-scans.jsonl").open("a", encoding="utf-8") as output:
        output.write(json.dumps({"case": case, "command": command}) + "\n")
    if case == "shell_required_failure":
        raise SystemExit(7)
    print(json.dumps({"ok": True, "verdict": "deny" if case == "shell_denied" else "pass"}))


if __name__ == "__main__":
    main()
