"""Verify the independent Cosh intent hook switches at the wrapper entry point."""

import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from standalone_hook_test_loader import load_standalone_hook

_HOOK = (
    Path(__file__).resolve().parents[3]
    / "cosh-extension"
    / "hooks"
    / "intent_drift_hook.py"
)
hook = load_standalone_hook("cosh_intent_drift_hook", _HOOK)


@pytest.mark.parametrize(
    ("mode", "audit", "enabled"),
    [
        ("", "", False),
        ("shadow", "", False),
        ("audit", "", False),
        ("observe", "", True),
        ("block", "1", True),
        ("", "1", True),
    ],
)
def test_wrapper_switches(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    audit: str,
    enabled: bool,
) -> None:
    """Start the adapter only when an active pre-action or audit switch is set."""
    calls: list[list[str]] = []
    source = io.BytesIO(b'{"hook_event_name":"Stop"}')
    monkeypatch.setenv("ASC_INTENT_DRIFT_MODE", mode)
    monkeypatch.setenv("ASC_INTENT_DRIFT_AUDIT", audit)
    monkeypatch.setattr(hook.sys, "stdin", SimpleNamespace(buffer=source))

    def exec_cli(command: str, arguments: list[str]) -> None:
        assert command == "agent-sec-cli"
        calls.append(arguments)
        raise OSError("missing CLI")

    monkeypatch.setattr(hook.os, "execvp", exec_cli)
    hook.main()

    stdout = capsys.readouterr().out
    if enabled:
        assert calls == [
            [
                "agent-sec-cli",
                "--timeout-ms",
                "4000",
                "intent",
                "drift-hook",
                "--host",
                "cosh",
            ]
        ]
        assert "unavailable" in stdout
    else:
        assert not calls
        assert source.read() == b""
        assert stdout == "{}\n"


def test_manifest_shares_one_turn_adapter() -> None:
    """Only the two lifecycle events may request Guardian task context."""
    manifest = json.loads((_HOOK.parents[1] / "cosh-extension.json").read_text())
    for name, groups in manifest["hooks"].items():
        commands = [entry["command"] for group in groups for entry in group["hooks"]]
        assert not any("sandbox_authorization.py" in command for command in commands)
        adapters = [cmd for cmd in commands if "intent_drift_hook.py" in cmd]
        if name in ("UserPromptSubmit", "Stop"):
            assert len(adapters) == 1 and adapters[0].endswith(" --turn")
        else:
            assert not any("--turn" in cmd for cmd in adapters)


@pytest.mark.parametrize(
    ("turn", "all_shell", "source", "mode", "drift", "expected"),
    [
        (True, "1", "command", "manual", "", []),
        (True, "1", "command", "auto", "", [True]),
        (True, "TRUE", "command", "shadow", "block", [True]),
        (True, "0", "command", "auto", "", []),
        (True, "1", "fixed", "auto", "observe", [False]),
        (False, "1", "command", "auto", "", []),
        (False, "1", "command", "auto", "block", [False]),
    ],
)
def test_single_cli_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    turn: bool,
    all_shell: str,
    source: str,
    mode: str,
    drift: str,
    expected: list[bool],
) -> None:
    calls = []

    def invoke(executable: str, args: list[str]) -> None:
        assert executable == ("/usr/bin/agent-sec-cli" if turn else "agent-sec-cli")
        calls.append("--guardian" in args)

    monkeypatch.setenv("AGENT_SEC_COSH_SANDBOX_ALL_SHELL", all_shell)
    monkeypatch.setenv("AGENT_SEC_COSH_SANDBOX_PERMISSION_SOURCE", source)
    monkeypatch.setenv("AGENT_SEC_COSH_SANDBOX_APPROVAL_MODE", mode)
    monkeypatch.setenv("ASC_INTENT_DRIFT_MODE", drift)
    monkeypatch.delenv("ASC_INTENT_DRIFT_AUDIT", raising=False)
    monkeypatch.setattr(hook.sys, "argv", ["hook", "--turn"] if turn else ["hook"])
    monkeypatch.setattr(hook.sys, "stdin", SimpleNamespace(buffer=io.BytesIO()))
    monkeypatch.setattr(hook.os, "execvp", invoke)
    monkeypatch.setattr(hook.shutil, "which", lambda _: "/usr/bin/agent-sec-cli")
    with monkeypatch.context() as patch:
        patch.setattr(
            hook.os, "stat", lambda *_: SimpleNamespace(st_uid=0, st_mode=0o755)
        )
        hook.main()
    assert calls == expected


@pytest.mark.parametrize("event", ["UserPromptSubmit", "Stop"])
@pytest.mark.parametrize("mode", ["observe", "block", "audit"])
@pytest.mark.parametrize("fallback", ["trusted", "untrusted", "exec_error"])
def test_untrusted_guardian_keeps_drift_turn(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    event: str,
    mode: str,
    fallback: str,
) -> None:
    payload = json.dumps(
        {"hook_event_name": event, "session_id": "s", "run_id": "r"}
    ).encode()
    source = io.BytesIO(payload)
    monkeypatch.setattr(hook.sys, "stdin", SimpleNamespace(buffer=source))
    monkeypatch.setattr(hook.sys, "argv", ["hook", "--turn"])
    monkeypatch.setenv("AGENT_SEC_COSH_SANDBOX_ALL_SHELL", "1")
    monkeypatch.setenv("AGENT_SEC_COSH_SANDBOX_PERMISSION_SOURCE", "command")
    monkeypatch.setenv("AGENT_SEC_COSH_SANDBOX_APPROVAL_MODE", "auto")
    monkeypatch.setenv("ASC_INTENT_DRIFT_MODE", mode if mode != "audit" else "")
    monkeypatch.setenv("ASC_INTENT_DRIFT_AUDIT", "1" if mode == "audit" else "0")
    calls = []

    def which(name: str, path: str | None = None) -> str:
        return f"{path or '/tmp/untrusted'}/{name}"

    def metadata(path: str) -> SimpleNamespace:
        if "/untrusted/" in path or path == "/usr/local":
            return SimpleNamespace(st_uid=1000, st_mode=0o755)
        return SimpleNamespace(
            st_uid=0, st_mode=0o775 if fallback == "untrusted" else 0o755
        )

    def invoke(executable: str, args: list[str]) -> None:
        assert executable == "/usr/bin/agent-sec-cli"
        assert args[-4:] == ["intent", "drift-hook", "--host", "cosh"]
        assert "--guardian" not in args
        if fallback == "exec_error":
            raise OSError("adapter unavailable")
        calls.append(hook.sys.stdin.buffer.read())

    monkeypatch.setattr(hook.shutil, "which", which)
    monkeypatch.setattr(hook.os, "execvp", invoke)
    with monkeypatch.context() as patch:
        patch.setattr(hook.os, "stat", metadata)
        hook.main()
    if fallback == "trusted":
        assert calls == [payload]
    else:
        assert not calls
        assert source.read() == payload
        message = json.loads(capsys.readouterr().out)["systemMessage"]
        assert "Intent drift check unavailable" in message
        assert "Manual approval retained" in message


@pytest.mark.parametrize("missing", [True, False])
def test_turn_requires_trusted_cli(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], missing: bool
) -> None:
    monkeypatch.setattr(hook.sys, "argv", ["hook", "--turn"])
    monkeypatch.delenv("ASC_INTENT_DRIFT_MODE", raising=False)
    monkeypatch.delenv("ASC_INTENT_DRIFT_AUDIT", raising=False)
    monkeypatch.setenv("AGENT_SEC_COSH_SANDBOX_ALL_SHELL", "1")
    monkeypatch.setenv("AGENT_SEC_COSH_SANDBOX_PERMISSION_SOURCE", "command")
    monkeypatch.setenv("AGENT_SEC_COSH_SANDBOX_APPROVAL_MODE", "auto")
    monkeypatch.setattr(
        hook.shutil, "which", lambda _: None if missing else "/tmp/untrusted/cli"
    )
    monkeypatch.setattr(
        hook.os, "execvp", lambda *_: pytest.fail("unexpected execution")
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            hook.os, "stat", lambda *_: SimpleNamespace(st_uid=1000, st_mode=0o755)
        )
        hook.main()
    assert "Manual approval retained" in capsys.readouterr().out


@pytest.mark.parametrize("location", ["HOME", "COSH_HOME", "COSH_STATES_DIR"])
def test_shell_follows_named_switch_across_updates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, location: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("COSH_HOME", raising=False)
    monkeypatch.delenv("COSH_STATES_DIR", raising=False)
    states = tmp_path / ".copilot-shell/states"
    if location != "HOME":
        monkeypatch.setenv("COSH_HOME", str(tmp_path / "custom"))
        states = tmp_path / "custom/states"
    if location == "COSH_STATES_DIR":
        states = tmp_path / "override"
        monkeypatch.setenv("COSH_STATES_DIR", str(states))
    states.mkdir(parents=True)
    registry = states / "hooks.json"
    monkeypatch.setenv("ASC_INTENT_DRIFT_MODE", "block")
    monkeypatch.setattr(
        hook,
        "_DRIFT_COMMAND",
        [sys.executable, "-c", "import sys; sys.stderr.write('conflict'); sys.exit(2)"],
    )
    assert hook.check_shell({}) == (True, "conflict")
    registry.write_text('{"disabled":["intent-drift"]}')
    assert hook.check_shell({}) == (False, "")
    registry.write_text('{"disabled":["intent-trajectory"]}')
    assert hook.check_shell({}) == (True, "conflict")


@pytest.mark.parametrize(
    "state",
    [
        b"{",
        b'{"disabled":"intent-drift"}',
        b'{"disabled":[1,"intent-drift"]}',
        pytest.param(b" " * (hook._REGISTRY_LIMIT + 1), id="oversized"),
    ],
)
def test_invalid_registry_keeps_host_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, state: bytes
) -> None:
    monkeypatch.setenv("COSH_STATES_DIR", str(tmp_path))
    (tmp_path / "hooks.json").write_bytes(state)
    assert not hook._shell_drift_disabled()


def test_non_regular_registry_does_not_block_dispatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("COSH_STATES_DIR", str(tmp_path))
    os.mkfifo(tmp_path / "hooks.json")
    assert not hook._shell_drift_disabled()


def test_child_can_block_before_consuming_a_large_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("COSH_STATES_DIR", str(tmp_path))
    monkeypatch.setenv("ASC_INTENT_DRIFT_MODE", "block")
    script = "import os, sys; os.close(0); sys.stderr.write('conflict'); sys.exit(2)"
    monkeypatch.setattr(hook, "_DRIFT_COMMAND", [sys.executable, "-c", script])
    assert hook.check_shell({"large": "a" * 200000}) == (True, "conflict")


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_shell_rejects_excess_output_before_waiting_for_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stream: str
) -> None:
    monkeypatch.setenv("COSH_STATES_DIR", str(tmp_path))
    monkeypatch.setenv("ASC_INTENT_DRIFT_MODE", "block")
    script = (
        f"import sys; sys.{stream}.write('x' * {hook._OUTPUT_LIMIT+1}); sys.exit(2)"
    )
    monkeypatch.setattr(hook, "_DRIFT_COMMAND", [sys.executable, "-c", script])
    assert hook.check_shell({"large": "a" * 200000}) == (
        False,
        "Intent drift check unavailable.",
    )


def test_shell_shares_output_limit_and_times_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("COSH_STATES_DIR", str(tmp_path))
    monkeypatch.setenv("ASC_INTENT_DRIFT_MODE", "block")
    monkeypatch.setattr(hook, "_OUTPUT_LIMIT", 32)
    script = "import sys; sys.stdin.read(); sys.stdout.write('{}'); sys.stderr.write('x'*30); sys.exit(2)"
    monkeypatch.setattr(hook, "_DRIFT_COMMAND", [sys.executable, "-c", script])
    assert hook.check_shell({"large": "a" * 200000}) == (True, "x" * 30)
    monkeypatch.setattr(hook, "_OUTPUT_LIMIT", 31)
    assert hook.check_shell({}) == (False, "Intent drift check unavailable.")
    monkeypatch.setattr(hook, "_DRIFT_TIMEOUT", 0.1)
    monkeypatch.setattr(
        hook, "_DRIFT_COMMAND", [sys.executable, "-c", "import time; time.sleep(30)"]
    )
    assert hook.check_shell({}) == (False, "Intent drift check unavailable.")
