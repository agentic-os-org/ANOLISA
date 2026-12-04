"""Unit tests for cosh-extension/hooks/sandbox-failure-handler.py."""

import json
import os
import subprocess
import sys
from itertools import product
from pathlib import Path

import pytest
from standalone_hook_test_loader import load_standalone_hook

_COSH_EXTENSION_DIR = Path(__file__).resolve().parents[2] / ".." / "cosh-extension"
_HOOKS_DIR = _COSH_EXTENSION_DIR / "hooks"

sandbox_guard = load_standalone_hook(
    "cosh_sandbox_guard_hook",
    _HOOKS_DIR / "sandbox-guard.py",
)
sandbox_failure_handler = load_standalone_hook(
    "cosh_sandbox_failure_handler_hook",
    _HOOKS_DIR / "sandbox-failure-handler.py",
)


def _roundtrip(command: str, restore_command: str = "") -> str | None:
    sandboxed = sandbox_guard.build_sandbox_command(
        command, "/tmp", "restricted", restore_command=restore_command
    )
    return sandbox_failure_handler.extract_original_command(sandboxed)


class TestExtractOriginalCommandRoundtrip:
    def test_plain_command(self):
        assert _roundtrip("rm -rf build") == "rm -rf build"

    def test_quoted_path(self):
        assert _roundtrip("rm -rf '/tmp/my dir'") == "rm -rf '/tmp/my dir'"

    def test_trailing_backslash(self):
        # A backslash inside the quotes is literal; it must not pair with the
        # closing quote and swallow it.
        assert _roundtrip("rm -rf a\\") == "rm -rf a\\"

    def test_backslash_before_quote(self):
        # The quote after a backslash belongs to the '\'' boundary and must
        # not be consumed as a \<char> escape pair.
        assert _roundtrip("echo a\\'b") == "echo a\\'b"

    def test_printf_style_escape(self):
        command = "printf '%s\\n' x"
        assert _roundtrip(command) == command

    def test_nested_bash_c_payload(self):
        command = "bash -c 'true'"
        assert _roundtrip(command) == command

    def test_sudo_restore_command_uses_cosh_rc(self):
        # COSH_RC path: the full restore command (with sudo) round-trips.
        assert (
            _roundtrip("rm -rf build", restore_command="sudo rm -rf build")
            == "sudo rm -rf build"
        )

    def test_sudo_restore_command_with_quotes(self):
        restore = "sudo rm -rf '/tmp/my dir'"
        assert _roundtrip("rm -rf '/tmp/my dir'", restore_command=restore) == restore

    def test_non_sandbox_command_returns_none(self):
        assert sandbox_failure_handler.extract_original_command("ls -la") is None

    def test_exhaustive_quote_backslash_alphabet(self):
        # Exhaustive sweep over the quote/backslash alphabet: the bypass
        # round-trip must recover every command character-for-character.
        alphabet = ["a", "'", "\\", " "]
        for n in range(1, 6):
            for combo in product(alphabet, repeat=n):
                command = "rm -rf " + "".join(combo)
                extracted = _roundtrip(command)
                assert extracted == command, (command, extracted)


def _clean_hook_env(**overrides: str) -> dict[str, str]:
    """Return a subprocess env isolated from ambient sandbox-hook toggles."""
    env = os.environ.copy()
    env.pop("AGENT_SEC_COSH_SANDBOX_ALL_SHELL", None)
    env.pop("COSH_HOOK_EMPTY_OUTPUT_POLICY", None)
    env.update(overrides)
    return env


class TestNonObjectPayloads:
    @pytest.mark.parametrize(
        "payload",
        ["null", "[1, 2, 3]", '"str"', "42"],
        ids=["null", "array", "string", "number"],
    )
    def test_failure_handler_non_object_stdin_returns_empty_json(self, payload: str):
        proc = subprocess.run(
            [sys.executable, str(_HOOKS_DIR / "sandbox-failure-handler.py")],
            input=payload,
            capture_output=True,
            text=True,
            env=_clean_hook_env(),
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, f"stderr: {proc.stderr}"
        assert json.loads(proc.stdout) == {}

    def test_failure_handler_invalid_utf8_stdin_returns_empty_json(self):
        proc = subprocess.run(
            [sys.executable, str(_HOOKS_DIR / "sandbox-failure-handler.py")],
            input=b"\xff\xfe",
            capture_output=True,
            env=_clean_hook_env(),
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, f"stderr: {proc.stderr!r}"
        assert json.loads(proc.stdout.decode("utf-8")) == {}

    @pytest.mark.parametrize(
        "payload",
        [
            {
                "tool_name": "Bash",
                "tool_input": "not-a-dict",
                "error": "Permission denied",
            },
            {"tool_name": "Bash", "tool_input": None, "error": 123},
            {"tool_name": "Bash", "tool_input": {"command": ["ls"]}, "error": None},
        ],
        ids=["str_tool_input", "null_tool_input", "list_command"],
    )
    def test_failure_handler_malformed_fields_returns_empty_json(self, payload: dict):
        proc = subprocess.run(
            [sys.executable, str(_HOOKS_DIR / "sandbox-failure-handler.py")],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=_clean_hook_env(),
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, f"stderr: {proc.stderr}"
        assert json.loads(proc.stdout) == {}

    @pytest.mark.parametrize(
        "error_value",
        [None, 123, ["permission denied"], ""],
        ids=["null_error", "int_error", "list_error", "empty_error"],
    )
    def test_failure_handler_non_string_error_on_sandbox_cmd_emits_clean_reason(
        self, error_value: object
    ):
        sandboxed_cmd = sandbox_guard.build_sandbox_command(
            "rm -rf build", "/tmp", "restricted"
        )
        payload = {
            "tool_name": "run_shell_command",
            "tool_input": {"command": sandboxed_cmd},
            "error": error_value,
        }
        proc = subprocess.run(
            [sys.executable, str(_HOOKS_DIR / "sandbox-failure-handler.py")],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=_clean_hook_env(),
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, f"stderr: {proc.stderr}"
        output = json.loads(proc.stdout)
        req = output["hookSpecificOutput"]["sandbox_bypass_request"]
        assert req["original_command"] == "rm -rf build"
        assert req["reason"] == "沙箱执行失败"
