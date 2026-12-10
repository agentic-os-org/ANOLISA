"""Controlled CLI input for the real sec-core Provider short-policy acceptance."""

import json
import os
from pathlib import Path
import sys


def main() -> None:
    command = sys.argv[sys.argv.index("--code") + 1]
    root = Path(os.environ["CLAUDE_SHORT_ROOT"])
    with (root / "short-scans.jsonl").open("a", encoding="utf-8") as output:
        output.write(json.dumps(command) + "\n")
    mode = os.environ["CLAUDE_TEST_MODE"]
    if mode == "shell_required_failure":
        raise SystemExit(7)
    print(json.dumps({"ok": True, "verdict": "deny" if mode == "shell_denied" else "pass"}))


if __name__ == "__main__":
    main()
