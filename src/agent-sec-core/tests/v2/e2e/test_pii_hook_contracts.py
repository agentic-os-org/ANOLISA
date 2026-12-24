"""Direct Hook contracts with real Rust PII subprocesses, without Agent hosts.

Only observability record storage is isolated. Installed-layout acceptance must
load installed plugin assets and fails if any asset is absent.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "tests/v2/fixtures"
HOSTS = ("codex", "qoder", "qwen", "cosh")
EVENTS = {
    "UserPromptSubmit": ("prompt", "user_input"),
    "PreToolUse": ("tool_input", "tool_input"),
    "PostToolUse": ("tool_response", "tool_output"),
}
SECRET = "SecretToken987"
TEXT = f"password={SECRET}"


def _asset(host):
    layout = os.environ.get("PII_HOOK_LAYOUT", "source")
    assert layout in {
        "source",
        "installed",
        "raw",
    }, f"unknown PII hook layout: {layout}"
    if layout == "raw":
        path = {
            "codex": Path("/usr/local/share/anolisa/adapters/sec-core/codex/hooks"),
            "qoder": Path("/usr/local/share/anolisa/adapters/sec-core/qoder/hooks"),
            "qwen": Path("/usr/local/share/anolisa/adapters/sec-core/qwencode/hooks"),
            "cosh": Path("/usr/local/share/anolisa/extensions/agent-sec-core/hooks"),
            "hermes": Path("/usr/local/share/anolisa/adapters/sec-core/hermes"),
            "openclaw": Path(
                "/usr/local/share/anolisa/adapters/sec-core/openclaw/dist"
            ),
        }[host]
    else:
        relative = {
            "codex": "codex-plugin/hooks-plugin/hooks",
            "qoder": "qoder-plugin/hooks",
            "qwen": "qwen-code-extension/hooks",
            "cosh": "cosh-extension/hooks",
            "hermes": "hermes-plugin",
            "openclaw": "openclaw-plugin/dist",
        }[host]
        root = Path(os.environ.get("PII_HOOK_ASSET_ROOT", "/opt/agent-sec"))
        path = (root if layout == "installed" else ROOT) / relative
        if layout == "installed" and host == "cosh":
            path = Path(
                os.environ.get(
                    "PII_COSH_HOOK_DIR",
                    "/usr/share/anolisa/extensions/agent-sec-core/hooks",
                )
            )
    assert path.is_dir(), f"required {host} plugin assets missing: {path}"
    return path


def _lines(path):
    return (
        [json.loads(line) for line in path.read_text().splitlines()]
        if path.exists()
        else []
    )


@pytest.fixture
def hook_environment(pii_daemon, pii_environment, tmp_path, monkeypatch):
    binary = shutil.which("agent-sec-cli")
    assert binary
    router = tmp_path / "bin"
    router.mkdir()
    entry = router / "agent-sec-cli"
    entry.write_text(
        f"#!{sys.executable}\n" + (FIXTURES / "pii_cli_router.py").read_text()
    )
    entry.chmod(0o755)
    monkeypatch.setenv("PII_TEST_RUST_CLI", binary)
    monkeypatch.setenv("PII_TEST_CALLS", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("PII_TEST_RECORDS", str(tmp_path / "records.jsonl"))
    monkeypatch.setenv("AGENT_SEC_DAEMON_SOCKET", str(pii_daemon.socket_path))
    monkeypatch.setenv("PII_CHECKER_HOOK_ENABLED", "true")
    monkeypatch.setenv("OBSERVABILITY_HOOK_ENABLED", "true")
    monkeypatch.setenv("PATH", str(router) + os.pathsep + os.environ["PATH"])
    return pii_environment[0], tmp_path


def _run(argv, payload, extra_env=None):
    result = subprocess.run(
        argv,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env={**os.environ, **(extra_env or {})},
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert SECRET not in result.stdout + result.stderr
    return json.loads(result.stdout) if result.stdout.strip() else {}


def _payload(event, text=TEXT):
    field, _ = EVENTS[event]
    return {
        "hook_event_name": event,
        field: text,
        "tool_name": "read_file",
        "session_id": "pii-session",
        "turn_id": "pii-run",
        "run_id": "pii-run",
        "tool_use_id": "pii-tool",
        "tool_call_id": "pii-tool",
        "model": "fixture-model",
    }


def _all_keys(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from _all_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from _all_keys(child)


def _audit(environment, source, verdict=None):
    audit, directory = environment
    events = _lines(audit / "security-events.jsonl")
    assert events, "the real Rust scanner must produce a terminal audit event"
    calls = {
        call["pid"]
        for call in _lines(directory / "calls.jsonl")
        if call["command"] == "scan-pii"
    }
    for event in events:
        assert event["category"] == "pii_scan"
        assert (
            event["pid"] in calls
        ), "audit PID must belong to the exec'd Rust subprocess"
        assert event["uid"] == os.getuid()
        assert event["details"]["request"]["source"] == source
        if verdict:
            assert event["details"]["result"]["verdict"] == verdict
    serialized = json.dumps(events)
    assert SECRET not in serialized
    keys = set(_all_keys(events))
    assert "raw_evidence" not in keys and "redacted_text" not in keys
    return events


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("event", EVENTS)
@pytest.mark.parametrize("policy", ["observe", "warn", "ask", "block"])
@pytest.mark.parametrize(
    "text,verdict",
    [("ordinary text", "pass"), ("alice@company.cn", "warn"), (TEXT, "deny")],
)
def test_standalone_pii_decisions(
    host, event, policy, text, verdict, hook_environment, monkeypatch
):
    monkeypatch.setenv("PII_CHECKER_MODE", policy)
    output = _run(
        [sys.executable, str(_asset(host) / "pii_checker_hook.py")],
        _payload(event, text),
    )
    events = _audit(hook_environment, EVENTS[event][1], verdict)
    assert len(events) == 1
    assert events[0]["session_id"] == "pii-session"
    if verdict == "pass" or policy == "observe":
        assert output in ({}, {"decision": "allow"})
    elif (
        verdict == "warn"
        or policy == "warn"
        or (
            policy == "ask"
            and (
                host == "codex"
                or event == "PostToolUse"
                or (host != "cosh" and event == "UserPromptSubmit")
            )
        )
    ):
        assert output.get("systemMessage") or (
            output.get("decision") == "allow" and output.get("reason")
        )
    elif policy == "ask":
        if host == "cosh":
            assert output["decision"] == "ask"
        else:
            assert output["hookSpecificOutput"]["permissionDecision"] == "ask"
    elif host == "qoder":
        if event == "UserPromptSubmit":
            assert output["decision"] == "deny"
        elif event == "PreToolUse":
            assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
        else:
            assert output["hookSpecificOutput"]["updatedToolOutput"]
    elif host == "qwen" and event == "PreToolUse":
        assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
    else:
        assert output["decision"] == "block"
        if host == "qwen" and event == "PostToolUse":
            assert output["continue"] is False and output["stopReason"]


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("event", EVENTS)
def test_standalone_scanner_failure_preserves_fail_open(
    host, event, hook_environment, monkeypatch
):
    monkeypatch.setenv("PII_CHECKER_MODE", "block")
    monkeypatch.setenv(
        "AGENT_SEC_DAEMON_SOCKET", str(hook_environment[1] / "missing.sock")
    )
    output = _run(
        [sys.executable, str(_asset(host) / "pii_checker_hook.py")], _payload(event)
    )
    assert output in ({}, {"decision": "allow"})
    assert not _lines(hook_environment[0] / "security-events.jsonl")


def test_qwen_oversized_benign_input_scans_prefix_and_reports_truncation(
    hook_environment, monkeypatch
):
    monkeypatch.setenv("PII_CHECKER_MODE", "block")
    limit = 1024 * 1024
    benign_text = "ordinary benign text " * ((limit // 20) + 2)
    payload = _payload("UserPromptSubmit", benign_text)
    result = subprocess.run(
        [sys.executable, str(_asset("qwen") / "pii_checker_hook.py")],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=os.environ.copy(),
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert SECRET not in result.stdout + result.stderr
    assert "ordinary benign text" not in result.stdout + result.stderr
    output = json.loads(result.stdout)
    assert f"truncated to the first {limit} bytes" in result.stderr
    assert "remaining content was not scanned" in result.stderr
    assert f"truncated to the first {limit} bytes" in output["systemMessage"]
    assert "warning only" in output["systemMessage"]
    [event] = _audit(hook_environment, "user_input", "pass")
    summary = event["details"]["result"]["summary"]
    assert summary["truncated"] is True
    assert summary["bytes_scanned"] == limit
    assert summary["scanned_bytes"] == limit
    assert summary["coverage"] == {
        "status": "partial",
        "reasons": ["input_truncated"],
    }


def test_qwen_oversized_multibyte_input_reports_actual_utf8_scan_boundary(
    hook_environment, monkeypatch
):
    monkeypatch.setenv("PII_CHECKER_MODE", "block")
    limit = 1024 * 1024
    benign_text = "a" * (limit - 1) + "🙂" + "tail"
    payload = _payload("UserPromptSubmit", benign_text)
    result = subprocess.run(
        [sys.executable, str(_asset("qwen") / "pii_checker_hook.py")],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=os.environ.copy(),
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert SECRET not in result.stdout + result.stderr
    assert "🙂" not in result.stdout + result.stderr
    output = json.loads(result.stdout)
    assert f"truncated to the first {limit - 1} bytes" in result.stderr
    assert f"truncated to the first {limit} bytes" not in result.stderr
    assert "remaining content was not scanned" in result.stderr
    assert f"truncated to the first {limit - 1} bytes" in output["systemMessage"]
    assert f"truncated to the first {limit} bytes" not in output["systemMessage"]
    assert "warning only" in output["systemMessage"]
    [event] = _audit(hook_environment, "user_input", "pass")
    summary = event["details"]["result"]["summary"]
    assert summary["truncated"] is True
    assert summary["bytes_scanned"] == limit
    assert summary["scanned_bytes"] == limit - 1
    assert summary["coverage"] == {
        "status": "partial",
        "reasons": ["input_truncated"],
    }


def _hermes(hook, event):
    plugin_root = _asset("hermes")
    environment = {"PYTHONPATH": str(plugin_root)}
    if os.environ.get("PII_HOOK_LAYOUT") == "raw":
        environment["PII_TEST_HERMES_PLUGIN_ROOT"] = str(plugin_root)
    return _run(
        [sys.executable, str(FIXTURES / "hermes_pii_hook.py")],
        {"hook": hook, "event": event},
        environment,
    )


def _openclaw(hook, event, version="2026.4.14"):
    return _run(
        ["node", str(FIXTURES / "openclaw_pii_hook.mjs")],
        {
            "hook": hook,
            "event": event,
            "version": version,
            "context": {
                "sessionId": "pii-session",
                "runId": "pii-run",
                "toolCallId": "pii-tool",
            },
        },
        {"PII_TEST_OPENCLAW_DIST": str(_asset("openclaw"))},
    )


@pytest.mark.parametrize("host", [*HOSTS, "hermes", "openclaw"])
def test_dense_report_blocks_with_complete_finding_count(
    host, hook_environment, monkeypatch
):
    monkeypatch.setenv("PII_CHECKER_MODE", "block")
    text = "a@b.co " * 20_000 + "\npassword=abcdefghijklmnop"
    if host == "hermes":
        output = _hermes("pre_tool_call", {"tool_name": "read", "args": text})
        assert output["action"] == "block"
        notice = output["message"]
    elif host == "openclaw":
        output = _openclaw("before_tool_call", {"toolName": "read", "params": text})
        assert output["result"]["block"] is True
        notice = output["result"]["blockReason"]
    else:
        output = _run(
            [sys.executable, str(_asset(host) / "pii_checker_hook.py")],
            _payload("PreToolUse", text),
        )
        if host in {"qoder", "qwen"}:
            assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
            notice = output["hookSpecificOutput"]["permissionDecisionReason"]
        else:
            assert output["decision"] == "block"
            notice = output["reason"]
    assert "20001" in notice and "20000" in notice
    assert "abcdefghijklmnop" not in json.dumps(output)
    [event] = _audit(hook_environment, "tool_input", "deny")
    summary = event["details"]["result"]["summary"]
    assert summary["total"] == 20_001
    assert summary["by_severity"] == {"deny": 1, "warn": 20_000}
    assert summary["findings_truncated"] is True
    assert summary["coverage"] == {"status": "complete", "reasons": []}
    assert "abcdefghijklmnop" not in json.dumps(event)


@pytest.mark.parametrize("policy", ["observe", "warn", "ask", "block"])
@pytest.mark.parametrize(
    "hook,fields,source",
    [
        (
            "pre_llm_call",
            {"messages": [{"role": "user", "content": TEXT}]},
            "user_input",
        ),
        ("pre_tool_call", {"tool_name": "read", "args": TEXT}, "tool_input"),
        (
            "post_tool_call",
            {"tool_name": "read", "args": {}, "result": TEXT},
            "tool_output",
        ),
        ("post_llm_call", {"assistant_response": TEXT}, "model_output"),
    ],
)
def test_hermes_native_pii_contract(
    policy, hook, fields, source, hook_environment, monkeypatch
):
    monkeypatch.setenv("PII_CHECKER_MODE", policy)
    output = _hermes(hook, {**fields, "session_id": "pii-session"})
    if hook == "pre_tool_call" and policy == "block":
        assert output["action"] == "block" and output["message"]
    else:
        assert output is None
    assert len(_audit(hook_environment, source, "deny")) == 1


@pytest.mark.parametrize("policy", ["observe", "warn", "ask", "block"])
@pytest.mark.parametrize(
    "hook,fields,source",
    [
        ("before_dispatch", {"content": TEXT}, "user_input"),
        ("before_agent_run", {"prompt": TEXT}, "model_input"),
        (
            "before_tool_call",
            {"toolName": "read", "params": {"content": TEXT}},
            "tool_input",
        ),
        ("after_tool_call", {"toolName": "read", "result": TEXT}, "tool_output"),
        ("llm_output", {"response": TEXT}, "model_output"),
    ],
)
def test_openclaw_native_pii_contract(
    policy, hook, fields, source, hook_environment, monkeypatch
):
    monkeypatch.setenv("PII_CHECKER_MODE", policy)
    version = "2026.5.12" if hook == "before_agent_run" else "2026.4.14"
    output = _openclaw(hook, fields, version)
    decision = output["result"]
    if hook == "before_dispatch" and policy == "block":
        assert decision["handled"] is True and decision["text"]
    elif hook == "before_agent_run" and policy == "block":
        assert decision["outcome"] == "block" and decision["message"]
    elif hook == "before_tool_call" and policy == "block":
        assert decision["block"] is True and decision["blockReason"]
    elif hook == "before_tool_call" and policy == "ask":
        assert decision["requireApproval"]["title"] == "PII Checker Security Review"
        assert decision["requireApproval"]["severity"] == "critical"
    else:
        assert decision is None
    if policy != "observe":
        assert any("[pii-checker]" in message for message in output["logs"])
    assert len(_audit(hook_environment, source, "deny")) == 1


@pytest.mark.parametrize("host", ["hermes", "openclaw"])
def test_native_scanner_failure_preserves_fail_open(
    host, hook_environment, monkeypatch
):
    monkeypatch.setenv("PII_CHECKER_MODE", "block")
    monkeypatch.setenv(
        "AGENT_SEC_DAEMON_SOCKET", str(hook_environment[1] / "missing.sock")
    )
    if host == "hermes":
        assert _hermes("pre_tool_call", {"tool_name": "read", "args": TEXT}) is None
    else:
        assert (
            _openclaw(
                "before_tool_call", {"toolName": "read", "params": {"content": TEXT}}
            )["result"]
            is None
        )
    assert not _lines(hook_environment[0] / "security-events.jsonl")


@pytest.mark.parametrize("host", [*HOSTS, "hermes", "openclaw"])
@pytest.mark.parametrize("available", [True, False])
def test_observability_redacts_or_drops_sensitive_fields(
    host, available, hook_environment, monkeypatch
):
    if not available:
        monkeypatch.setenv(
            "AGENT_SEC_DAEMON_SOCKET", str(hook_environment[1] / "missing.sock")
        )
    if host == "hermes":
        _hermes(
            "observability",
            {
                "hook": "before_agent_run",
                "metadata": {"sessionId": "pii-session", "runId": "pii-run"},
                "metrics": {"prompt": TEXT, "model_id": "fixture-model"},
            },
        )
    elif host == "openclaw":
        _openclaw("llm_input", {"prompt": TEXT, "model": "fixture-model"})
    else:
        _run(
            [sys.executable, str(_asset(host) / "observability_hook.py")],
            _payload("UserPromptSubmit"),
        )
    records = _lines(hook_environment[1] / "records.jsonl")
    assert len(records) == 1
    assert SECRET not in json.dumps(records)
    if available:
        assert "REDACTED" in json.dumps(records)
        _audit(hook_environment, "observability", "deny")
    else:
        assert "prompt" not in records[0]["metrics"]
        assert not _lines(hook_environment[0] / "security-events.jsonl")
