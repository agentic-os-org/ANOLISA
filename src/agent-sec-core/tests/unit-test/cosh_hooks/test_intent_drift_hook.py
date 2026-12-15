"""Verify the independent Cosh intent hook switches at the wrapper entry point."""

import io
import json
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
