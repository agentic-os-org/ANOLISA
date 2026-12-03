"""Check the payload received by each framework's downstream consumer."""

import json
import re

TOOLS = {
    "pi": "bash",
    "deepseek-harness": "bash",
    "codex": "Bash",
    "hermes": "terminal",
    "qwenpaw": "execute_shell_command",
    "qoder": "Bash",
}
EXPECTED = {
    "plain": "AW_PUBLIC_TEXT",
    "mask": "LEFT | card [REDACTED_CARD:1111] | RIGHT",
}


def checked_payload(name, case, outputs, calls):
    if len(calls) != 1 or len(outputs) != (2 if name == "qoder" else 1):
        raise ValueError("Expected one Provider call and all downstream observations")
    call = calls[0]
    if (
        call["provider"],
        call["step"],
        call["status"],
        call["failure"],
        call["tool"],
    ) != (
        "security",
        "codex-mask" if name == "codex" else "mask",
        "ok",
        None,
        TOOLS[name],
    ):
        raise ValueError("Unexpected Provider, tool, or scan status")
    if re.search(r"4(?:[ -]?1){15}", json.dumps(outputs)):
        raise ValueError("Synthetic card number reached the consumer")
    for batch in outputs:
        if len(batch) != 1:
            raise ValueError("Expected exactly one tool result")
        value = batch[0]
        if name == "codex" and "\nOutput:\n" in value:
            if "Process exited with code 0\n" not in value:
                raise ValueError("Codex command failed")
            value = value.split("\nOutput:\n", 1)[1]
        if name == "qoder" and value.startswith("{"):
            result = json.loads(value)
            if result["exitCode"] != 0 or result["stderr"] or result["interrupted"]:
                raise ValueError("Qoder command failed")
            value = result["stdout"]
        if name == "hermes" and value.startswith("{"):
            result = json.loads(value)
            if result["exit_code"] != 0 or result["error"]:
                raise ValueError("Hermes command failed")
            value = result["output"]
        if value != EXPECTED[case]:
            raise ValueError("Downstream text differs from the expected fixture")
    return value
