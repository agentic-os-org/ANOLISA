"""Unit tests for the Qwen Code Skill Ledger command hook."""

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from standalone_hook_test_loader import load_standalone_hook

_ROOT = Path(__file__).resolve().parents[3]
_EXTENSION_DIR = _ROOT / "qwen-code-extension"
_HOOK_PATH = _EXTENSION_DIR / "hooks" / "skill_ledger_hook.py"

skill_ledger_hook = load_standalone_hook("qwen_skill_ledger_hook", _HOOK_PATH)


def _event(skill_name="test-skill", cwd="/workspace", **overrides):
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "skill",
        "tool_input": {"skill": skill_name},
        "cwd": str(cwd),
        "session_id": "session-1",
        "tool_use_id": "tool-use-1",
        "tool_call_id": "tool-call-1",
    }
    payload.update(overrides)
    return payload


def _run_main(monkeypatch, capsys, payload):
    value = json.dumps(payload) if not isinstance(payload, str) else payload
    monkeypatch.setattr(sys, "stdin", io.StringIO(value))
    skill_ledger_hook.main()
    captured = capsys.readouterr()
    return json.loads(captured.out), captured.err


def _lookup_result(directory):
    return SimpleNamespace(
        returncode=0,
        stdout=json.dumps(
            {
                "status": "matched",
                "directory": str(directory),
            }
        ),
    )


@pytest.mark.parametrize(
    ("returncode", "stdout", "code"),
    [
        (1, "", "skill_lookup_failed"),
        (0, "not JSON", "skill_lookup_failed"),
        (
            0,
            '{"status":"matched","directory":"relative"}',
            "skill_lookup_failed",
        ),
        (0, '{"status":"ambiguous_same_level"}', "ambiguous_same_level"),
    ],
)
def test_lookup_failures_skip_ledger(
    monkeypatch, capsys, tmp_path, returncode, stdout, code
):
    monkeypatch.setattr(
        skill_ledger_hook.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=returncode, stdout=stdout),
    )
    monkeypatch.setattr(
        skill_ledger_hook, "_ensure_keys", lambda *_: pytest.fail("unexpected init")
    )
    output, stderr = _run_main(monkeypatch, capsys, _event(cwd=tmp_path))
    assert output == {}
    assert f'"code":"{code}"' in stderr


@pytest.mark.parametrize(
    "payload",
    [
        "not-json",
        [],
        {"hook_event_name": "PostToolUse"},
        _event(tool_name="run_shell_command"),
        _event(tool_input={}),
        _event(tool_input={"skill": 7}),
        _event(cwd=None),
    ],
)
def test_invalid_or_unrelated_input_is_fail_open(monkeypatch, capsys, payload):
    monkeypatch.setattr(
        skill_ledger_hook,
        "_show_skill",
        lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected show")),
    )

    output, _ = _run_main(monkeypatch, capsys, payload)

    assert output == {}


def test_hook_disabled_short_circuits_before_work(monkeypatch, capsys):
    monkeypatch.setattr(skill_ledger_hook, "_HOOK_ENABLED", False)
    monkeypatch.setattr(
        skill_ledger_hook.json,
        "load",
        lambda _stream: pytest.fail("input should not be read"),
    )
    monkeypatch.setattr(
        skill_ledger_hook,
        "_resolve_skill_dir",
        lambda *_args: pytest.fail("skills should not be resolved"),
    )
    monkeypatch.setattr(
        skill_ledger_hook,
        "_ensure_keys",
        lambda *_args: pytest.fail("keys should not be initialized"),
    )
    monkeypatch.setattr(
        skill_ledger_hook,
        "_show_skill",
        lambda *_args: pytest.fail("CLI should not be called"),
    )

    skill_ledger_hook.main()

    assert json.loads(capsys.readouterr().out) == {}


def test_lookup_passes_host_parameters_and_bounded_timeout(monkeypatch, tmp_path):
    expected = tmp_path / "selected-directory"

    def run(argv, **kwargs):
        assert argv == [
            "agent-sec-cli",
            "skill-ledger",
            "resolve-qwen-skill",
            f"--cwd={tmp_path}",
            "--",
            "declared-name",
        ]
        assert kwargs["timeout"] == skill_ledger_hook._LOOKUP_TIMEOUT_SECONDS
        return _lookup_result(expected)

    monkeypatch.setattr(skill_ledger_hook.subprocess, "run", run)
    payload = _event("declared-name", cwd=tmp_path)
    assert (
        skill_ledger_hook._resolve_skill_dir("declared-name", str(tmp_path), payload)
        == expected
    )


def test_lookup_forwards_only_path_free_candidate_diagnostics(
    monkeypatch, capsys, tmp_path
):
    directory = tmp_path / "selected-directory"
    response = json.loads(_lookup_result(directory).stdout)
    response["diagnostics"] = [
        "symlink_outside_skill_root",
        "invalid_skill_candidate",
        "invalid_skill_candidate",
        str(directory),
        {"detail": str(directory)},
    ]
    monkeypatch.setattr(
        skill_ledger_hook.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps(response)
        ),
    )
    payload = _event("declared-name", cwd=tmp_path)
    assert (
        skill_ledger_hook._resolve_skill_dir("declared-name", str(tmp_path), payload)
        == directory
    )
    stderr = capsys.readouterr().err
    assert stderr.count('"code":"invalid_skill_candidate"') == 1
    assert '"code":"symlink_outside_skill_root"' in stderr
    assert '"session_id":"session-1"' in stderr
    assert str(directory) not in stderr


@pytest.mark.parametrize(
    "code",
    (
        "model_invocation_disabled",
        "skill_disabled_by_settings",
        "skill_visibility_unknown",
    ),
)
def test_non_model_invocable_candidates_skip_ledger(
    monkeypatch, capsys, tmp_path, code
):
    monkeypatch.setenv("SKILL_LEDGER_MODE", "block")
    monkeypatch.setattr(
        skill_ledger_hook.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps({"status": code})
        ),
    )
    monkeypatch.setattr(
        skill_ledger_hook,
        "_ensure_keys",
        lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected init")),
    )
    monkeypatch.setattr(
        skill_ledger_hook,
        "_show_skill",
        lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected show")),
    )

    output, stderr = _run_main(monkeypatch, capsys, _event(cwd=tmp_path))

    assert output == {}
    assert f'"code":"{code}"' in stderr


def test_main_calls_show_for_project_candidate_without_falling_back(
    monkeypatch, capsys, tmp_path
):
    project_skill = tmp_path / "skill-directory"
    monkeypatch.setattr(
        skill_ledger_hook.subprocess,
        "run",
        lambda *_args, **_kwargs: _lookup_result(project_skill),
    )
    monkeypatch.setattr(skill_ledger_hook, "_ensure_keys", lambda *_args: True)
    captured = {}

    def fake_show(skill_dir, input_data, skill_name):
        captured.update(
            skill_dir=skill_dir,
            input_data=input_data,
            skill_name=skill_name,
        )
        return {"managed": False, "latestStatus": "unmanaged", "message": None}

    monkeypatch.setattr(skill_ledger_hook, "_show_skill", fake_show)

    output, stderr = _run_main(monkeypatch, capsys, _event(cwd=tmp_path))

    assert output == {}
    assert captured["skill_dir"] == project_skill.resolve()
    assert captured["skill_name"] == "test-skill"
    assert '"code":"unmanaged"' in stderr


def test_main_defaults_to_ask_for_managed_risk(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("SKILL_LEDGER_MODE", raising=False)
    skill_root = tmp_path / "skill-directory"
    monkeypatch.setattr(
        skill_ledger_hook.subprocess,
        "run",
        lambda *_args, **_kwargs: _lookup_result(skill_root),
    )
    monkeypatch.setattr(skill_ledger_hook, "_ensure_keys", lambda *_args: True)
    monkeypatch.setattr(
        skill_ledger_hook,
        "_show_skill",
        lambda *_args: {
            "latestStatus": "deny",
            "message": "review required",
        },
    )

    output, _ = _run_main(monkeypatch, capsys, _event(cwd=tmp_path))

    specific = output["hookSpecificOutput"]
    assert specific["hookEventName"] == "PreToolUse"
    assert specific["permissionDecision"] == "ask"
    assert "review required" in specific["permissionDecisionReason"]


@pytest.mark.parametrize("status", ("pass", "warn"))
@pytest.mark.parametrize("policy", ("debug", "warn", "ask", "block"))
def test_trusted_null_message_never_overrides_permission(status, policy, monkeypatch):
    monkeypatch.setenv("SKILL_LEDGER_MODE", policy)
    summary = {"latestStatus": status, "message": None}

    output = skill_ledger_hook._format_qwen(summary, "test-skill", policy, _event())

    assert json.loads(output) == {}


@pytest.mark.parametrize("status", ("none", "drifted", "deny", "tampered"))
@pytest.mark.parametrize(
    ("policy", "expected"),
    (
        ("debug", "noop"),
        ("warn", "warn"),
        ("ask", "ask"),
        ("block", "deny"),
    ),
)
def test_exposure_message_uses_policy(status, policy, expected, capsys):
    output = json.loads(
        skill_ledger_hook._format_qwen(
            {
                "latestStatus": status,
                "message": "review required",
            },
            "test-skill",
            policy,
            _event(),
        )
    )

    if expected == "noop":
        assert output == {}
        assert '"code":"exposure_warning"' in capsys.readouterr().err
    elif expected == "warn":
        assert output["systemMessage"].startswith(f"Skill Ledger [{status}]")
        assert "hookSpecificOutput" not in output
    else:
        specific = output["hookSpecificOutput"]
        assert specific["hookEventName"] == "PreToolUse"
        assert specific["permissionDecision"] == expected
        assert "review required" in specific["permissionDecisionReason"]


@pytest.mark.parametrize("policy", ("debug", "warn", "ask", "block"))
def test_unmanaged_is_always_fail_open(policy, capsys):
    output = skill_ledger_hook._format_qwen(
        {"managed": False, "latestStatus": "unmanaged", "message": None},
        "test-skill",
        policy,
        _event(),
    )

    assert json.loads(output) == {}
    assert '"code":"unmanaged"' in capsys.readouterr().err


def test_prior_user_decision_null_message_is_not_blocked():
    output = skill_ledger_hook._format_qwen(
        {
            "managed": True,
            "latestStatus": "deny",
            "message": None,
            "userDecision": {"action": "allow"},
        },
        "test-skill",
        "block",
        _event(),
    )

    assert json.loads(output) == {}


@pytest.mark.parametrize(
    "summary",
    (
        {"managed": True, "message": "warning"},
        {"managed": True, "latestStatus": "unknown", "message": "warning"},
        {"managed": True, "latestStatus": "deny"},
        {"managed": True, "latestStatus": "deny", "message": []},
        {
            "managed": "true",
            "latestStatus": "deny",
            "message": "warning",
        },
    ),
)
def test_incomplete_or_unknown_summary_is_fail_open(summary):
    output = skill_ledger_hook._format_qwen(summary, "test-skill", "block", _event())

    assert json.loads(output) == {}


def test_trace_context_prefers_tool_call_id(monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {"managed": True, "latestStatus": "pass", "message": None}
            ),
            stderr="",
        )

    monkeypatch.setattr(skill_ledger_hook.subprocess, "run", fake_run)
    payload = _event()

    summary = skill_ledger_hook._show_skill(
        Path("/resolved/skill"), payload, "test-skill"
    )

    assert summary["latestStatus"] == "pass"
    command = calls[0][0]
    context = json.loads(command[2])
    assert command[0:2] == ["agent-sec-cli", "--trace-context"]
    assert command[3:] == [
        "skill-ledger",
        "show",
        "/resolved/skill",
    ]
    assert context == {
        "agent_name": "qwen-code",
        "session_id": "session-1",
        "tool_call_id": "tool-call-1",
    }


def test_trace_context_falls_back_to_tool_use_id():
    payload = _event()
    payload.pop("tool_call_id")

    context = skill_ledger_hook.trace_context(payload)

    assert context["tool_call_id"] == "tool-use-1"


def test_missing_policy_defaults_to_ask(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SKILL_LEDGER_MODE", raising=False)

    assert skill_ledger_hook._read_policy(_event()) == "ask"


def test_invalid_mode_defaults_to_ask(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SKILL_LEDGER_MODE", "invalid")

    policy = skill_ledger_hook._read_policy(_event())

    assert policy == "ask"
    diagnostic = capsys.readouterr().err
    assert '"code":"invalid_policy"' in diagnostic
    assert "invalid SKILL_LEDGER_MODE; using ask" in diagnostic


def test_missing_keys_trigger_best_effort_init(monkeypatch, tmp_path):
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(skill_ledger_hook.subprocess, "run", fake_run)

    skill_ledger_hook._ensure_keys(_event(cwd=tmp_path), "test-skill")

    assert calls[0][0][3:] == ["skill-ledger", "init", "--no-baseline"]
    assert calls[0][1]["timeout"] == skill_ledger_hook._INIT_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    "result",
    (
        SimpleNamespace(returncode=1, stdout="", stderr="failed"),
        SimpleNamespace(returncode=0, stdout="", stderr=""),
        SimpleNamespace(returncode=0, stdout="[]", stderr=""),
        SimpleNamespace(returncode=0, stdout="not-json", stderr=""),
    ),
)
def test_show_cli_failures_are_fail_open(monkeypatch, result):
    monkeypatch.setattr(
        skill_ledger_hook.subprocess,
        "run",
        lambda *_args, **_kwargs: result,
    )

    assert skill_ledger_hook._show_skill(Path("/skill"), _event(), "test-skill") is None


def test_show_process_exception_is_fail_open(monkeypatch):
    monkeypatch.setattr(
        skill_ledger_hook.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError()),
    )

    assert skill_ledger_hook._show_skill(Path("/skill"), _event(), "test-skill") is None


def test_error_payload_cannot_hide_behind_unmanaged(monkeypatch, capsys):
    summary = {"managed": False, "status": "error", "error": "private failure"}
    assert (
        skill_ledger_hook._format_qwen(summary, "example", "block", _event())
        == skill_ledger_hook._noop()
    )
    diagnostic = capsys.readouterr().err
    assert '"code":"show_failed"' in diagnostic
    assert "private failure" not in diagnostic
