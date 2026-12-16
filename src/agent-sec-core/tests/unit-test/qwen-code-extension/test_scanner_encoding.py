"""Exercise both Qwen scanners across real process and encoding boundaries."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_HOOKS = Path(__file__).resolve().parents[3] / "qwen-code-extension" / "hooks"


@pytest.mark.parametrize("scanner", ["code", "prompt"])
@pytest.mark.parametrize("fault", ["ascii", "invalid_utf8", "invalid_input"])
def test_scanner_encoding(tmp_path: Path, scanner: str, fault: str) -> None:
    cli = tmp_path / "agent-sec-cli"
    output = (
        bytes([255])
        if fault == "invalid_utf8"
        else '{"verdict":"deny","findings":[{"desc_zh":"危险"}]}'.encode()
    )
    cli.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if 'scan-prompt' in sys.argv:\n"
        "    assert sys.stdin.buffer.read() == '你好'.encode()\n"
        f"sys.stdout.buffer.write({output!r})\n"
    )
    cli.chmod(0o700)
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "run_shell_command",
        "tool_input": {"command": "echo 你好"},
        "prompt": "你好",
    }
    if fault == "invalid_input":
        if scanner == "code":
            payload["tool_input"]["command"] = "echo \x00"
        else:
            # The prompt travels over stdin. An unpaired surrogate cannot
            # be encoded for the scanner's UTF-8 pipe.
            payload["prompt"] = "\ud800"
    proc = subprocess.run(
        [sys.executable, str(_HOOKS / f"{scanner}_scanner_hook.py")],
        input=json.dumps(payload, ensure_ascii=fault != "ascii").encode(),
        capture_output=True,
        check=False,
        env={
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "CODE_SCANNER_MODE": "block",
            "PROMPT_SCANNER_MODE": "deny",
            "PYTHONIOENCODING": "ascii",
        },
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == b""
    result = json.loads(proc.stdout)
    if fault != "ascii":
        assert result == {}
    elif scanner == "code":
        decision = result["hookSpecificOutput"]
        assert decision["permissionDecision"] == "deny"
        assert "危险" in decision["permissionDecisionReason"]
    else:
        assert result["decision"] == "deny"
