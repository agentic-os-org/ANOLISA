"""Malformed tool_input / ScanResult shapes must fail open in the codex hook.

Issue #4925 reported that ``code_scanner_hook`` crashed with ``AttributeError``
when ``tool_input`` was not an object (the same event's pii_checker hook
documents that ``tool_input`` may be a string, object, or array) or when the
CLI emitted valid JSON that was not an object.

In Codex, empty stdout means allow, so every guard must exit 0 silently.
"""

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_HOOKS_DIR = (
    Path(__file__).resolve().parents[3] / "codex-plugin" / "hooks-plugin" / "hooks"
)
_CODE_SCANNER = _HOOKS_DIR / "code_scanner_hook.py"

_MOCK_CLI_SCRIPT = f"#!{sys.executable}\n" + textwrap.dedent("""\
    import os, sys
    print(os.environ.get("_MOCK_CLI_OUTPUT", ""))
    sys.exit(0)
    """)


@pytest.fixture()
def mock_cli(tmp_path):
    """Put a stub agent-sec-cli on PATH that prints $ _MOCK_CLI_OUTPUT."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cli_script = bin_dir / "agent-sec-cli"
    cli_script.write_text(_MOCK_CLI_SCRIPT)
    cli_script.chmod(cli_script.stat().st_mode | stat.S_IEXEC)

    def _run(payload, output: str, *, extra_env=None) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        env["_MOCK_CLI_OUTPUT"] = output
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(_CODE_SCANNER)],
            input=json.dumps(payload),
            capture_output=True,
            check=False,
            text=True,
            timeout=15,
            env=env,
        )

    return _run


def _assert_allow(proc: subprocess.CompletedProcess) -> None:
    assert proc.returncode == 0, f"Hook crashed: stderr={proc.stderr}"
    # Codex treats empty stdout as allow.
    assert proc.stdout == "", f"expected silent allow, got: {proc.stdout!r}"


@pytest.mark.parametrize(
    "tool_input",
    ["echo hello", 123, ["ls", "-la"], None],
    ids=["string", "number", "array", "null"],
)
def test_non_object_tool_input_fails_open(mock_cli, tool_input):
    proc = mock_cli(
        {"tool_input": tool_input},
        json.dumps({"verdict": "deny", "findings": [{"rule_id": "x"}]}),
    )
    _assert_allow(proc)


@pytest.mark.parametrize(
    "output",
    ['"plain string"', "42", "true", "null", "[1, 2, 3]"],
    ids=["string", "number", "boolean", "null", "array"],
)
def test_non_object_scan_result_fails_open(mock_cli, output):
    proc = mock_cli({"tool_input": {"command": "ls"}}, output)
    _assert_allow(proc)


def test_object_scan_result_still_scans(mock_cli):
    """Sanity: a well-formed deny result in block mode still blocks."""
    proc = mock_cli(
        {"tool_input": {"command": "rm -rf /tmp/x"}},
        json.dumps(
            {
                "verdict": "deny",
                "findings": [{"rule_id": "shell-rm", "desc_en": "rm -rf"}],
            }
        ),
        extra_env={"CODE_SCANNER_MODE": "block"},
    )
    assert proc.returncode == 0, f"Hook crashed: stderr={proc.stderr}"
    out = json.loads(proc.stdout)
    assert out["decision"] == "block"
    assert "rm -rf" in out["reason"]


@pytest.mark.parametrize(
    "verdict",
    [5, None, True, ["deny"]],
    ids=["number", "null", "boolean", "array"],
)
def test_non_string_verdict_fails_open(mock_cli, verdict):
    """A non-string verdict must coerce to pass, not block with 0 findings."""
    proc = mock_cli(
        {"tool_input": {"command": "echo hi"}},
        json.dumps({"verdict": verdict, "findings": []}),
        extra_env={"CODE_SCANNER_MODE": "block"},
    )
    _assert_allow(proc)


@pytest.mark.parametrize(
    "findings",
    [None, 5, True, "x", {}, [1, 2]],
    ids=["null", "number", "boolean", "string", "object", "non-dict-list"],
)
def test_malformed_findings_fails_open(mock_cli, findings):
    """Malformed findings under a deny verdict must fail open, never crash."""
    proc = mock_cli(
        {"tool_input": {"command": "rm -rf /tmp/x"}},
        json.dumps({"verdict": "deny", "findings": findings}),
        extra_env={"CODE_SCANNER_MODE": "block"},
    )
    _assert_allow(proc)
