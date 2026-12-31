"""Delegate Protocol v2 to the bound CLI and record exactly what the framework consumed."""

import json
from pathlib import Path
import subprocess
import sys


def main() -> int:
    root = Path(__file__).parent
    raw = sys.stdin.buffer.read()
    code, response = 7, None
    if not (root / "tokenless-fail").exists():
        result = subprocess.run(
            [root / "tokenless-backend", *sys.argv[1:]], input=raw, capture_output=True, timeout=20
        )
        code = result.returncode
        response = json.loads(result.stdout) if code == 0 else None
        sys.stdout.buffer.write(result.stdout)
        sys.stderr.buffer.write(result.stderr)
    with (root / "tokenless-wire.jsonl").open("a") as stream:
        stream.write(json.dumps({"request": json.loads(raw), "response": response, "code": code}) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
