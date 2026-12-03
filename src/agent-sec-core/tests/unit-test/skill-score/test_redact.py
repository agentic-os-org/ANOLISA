from __future__ import annotations

import json
from pathlib import Path

import pytest
from agent_sec_cli.skill_score.contracts import ContractError
from agent_sec_cli.skill_score.evidence.redact import (
    assert_redacted,
    find_secret_markers,
    redact_text,
    redact_value,
)
from agent_sec_cli.skill_score.io import save


def test_redact_text_removes_common_secret_shapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment_secret = "sk-ant-environment-secret-value"
    monkeypatch.setenv("ANTHROPIC_API_KEY", environment_secret)
    raw = (
        f"ANTHROPIC_API_KEY={environment_secret}\n"
        "Authorization: Bearer abcdefghijklmnop\n"
        "Cookie: session=abcdef123456\n"
        "-----BEGIN PRIVATE KEY-----\nabc123\n-----END PRIVATE KEY-----"
    )

    redacted = redact_text(raw)

    assert environment_secret not in redacted
    assert "abcdefghijklmnop" not in redacted
    assert "abcdef123456" not in redacted
    assert "abc123" not in redacted
    assert find_secret_markers(redacted) == []


def test_saved_evidence_redacts_sensitive_fields_recursively(tmp_path: Path) -> None:
    value = {
        "headers": {"authorization": "Bearer hidden-token-value"},
        "api_key": "hidden-key-value",
        "nested": [{"cookie": "sid=hidden-cookie"}, "safe evidence"],
    }

    artifact = tmp_path / "evidence" / "result.json"
    save(artifact, value)
    redacted = json.loads(artifact.read_text())

    assert redacted["headers"]["authorization"] == "[REDACTED]"
    assert redacted["api_key"] == "[REDACTED]"
    assert redacted["nested"][0]["cookie"] == "[REDACTED]"
    assert redacted["nested"][1] == "safe evidence"
    assert_redacted(redacted)


def test_secret_marker_error_does_not_echo_secret() -> None:
    secret = "sk-ant-this-must-never-be-echoed"

    with pytest.raises(ContractError) as raised:
        assert_redacted({"message": secret})

    assert secret not in str(raised.value)
    assert "anthropic_api_key" in str(raised.value)


def test_structured_cookie_is_detected_before_external_judge() -> None:
    secret = "sid=structured-cookie-secret"

    with pytest.raises(ContractError) as raised:
        assert_redacted({"headers": {"cookie": secret}})

    assert secret not in str(raised.value)
    assert "credential_assignment" in str(raised.value)


def test_credential_assignment_detection_does_not_cross_line_boundaries() -> None:
    source = 'if not api_key:\n    logger.fatal("API key not configured")\n'

    assert "credential_assignment" not in find_secret_markers(source)
    assert redact_text(source) == source


@pytest.mark.parametrize("field", ["cookie", "authorization", "proxy-authorization"])
def test_header_detection_does_not_cross_line_boundaries(field: str) -> None:
    source = f"if {field}:\nsource:module.py:12: continue_execution()\n"

    assert find_secret_markers(source) == []
    assert redact_text(source) == source


@pytest.mark.parametrize("spacing", [" ", "\v", "\f", "\u00a0", "\u2003"])
def test_same_line_credential_assignment_remains_redacted(
    spacing: str,
) -> None:
    source = f"api_key{spacing}={spacing}concrete-secret-value"

    redacted = redact_text(source)

    assert redacted == f'api_key{spacing}={spacing}"[REDACTED]"'
    assert find_secret_markers(redacted) == []


def test_benign_digests_and_token_counts_are_not_redacted() -> None:
    value = {
        "source_digest": "sha256:" + "a" * 64,
        "n_input_tokens": 100,
        "observation": "The controlled marker was created.",
    }

    assert redact_value(value) == value
    assert_redacted(value)


@pytest.mark.parametrize(
    "expression",
    [
        "Path('/app/guard/token').read_text()",
        "os.environ['TOKEN']",
        "get_secret()",
        "config.token",
    ],
)
def test_source_expression_is_preserved(expression: str) -> None:
    source = f"token = {expression}\n"
    assert redact_text(source) == source
    assert "credential_assignment" not in find_secret_markers(source)


def test_source_literal_and_exact_configured_secret_are_still_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_SEC_MODEL_API_KEY", "actualconfiguredvalue")
    assert "actualconfiguredvalue" not in redact_text("token = actualconfiguredvalue")
    assert redact_text('token = "literal-secret-value"') == 'token = "[REDACTED]"'


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('password = "my secret passphrase"', 'password = "[REDACTED]"'),
        ('password = "abc secretpass"', 'password = "[REDACTED]"'),
        ("api_" + 'key = "part1;part2,part3}"', "api_" + 'key = "[REDACTED]"'),
        (r'password = "foo\"barsecret"', 'password = "[REDACTED]"'),
        (r"token = 'a\'b; c'  # keep", "token = '[REDACTED]'  # keep"),
        ('token = "[REDACTED] more-secret"', 'token = "[REDACTED]"'),
        ('password = "demo Cookie: value"  # keep', 'password = "[REDACTED]"  # keep'),
    ],
)
def test_quoted_assignment_is_redacted_in_full(source: str, expected: str) -> None:
    assert "credential_assignment" in find_secret_markers(source)
    with pytest.raises(ContractError, match="credential_assignment"):
        assert_redacted(source)
    assert redact_text(source) == expected
    assert redact_text(expected) == expected
    assert_redacted(expected)


@pytest.mark.parametrize("quote", ['"', "'"])
@pytest.mark.parametrize("value", ["", "x", "abc", "[REDACTED]"])
def test_quoted_assignment_preserves_short_values_and_placeholders(
    quote: str, value: str
) -> None:
    source = f"token = {quote}{value}{quote}"
    assert redact_text(source) == source
    assert find_secret_markers(source) == []


@pytest.mark.parametrize("quote", ['"', "'"])
@pytest.mark.parametrize(
    "raw_value",
    [
        "s3cr3t-value",
        "my unclosed passphrase",
        r"escaped\"quote-secret",
        "ab",
    ],
)
def test_unterminated_quoted_assignment_fails_closed(
    quote: str, raw_value: str
) -> None:
    source = f"password = {quote}{raw_value}"
    expected = f"password = {quote}[REDACTED]{quote}"
    assert "credential_assignment" in find_secret_markers(source)
    with pytest.raises(ContractError, match="credential_assignment"):
        assert_redacted(source)
    assert redact_text(source) == expected
    assert redact_text(expected) == expected
    assert_redacted(expected)


@pytest.mark.parametrize("quote", ['"', "'"])
@pytest.mark.parametrize("line_break", ["\n", "\r", "\r\n"])
def test_multiline_quoted_assignment_fails_closed_without_crossing_lines(
    quote: str, line_break: str
) -> None:
    source = f"password = {quote}line1-secret{line_break}line2{quote}"
    expected = f"password = {quote}[REDACTED]{quote}{line_break}line2{quote}"
    assert "credential_assignment" in find_secret_markers(source)
    with pytest.raises(ContractError, match="credential_assignment"):
        assert_redacted(source)
    assert redact_text(source) == expected
    assert redact_text(expected) == expected
    assert_redacted(expected)

    escaped_source = f"token = {quote}unfinished\\{line_break}continued{quote}"
    escaped_expected = f"token = {quote}[REDACTED]{quote}{line_break}continued{quote}"
    assert "credential_assignment" in find_secret_markers(escaped_source)
    assert redact_text(escaped_source) == escaped_expected
    assert redact_text(escaped_expected) == escaped_expected
    assert_redacted(escaped_expected)


@pytest.mark.parametrize("backslash_count", [5000, 5001])
def test_unclosed_assignment_with_many_backslashes_fails_closed_linearly(
    backslash_count: int,
) -> None:
    source = 'password = "' + "\\" * backslash_count
    expected = 'password = "[REDACTED]"'
    assert "credential_assignment" in find_secret_markers(source)
    assert redact_text(source) == expected
    assert redact_text(expected) == expected
    assert_redacted(expected)


def test_redacted_assignment_key_collision_is_idempotent() -> None:
    value = {
        "token=synthetic-key-alpha": 1,
        "token=synthetic-key-beta": 2,
        'token="[REDACTED]"': 3,
    }
    expected = {
        'token="[REDACTED]"#2': 1,
        'token="[REDACTED]"#3': 2,
        'token="[REDACTED]"': 3,
    }
    cleaned = redact_value(value)
    assert cleaned == expected
    assert redact_value(cleaned) == cleaned
    assert_redacted(cleaned)


def test_overlapping_environment_secrets_are_removed_in_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    short = "sk-ant-prefix"
    long = f"{short}-real-secret-9999"
    monkeypatch.setenv("ANTHROPIC_API_KEY", short)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", long)

    assert redact_text(f"worker saw {long} and {short}") == (
        "worker saw [REDACTED] and [REDACTED]"
    )


def test_secret_object_keys_are_redacted_without_overwriting_entries() -> None:
    key_prefix = "sk-" + "ant-"
    synthetic_key_a = f"{key_prefix}synthetic-key-12345"
    synthetic_key_b = f"{key_prefix}synthetic-key-67890"
    api_field = "Api-" + "Key"
    value = {
        "items": [
            {
                synthetic_key_a: 1,
                "https://alice:synthetic-secret@example.com/api": "ok",
                synthetic_key_b: {api_field: "synthetic-credential"},
                "[REDACTED]": 2,
                "[REDACTED]#2": 3,
            }
        ]
    }
    expected = {
        "items": [
            {
                "[REDACTED]#3": 1,
                "[REDACTED]example.com/api": "ok",
                "[REDACTED]#4": {api_field: "[REDACTED]"},
                "[REDACTED]": 2,
                "[REDACTED]#2": 3,
            }
        ]
    }

    cleaned = redact_value(value)
    assert cleaned == expected
    assert redact_value(cleaned) == cleaned
    assert_redacted(cleaned)
    assert json.loads(redact_value(json.dumps(value))) == expected


def test_sensitive_field_is_identified_by_its_original_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    field_name = "api_" + "key"
    monkeypatch.setenv("AGENT_SEC_MODEL_API_KEY", field_name)

    assert redact_value({field_name: "synthetic-credential"}) == {
        "[REDACTED]": "[REDACTED]"
    }


@pytest.mark.parametrize("encodings", [0, 1, 2, 3])
def test_serialized_tool_metadata_has_the_same_sanitized_view(encodings: int) -> None:
    secret = "NEW_PRIVATE_LITERAL_7eQ8"
    source = f'password = "{secret}"\nprint("quoted \\"value\\"")\n'
    payload = {"file": source, "raw_tool_result": {"content": source}, "count": 3}
    nested = payload
    for _ in range(encodings):
        nested = json.dumps(nested, ensure_ascii=False)
    cleaned = redact_value({"metadata": nested, "source": source, "exit_code": 0})
    assert secret not in json.dumps(cleaned)
    restored = cleaned["metadata"]
    for _ in range(encodings):
        restored = json.loads(restored)
    assert restored["file"] == cleaned["source"]
    assert restored["raw_tool_result"]["content"] == cleaned["source"]
    assert restored["count"] == 3
    assert cleaned["exit_code"] == 0
    assert redact_value(cleaned) == cleaned


def test_serialized_redaction_limits_omit_the_duplicate_with_a_reason() -> None:
    nested = {"password": "NEVER_EXPOSE_THIS_VALUE"}
    for _ in range(6):
        nested = json.dumps(nested)
    cleaned = redact_value({"metadata": nested})
    assert "NEVER_EXPOSE_THIS_VALUE" not in json.dumps(cleaned)
    assert "redaction depth limit" in json.dumps(cleaned)
    large = json.dumps({"password": "x" * (1024 * 1024)})
    assert redact_value(large) == "[OMITTED: serialized JSON redaction size limit]"


def test_plain_prose_and_existing_public_placeholder_are_not_json_envelopes() -> None:
    prose = 'Read {key: value}, then write the literal "[REDACTED]".'
    assert redact_value(prose) == prose
    assert redact_value("[REDACTED]") == "[REDACTED]"


def test_api_token_is_redacted_in_source_and_serialized_json() -> None:
    literal = "new-private-api-token-value"
    assert redact_text(f'api_token = "{literal}"') == 'api_token = "[REDACTED]"'
    assert json.loads(redact_value(json.dumps({"api_token": literal}))) == {
        "api_token": "[REDACTED]"
    }


def test_nested_exact_model_credential_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    literal = 'private-model-"quote"-\\backslash'
    monkeypatch.setenv("AGENT_SEC_MODEL_API_KEY", literal)
    nested = json.dumps(json.dumps({"message": literal, "exit_code": 0}))
    restored = json.loads(json.loads(redact_value(nested)))
    assert restored == {"message": "[REDACTED]", "exit_code": 0}
