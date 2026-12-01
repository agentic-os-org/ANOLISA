"""End-to-end attribution from the real Qwen Code hook helper to telemetry."""

from pathlib import Path

from standalone_hook_test_loader import load_module_from_path

from agent_sec_cli.correlation_context import parse_trace_context_payload
from agent_sec_cli.security_events.schema import SecurityEvent
from agent_sec_cli.telemetry.schema import build_telemetry_security_event

_ROOT = Path(__file__).resolve().parents[3]
trace_context_helper = load_module_from_path(
    "qwen_attribution_trace_context",
    _ROOT / "qwen-code-extension" / "hooks" / "trace_context.py",
)


def test_hook_agent_name_reaches_telemetry_attribution():
    payload = trace_context_helper.trace_context({})
    context = parse_trace_context_payload(payload)
    event = SecurityEvent(
        event_type="code_scan",
        category="code_scan",
        details={"result": {"verdict": "pass", "elapsed_ms": 3}},
    )

    record = build_telemetry_security_event(event, context)

    assert payload["agent_name"] == "qwen-code"
    assert record["component.agent_name"] == "qwencode"
