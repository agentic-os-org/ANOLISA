"""Command candidates remain requests throughout the native Cosh handoff."""

import io
import json
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from standalone_hook_test_loader import load_standalone_hook

HOOKS = Path(__file__).resolve().parents[3] / "cosh-extension" / "hooks"
bridge = load_standalone_hook(
    "command_permissions_bridge", HOOKS / "sandbox_authorization.py"
)
guard = load_standalone_hook("command_permissions_guard", HOOKS / "sandbox-guard.py")
HANDOFF = shlex.join(
    [
        "/usr/bin/agent-sec-cli",
        "--socket",
        "/run/agent-sec-core/daemon.sock",
        "sandbox",
        "hook",
        "execute",
        "command-decision",
    ]
)
CANDIDATE = {
    "outcome": "candidate",
    "policy": "",
    "caveats": ["Script internals are unknown."],
}


@pytest.fixture
def dynamic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, str]:
    monkeypatch.setitem(
        sys.modules,
        "sandbox_paths",
        SimpleNamespace(
            DEFAULT_PERMISSIONS_TEMPLATE=str(tmp_path / "permissions.json.template")
        ),
    )
    monkeypatch.setenv(bridge.SOURCE_ENV, "command")
    monkeypatch.delenv(bridge.APPROVAL_ENV, raising=False)
    monkeypatch.setenv(bridge.RUNTIME_ENV, str(tmp_path / "runtime.cedar"))
    monkeypatch.delenv("AGENT_SEC_COSH_SANDBOX_PERMISSIONS", raising=False)
    monkeypatch.setenv("COSH_HOOK_EMPTY_OUTPUT_POLICY", "block")
    monkeypatch.delenv("AGENT_SEC_DAEMON_SOCKET", raising=False)
    monkeypatch.setattr(bridge.shutil, "which", lambda _: "/usr/bin/agent-sec-cli")
    return {
        "session_id": "session",
        "run_id": "run",
        "cwd": str(tmp_path),
        "task": "must not be forwarded",
    }


@pytest.mark.parametrize("tool", ["shell", "run_shell_command"])
@pytest.mark.parametrize(
    "outcome", ["block", "observe", "timeout", "invalid", "disabled"]
)
def test_shell_drift_precedes_sandbox_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    tool: str,
    outcome: str,
) -> None:
    event = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": {"command": "make publish"},
    }
    calls = []

    def drift(payload: dict[str, Any]) -> subprocess.CompletedProcess:
        argv = guard.intent_drift_hook._DRIFT_COMMAND
        assert "drift-hook" in argv and payload == event
        calls.append("drift")
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, 4.5)
        if outcome == "invalid":
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        if outcome == "block":
            return subprocess.CompletedProcess(argv, 2, "", "task conflict")
        return subprocess.CompletedProcess(argv, 0, '{"systemMessage":"observed"}', "")

    def authorize(payload: dict[str, Any], command: str) -> dict[str, Any]:
        assert payload == event and command == "make publish"
        calls.append("prepare")
        return {"decision": "ask", "systemMessage": "approval"}

    monkeypatch.setenv(bridge.ALL_SHELL_ENV, "1")
    monkeypatch.setenv(bridge.SOURCE_ENV, "command")
    monkeypatch.setenv(
        "ASC_INTENT_DRIFT_MODE",
        {"disabled": "", "observe": "observe"}.get(outcome, "block"),
    )
    monkeypatch.delenv("ASC_INTENT_DRIFT_AUDIT", raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    monkeypatch.setenv("COSH_STATES_DIR", str(tmp_path))
    monkeypatch.setattr(guard.intent_drift_hook, "_run_shell_drift", drift)
    monkeypatch.setattr(guard, "prepare_authorized", authorize)
    guard.main()
    result = json.loads(capsys.readouterr().out)
    if outcome == "block":
        assert calls == ["drift"]
        assert result["decision"] == "block" and result["reason"] == "task conflict"
    else:
        assert calls == (["prepare"] if outcome == "disabled" else ["drift", "prepare"])
        assert result["decision"] == "ask"
        notice = {"disabled": "", "observe": "observed\n"}.get(
            outcome, "Intent drift check unavailable.\n"
        )
        assert result["systemMessage"] == notice + "approval"


def test_audit_without_all_shell_keeps_legacy_command_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    event = {"tool_name": "shell", "tool_input": {"command": "sudo echo ok"}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    monkeypatch.setattr(guard.os, "getuid", lambda: 0)
    monkeypatch.delenv(bridge.ALL_SHELL_ENV, raising=False)
    monkeypatch.delenv("ASC_INTENT_DRIFT_MODE", raising=False)
    monkeypatch.setenv("ASC_INTENT_DRIFT_AUDIT", "1")
    monkeypatch.setenv("COSH_STATES_DIR", str(tmp_path))
    monkeypatch.setattr(
        guard.intent_drift_hook,
        "_run_shell_drift",
        lambda *args, **kwargs: response({"systemMessage": "observed"}),
    )
    guard.main()
    result = json.loads(capsys.readouterr().out)
    assert result["decision"] == "allow"
    assert result["systemMessage"].startswith("observed\n")
    assert result["hookSpecificOutput"]["tool_input"]["command"] == "echo ok"


@pytest.mark.parametrize("mode", ["manual", "auto", "shadow", "AUTO"])
def test_guardian_command_mode(dynamic, monkeypatch, mode):
    monkeypatch.setenv(bridge.APPROVAL_ENV, mode)
    payloads = []

    def run(argv, **kwargs):
        if "propose-command" in argv:
            return response(CANDIDATE)
        timeout_ms = int(argv[argv.index("--timeout-ms") + 1])
        assert timeout_ms == (5000 if mode == "manual" else 20000)
        payloads.append(json.loads(kwargs["input"]))
        return response(authorized("ask"))

    monkeypatch.setattr(bridge.subprocess, "run", run)
    result = bridge.prepare_authorized({**dynamic, "guardian": "auto"}, "pwd")
    if mode == "AUTO":
        assert result["decision"] == "block" and not payloads
    else:
        assert result["decision"] == "ask"
        assert payloads[0].get("guardian", "manual") == mode
        assert "task" not in payloads[0]


def response(value: object, code: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        returncode=code, stdout=json.dumps(value), stderr="test failure" if code else ""
    )


def authorized(decision: str = "allow") -> dict[str, Any]:
    result = {
        "decision": decision,
        "reason": "PDP decision",
        "systemMessage": "PDP decision",
    }
    if decision != "block":
        result["hookSpecificOutput"] = {"tool_input": {"command": HANDOFF}}
    return result


def prepared(
    dynamic: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    summary: object,
    decision: str = "allow",
) -> dict[str, Any]:
    """Returns the projection for a proposal with the CLI's display summary."""
    policy = 'permit(principal, action == SecCore::Action::"file.read", resource);'

    def run(args: list[str], **kwargs: Any) -> SimpleNamespace:
        if "propose-command" in args:
            assert "--include-summary" in args
            return response(CANDIDATE | {"policy": policy, "summary": summary})
        path = Path(args[args.index("--permissions") + 1])
        assert path.read_text() == policy
        return response(authorized(decision))

    monkeypatch.setattr(bridge.subprocess, "run", run)
    return bridge.prepare_authorized(dynamic, "bash scripts/build-with-setup.sh")


def test_candidate_summary_is_shown_in_governance(
    dynamic: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = [
        "file.write out/build.log (operation create)",
        "forbid file.write out/private/*",
        "file.exec scripts/build.sh",
        "process.spawn bash",
    ]
    result = prepared(dynamic, monkeypatch, summary)
    assert result["reason"] == "PDP decision"
    notice = result["systemMessage"]
    expected = "Requested permissions: file.write out/build.log (operation create)"
    assert f"\n{expected}" in notice
    assert "\n  forbid file.write out/private/*" in notice
    assert "\n  file.exec scripts/build.sh" in notice
    assert "\n  process.spawn bash" in notice
    assert CANDIDATE["caveats"][0] not in notice


def test_approval_shows_the_pdp_message_and_candidate_summary(
    dynamic: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proposal = CANDIDATE | {
        "policy": 'permit(principal, action == SecCore::Action::"file.read", resource);',
        "summary": ["file.read src/*"],
    }
    monkeypatch.setenv(bridge.ALL_SHELL_ENV, "true")
    monkeypatch.setattr(
        bridge.subprocess,
        "run",
        lambda args, **kwargs: response(
            proposal if "propose-command" in args else authorized("ask")
        ),
    )
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(dynamic | {"tool_input": {"command": "cat src/README"}})
        ),
    )

    guard.main()

    result = json.loads(capsys.readouterr().out)
    assert result["decision"] == "ask"
    assert result["reason"] == "PDP decision"
    assert result["systemMessage"] == (
        "PDP decision\nRequested permissions: file.read src/*"
    )
    assert result["hookSpecificOutput"]["tool_input"]["command"] == HANDOFF


def test_blocked_request_only_shows_pdp_message(
    dynamic: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert prepared(dynamic, monkeypatch, ["file.read src/*"], "block") == authorized(
        "block"
    )


def test_candidate_summary_wraps_inside_the_card_width(
    dynamic: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    targets = ", ".join(
        f"out/very-long-artifact-name-{index}.log" for index in range(6)
    )
    notice = prepared(dynamic, monkeypatch, [f"file.write {targets}"])["systemMessage"]
    block = notice.splitlines()[1:]
    assert block[0].startswith("Requested permissions: file.write ")
    assert len(block) > 1
    assert all(line.startswith("  ") for line in block[1:])
    assert all(len(line) <= bridge.MAX_POLICY_WIDTH for line in block)


@pytest.mark.parametrize("include_short_targets", [False, True])
def test_long_candidate_target_keeps_permission_rows(
    dynamic: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    include_short_targets: bool,
) -> None:
    long_path = "out/" + "a" * 80 + ".log"
    summary = [f"file.write {long_path}"]
    if include_short_targets:
        summary = [
            "file.read /etc/hostname",
            f"file.write {long_path}, out/short.log",
            "process.spawn cat",
        ]
    notice = prepared(dynamic, monkeypatch, summary)["systemMessage"]
    block = notice.splitlines()[1:]
    assert block[0].startswith("Requested permissions: ")
    assert "file.write" in notice
    assert any(row.lstrip().startswith("out/aaaa") and "…" in row for row in block)
    assert all(len(row) <= bridge.MAX_POLICY_WIDTH for row in block)
    if include_short_targets:
        assert "file.read /etc/hostname" in notice
        assert "…,\n  out/short.log" in notice
        assert "process.spawn cat" in notice


@pytest.mark.parametrize("summary", [None, [], ["file.read bad\nline"]])
def test_unavailable_candidate_summary_keeps_the_plain_notice(
    dynamic: dict[str, str], monkeypatch: pytest.MonkeyPatch, summary: object
) -> None:
    result = prepared(dynamic, monkeypatch, summary)
    assert result["reason"] == "PDP decision"
    assert result["systemMessage"] == (
        "PDP decision\nRequested permissions: summary unavailable."
    )


@pytest.mark.parametrize("decision", ["allow", "ask", "block"])
@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("preset", [False, True])
def test_candidate_uses_same_command_cwd_and_private_cleaned_file(
    dynamic: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    decision: str,
    configured: bool,
    preset: bool,
) -> None:
    if not preset:
        monkeypatch.delenv(bridge.RUNTIME_ENV)
    calls, paths = [], []
    mode_file = Path(dynamic["cwd"]) / "landlock.conf"
    if configured:
        mode_file.write_text("required\n")
    command = "printf '%s' '$secret'; python3 run.py"

    def run(args: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append((args, kwargs))
        if "propose-command" in args:
            assert args[args.index("--command") + 1] == command
            assert args[args.index("--cwd") + 1] == dynamic["cwd"]
            assert "input" not in kwargs
            assert int(args[args.index("--timeout-ms") + 1]) <= 38000
            return response(CANDIDATE)
        payload = json.loads(kwargs["input"])
        assert payload == {
            key: dynamic[key] for key in ("session_id", "run_id", "cwd")
        } | {"tool_input": {"command": command}, "command_mode": True}
        path = Path(args[args.index("--permissions") + 1])
        paths.append(path)
        assert path.read_text() == ""
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert ("--runtime-permissions" in args) == preset
        if configured:
            assert args[args.index("--landlock-config") + 1] == str(mode_file)
        else:
            assert "--landlock-config" not in args
        assert kwargs["timeout"] <= bridge.PREPARE_TIMEOUT
        return response(authorized(decision))

    monkeypatch.setattr(bridge.subprocess, "run", run)
    result = bridge.prepare_authorized(dynamic, command)
    assert result["decision"] == decision
    assert result["reason"] == "PDP decision"
    notice = result["systemMessage"]
    if decision == "block":
        assert notice == "PDP decision"
    else:
        assert "Requested permissions: no command-specific permissions." in notice
    assert CANDIDATE["caveats"][0] not in notice
    assert len(calls) == 2
    assert all(not path.exists() for path in paths)


@pytest.mark.parametrize(
    "proposal,expected",
    [
        (
            {"outcome": "needs_clarification", "reasons": ["Specify the destination."]},
            "Specify the destination",
        ),
        ({"outcome": "needs_clarification", "reasons": []}, "invalid"),
        ({"outcome": "allow", "policy": ""}, "outcome"),
        ({"outcome": "candidate", "policy": None, "caveats": []}, "candidate"),
        ({"outcome": "candidate", "policy": "", "caveats": "lost"}, "explanation"),
        (
            {"outcome": "candidate", "policy": "", "caveats": ["unknown\nbehavior"]},
            "explanation",
        ),
        (CANDIDATE | {"unexpected": True}, "outcome"),
        ([], "response"),
    ],
)
def test_zero_exit_is_not_permission(
    dynamic: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    proposal: object,
    expected: str,
) -> None:
    calls = []
    monkeypatch.setattr(
        bridge.subprocess,
        "run",
        lambda args, **kw: calls.append(args) or response(proposal),
    )
    result = bridge.prepare_authorized(dynamic, "echo test")
    assert result["decision"] == "block"
    assert expected in result["reason"]
    assert "hookSpecificOutput" not in result
    assert len(calls) == 1


@pytest.mark.parametrize("stage", ["intent", "prepare"])
@pytest.mark.parametrize("failure", ["timeout", "unavailable", "malformed", "os"])
def test_failures_never_fallback_and_clean_candidates(
    dynamic: dict[str, str], monkeypatch: pytest.MonkeyPatch, stage: str, failure: str
) -> None:
    paths, calls = [], []

    def run(args: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append(args)
        is_intent = "propose-command" in args
        if not is_intent:
            paths.append(Path(args[args.index("--permissions") + 1]))
        if is_intent and stage == "prepare":
            return response(CANDIDATE)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        if failure == "os":
            raise OSError("service unavailable")
        if failure == "malformed":
            return SimpleNamespace(returncode=0, stdout="{", stderr="")
        return response({}, 1)

    monkeypatch.setattr(bridge.subprocess, "run", run)
    result = bridge.prepare_authorized(dynamic, "echo test")
    assert result["decision"] == "block"
    assert "hookSpecificOutput" not in result
    assert len(calls) == (1 if stage == "intent" else 2)
    assert all(not path.exists() for path in paths)
    assert CANDIDATE["caveats"][0] not in result["systemMessage"]


@pytest.mark.parametrize(("mode", "expected_ms"), [("manual", 5000), ("auto", 3750)])
def test_generation_and_authorization_share_total_budget(
    dynamic: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    expected_ms: int,
) -> None:
    monkeypatch.setenv(bridge.APPROVAL_ENV, mode)
    clock = [100.0]
    monkeypatch.setattr(bridge.time, "monotonic", lambda: clock[0])

    def run(args: list[str], **kwargs: Any) -> SimpleNamespace:
        if "propose-command" in args:
            clock[0] += 39
            return response(CANDIDATE)
        assert kwargs["timeout"] == 16
        assert int(args[args.index("--timeout-ms") + 1]) == expected_ms
        return response(authorized())

    monkeypatch.setattr(bridge.subprocess, "run", run)
    assert bridge.prepare_authorized(dynamic, "true")["decision"] == "allow"


def test_overlapping_invocations_have_independent_candidate_files(
    dynamic: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = []

    def run(args: list[str], **kwargs: Any) -> SimpleNamespace:
        if "propose-command" in args:
            return response(CANDIDATE | {"policy": args[args.index("--command") + 1]})
        path = Path(args[args.index("--permissions") + 1])
        paths.append(path)
        if len(paths) == 1:
            assert bridge.prepare_authorized(dynamic, "second")["decision"] == "allow"
            assert path.read_text() == "first"
        else:
            assert path.read_text() == "second"
            assert paths[0].exists()
        return response(authorized())

    monkeypatch.setattr(bridge.subprocess, "run", run)
    assert bridge.prepare_authorized(dynamic, "first")["decision"] == "allow"
    assert paths[0] != paths[1]
    assert all(not path.exists() for path in paths)


def test_dynamic_finish_does_not_need_fixed_permission_configuration(
    dynamic: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    monkeypatch.setattr(
        bridge.subprocess,
        "run",
        lambda args, **kw: calls.append(args)
        or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    assert bridge.finish_authorized({"tool_input": {"command": HANDOFF}}) == {}
    assert len(calls) == 1 and "finish" in calls[0] and "execute" not in calls[0]


def test_guard_proposes_the_original_command_including_sudo(
    dynamic: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(bridge.ALL_SHELL_ENV, "true")
    calls = []
    monkeypatch.setattr(
        guard,
        "prepare_authorized",
        lambda payload, command: calls.append(command) or authorized(),
    )
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(dynamic | {"tool_input": {"command": "sudo -n python3 run.py"}})
        ),
    )
    guard.main()
    assert json.loads(capsys.readouterr().out)["decision"] == "allow"
    assert calls == ["sudo -n python3 run.py"]


@pytest.mark.parametrize(
    "source,preset",
    [
        ("unknown", "/runtime"),
        ("command", ""),
        ("command", "relative"),
        ("", "/runtime"),
    ],
)
def test_invalid_source_or_preset_blocks_without_fixed_fallback(
    dynamic: dict[str, str], monkeypatch: pytest.MonkeyPatch, source: str, preset: str
) -> None:
    monkeypatch.setenv(bridge.SOURCE_ENV, source)
    monkeypatch.setenv(bridge.RUNTIME_ENV, preset)
    monkeypatch.setenv("AGENT_SEC_COSH_SANDBOX_PERMISSIONS", "/wide-fixed.json")
    monkeypatch.setattr(
        bridge.subprocess, "run", lambda *a, **kw: pytest.fail("must not call CLI")
    )
    assert bridge.prepare_authorized(dynamic, "echo test")["decision"] == "block"


def test_dynamic_source_cannot_bypass_host_compatibility(
    dynamic: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COSH_HOOK_EMPTY_OUTPUT_POLICY")
    monkeypatch.setattr(
        bridge.subprocess, "run", lambda *a, **kw: pytest.fail("must not call CLI")
    )
    result = bridge.prepare_authorized(dynamic, "echo test")
    assert result["decision"] == "block"
    assert "upgrade Cosh NG" in result["reason"]


def test_dynamic_source_does_not_enable_all_shell_authorization(
    dynamic: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv(bridge.ALL_SHELL_ENV, raising=False)
    monkeypatch.setattr(
        guard,
        "prepare_authorized",
        lambda *a, **kw: pytest.fail("authorization must remain disabled"),
    )
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(json.dumps(dynamic | {"tool_input": {"command": "echo test"}})),
    )
    guard.main()
    assert json.loads(capsys.readouterr().out) == {"decision": "allow"}


def test_additional_permissions_are_only_forwarded_to_prepare(
    dynamic: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = {"network": {"enabled": True}}
    event = dict(
        dynamic, tool_input={"command": "ignored", "additional_permissions": extra}
    )

    def run(args: list[str], **kwargs: Any) -> SimpleNamespace:
        if "propose-command" in args:
            assert "input" not in kwargs
            return response(CANDIDATE)
        payload = json.loads(kwargs["input"])
        assert payload["tool_input"] == {
            "command": "pwd",
            "additional_permissions": extra,
        }
        assert payload["command_mode"] is True
        return response(authorized("ask"))

    monkeypatch.setattr(bridge.subprocess, "run", run)
    assert bridge.prepare_authorized(event, "pwd")["decision"] == "ask"
    event["tool_input"]["additional_permissions"] = {}
    assert bridge.prepare_authorized(event, "pwd")["decision"] == "block"
