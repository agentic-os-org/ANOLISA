#!/usr/bin/env python3
"""Record real Tokenless CLI calls and optionally fail before invoking it."""

import json
import os
from pathlib import Path
import subprocess
import sys


raw = sys.stdin.buffer.read()
request = json.loads(raw)
record = {"request": request, "response": None, "exit_code": 23}
if os.environ.get("AW_TEST_TOKENLESS_FAILURE") != "1":
    result = subprocess.run(
        [os.environ["AW_TEST_TOKENLESS_CLI"], *sys.argv[1:]],
        input=raw,
        capture_output=True,
        check=False,
        timeout=20,
    )
    record["exit_code"] = result.returncode
    if result.stdout:
        record["response"] = json.loads(result.stdout)
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
with Path(os.environ["AW_TEST_TOKENLESS_LOG"]).open("a") as output:
    output.write(json.dumps(record) + "\n")
raise SystemExit(record["exit_code"])
