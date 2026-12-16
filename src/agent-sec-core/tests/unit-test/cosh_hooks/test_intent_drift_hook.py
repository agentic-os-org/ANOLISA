"""Verify the independent Cosh intent hook switches at the wrapper entry point."""

import io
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
