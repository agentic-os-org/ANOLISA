"""Short-policy binding and assertions for the real Claude SDK/CLI fixture."""

import json
from pathlib import Path
import subprocess
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "crates/aw-cli/tests/fixtures"))
import short_policy
from short_policy import SCENARIOS


def bind(
    value: dict[str, Any],
    case: Path,
    worker: Path,
    tokenless: Path,
    sec_core_provider: Path,
) -> Path:
    wrapper = short_policy.record_tokenless(case, tokenless)
    tokenless_argv = value["spec"]["providers"]["tokenless"]["transport"]["argv"]
    tokenless_argv[tokenless_argv.index("--cli") + 1] = str(wrapper)
    scanner = case / "short-scanner.py"
    scanner.write_text(
        f"#!{sys.executable}\n" + (worker.parent / "short_scanner.py").read_text()
    )
    scanner.chmod(0o700)
    value["spec"]["providers"]["security"] = {
        "protocol": "aw-provider/v1alpha2",
        "transport": {
            "type": "stdio",
            "location": "agent",
            "argv": [
                str(sec_core_provider.resolve()),
                "--cli",
                str(scanner),
                "--socket",
                str(case / "scanner.sock"),
            ],
        },
        "timeout_ms": 2000,
        "max_output_bytes": 65536,
        "config": {"version": 1, "mode": "block"},
    }
    return short_policy.write(
        value,
        case,
        {
            "shell_scan": {"provider": "security", "version": "0.2.4"},
            "tool_output_compression": {"provider": "tokenless", "version": "0.2.4"},
        },
    )


def verify(
    aw: Path,
    config: Path,
    case: Path,
    state: Path,
    mode: str,
    report: dict[str, Any],
    stderr: str,
) -> dict[str, Any]:
    allowed = mode in {"shell_allowed", "compression_adopted", "compression_recoverable_failure"}
    assert report["effect"] == allowed, report
    events = report["events"]
    before = [event for event in events if event["hook_event_name"] == "PreToolUse"]
    after = [
        event
        for event in events
        if event["hook_event_name"] in {"PostToolUse", "PostToolUseFailure"}
    ]
    assert len(before) == 1 and len(after) == int(allowed), report
    scans_path = case / "short-scans.jsonl"
    scans = (
        [json.loads(line) for line in scans_path.read_text().splitlines()]
        if scans_path.exists()
        else []
    )
    assert len(scans) == 1 and scans[0] == before[0]["tool_input"]["command"], scans

    wire_path = case / "tokenless-wire.jsonl"
    wires = (
        [json.loads(line) for line in wire_path.read_text().splitlines()]
        if wire_path.exists()
        else []
    )
    assert len(wires) == int(allowed), wires
    if allowed:
        assert wires[0]["request"]["operation"] == "post_tool", wires
        result = report["tool_results"][-1]["content"]
        original = wires[0]["request"]["input"]["content"]
        if mode == "compression_recoverable_failure":
            assert wires[0]["code"] == 7 and result == original, report
        else:
            assert wires[0]["code"] == 0, wires
            assert len(result) < len(original), report
            assert json.loads(result) == json.loads(original), report
            assert result == wires[0]["response"]["result"]["output"], report
    if mode == "shell_changed_after_check":
        assert not report["rewritten_effect"], report
        assert "Tool argument rewriting is unsupported with AW" in json.dumps(report), report

    journal = [
        json.loads(line)["record"]
        for path in (state / "journal").glob("*.jsonl")
        for line in path.read_text().splitlines()
    ]
    completed = [record for record in journal if record.get("phase") == "completed"]
    if mode == "shell_denied":
        assert any(record.get("policy_block") is True for record in completed), completed
    if mode == "shell_required_failure":
        assert any(
            record.get("status") == "error" and record.get("failure_action") == "block"
            for record in completed
        ), completed
    checked = json.loads(
        subprocess.check_output(
            [str(aw), "config", "validate", "--config", str(config), "--json"], timeout=5
        )
    )["result"]
    assert checked["policy_source_sha256"] == short_policy.digest(), checked
    return {
        "mode": mode,
        "output": str(case),
        "events": len(before) + len(after),
        "session_id": before[0]["session_id"],
        "policy_sha256": short_policy.digest(),
        "tokenless_calls": len(wires),
    }
