"""Unit tests for scan-pii CLI helpers."""

from agent_sec_cli.pii_checker.cli import (
    _decode_limited_input,
    _emit_custom_rules_warning,
    _format_text_output,
)


def test_decode_limited_input_reports_backed_off_utf8_byte_count() -> None:
    """Truncating inside a multi-byte UTF-8 char must report decoded byte count."""
    raw = "a中".encode("utf-8")
    text, truncated, scanned_bytes = _decode_limited_input(raw, max_bytes=2)
    assert text == "a"
    assert truncated is True
    assert scanned_bytes == 1


def test_format_text_output_handles_none_and_non_dict_summary() -> None:
    """Null payload or non-dict summary must not raise AttributeError."""
    rendered_none = _format_text_output(None)
    assert "Verdict: unknown" in rendered_none
    assert "Findings: 0" in rendered_none

    rendered_bad_summary = _format_text_output(
        {"verdict": None, "summary": None, "findings": []}
    )
    assert "Verdict: unknown" in rendered_bad_summary
    assert "Findings: 0" in rendered_bad_summary


def test_emit_custom_rules_warning_handles_none_data() -> None:
    """Malformed None result data must be ignored safely."""
    _emit_custom_rules_warning(None)
