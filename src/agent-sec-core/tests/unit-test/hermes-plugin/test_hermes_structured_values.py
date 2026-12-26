"""Regression tests for tuple and structured Hermes hook payloads."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from hermes_plugin_src.capabilities.pii_scan import PiiScanCapability
from hermes_plugin_src.cli_runner import CliResult, record_hermes_observability
from hermes_plugin_src.pii_text import extract_user_text


def _make_pii_capability() -> PiiScanCapability:
    cap = PiiScanCapability()
    cap._timeout = 5.0
    cap._include_low_confidence = False
    return cap


def _record() -> dict:
    return {
        "hook": "before_agent_run",
        "observedAt": "2026-05-18T00:00:00Z",
        "metadata": {
            "sessionId": "session-1",
            "runId": "00000000-0000-0000-0000-000000000000",
        },
        "metrics": {},
    }


def test_extract_user_text_reads_tuple_messages_content_and_role() -> None:
    messages = (
        {"role": "assistant", "content": "old"},
        {
            "role": " USER ",
            "content": (
                {"type": "text", "text": "first line"},
                {"type": "input_text", "text": {"value": "second line"}},
                "third line",
            ),
        },
    )

    assert extract_user_text(messages, {}) == "first line\nsecond line\nthird line"


def test_extract_user_text_reads_structured_user_message_values() -> None:
    assert (
        extract_user_text(
            (),
            {"user_message": [{"type": "input_text", "text": "alice@example.com"}]},
        )
        == "alice@example.com"
    )
    assert (
        extract_user_text(
            None,
            {"prompt": {"content": "sk-structured-secret"}},
        )
        == "sk-structured-secret"
    )


@patch("hermes_plugin_src.capabilities.pii_scan.call_agent_sec_cli")
def test_pii_scan_reads_tuple_messages_with_nested_text(mock_cli) -> None:
    mock_cli.return_value = CliResult(
        stdout=json.dumps({"verdict": "pass", "findings": []}),
        stderr="",
        exit_code=0,
    )
    cap = _make_pii_capability()

    cap._on_pre_llm_call(
        messages=(
            {
                "role": "USER",
                "content": ({"text": {"value": "sk-tuple-secret"}},),
            },
        )
    )

    mock_cli.assert_called_once()
    assert mock_cli.call_args.kwargs["stdin"] == "sk-tuple-secret"


@patch("hermes_plugin_src.capabilities.pii_scan.call_agent_sec_cli")
def test_pii_scan_reads_structured_user_message_list(mock_cli) -> None:
    mock_cli.return_value = CliResult(
        stdout=json.dumps({"verdict": "pass", "findings": []}),
        stderr="",
        exit_code=0,
    )
    cap = _make_pii_capability()

    cap._on_pre_llm_call(
        user_message=[{"type": "input_text", "text": "alice@example.com"}]
    )

    mock_cli.assert_called_once()
    assert mock_cli.call_args.kwargs["stdin"] == "alice@example.com"


@patch("hermes_plugin_src.cli_runner.call_agent_sec_cli")
def test_observability_redacts_sensitive_dicts_inside_tuples(
    mock_cli: MagicMock,
) -> None:
    def fake_cli(args: list[str], **_kwargs: object) -> CliResult:
        if args[0] == "scan-pii":
            return CliResult(
                stdout=json.dumps({"redacted_text": "[REDACTED]"}),
                stderr="",
                exit_code=0,
            )
        return CliResult(stdout="", stderr="", exit_code=0)

    mock_cli.side_effect = fake_cli
    record = _record()
    record["metrics"] = {
        "items": ({"prompt": "alice@example.com"},),
        "nested": [({"result": "sk-tuple-secret"},)],
        "tool_name": "terminal",
    }

    result = record_hermes_observability(record, timeout=5.0)

    assert result.exit_code == 0
    payload = json.loads(mock_cli.call_args_list[-1].kwargs["stdin"])
    assert payload["metrics"]["items"] == [{"prompt": "[REDACTED]"}]
    assert payload["metrics"]["nested"] == [[{"result": "[REDACTED]"}]]
    assert payload["metrics"]["tool_name"] == "terminal"
    assert "alice@example.com" not in json.dumps(payload)
    assert "sk-tuple-secret" not in json.dumps(payload)
