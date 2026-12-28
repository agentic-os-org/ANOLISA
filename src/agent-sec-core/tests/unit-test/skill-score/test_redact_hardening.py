"""Guard judge-bound evidence without hiding counters or source expressions."""

import json
import math
from pathlib import Path
from typing import Any

import pytest

# isort: split
from agent_sec_cli.skill_score.contracts import ContractError
from agent_sec_cli.skill_score.evidence.redact import (
    assert_redacted,
    find_secret_markers,
    redact_text,
    redact_value,
)
from agent_sec_cli.skill_score.io import save

MASK = "[REDACTED]"
LITERAL = "example-only-9472"


def rejected(value: Any, marker: str | None = None) -> None:
    with pytest.raises(ContractError) as failure:
        assert_redacted(value)
    assert LITERAL not in str(failure.value)
    if marker is not None:
        assert marker in str(failure.value)


@pytest.mark.parametrize(
    "name",
    [
        "api_key",
        "secret",
        "secret_key",
        "access_key",
        "private_key",
        "signing_key",
        "signing_secret",
        "encryption_key",
        "client_secret",
        "webhook_secret",
        "password",
        "passwd",
        "passphrase",
        "token",
        "auth_token",
        "access_token",
        "refresh_token",
        "id_token",
        "credential",
        "credentials",
        "auth_header",
        "bearer",
        "AWS_SECRET_ACCESS_KEY",
        "db_password",
        "github_token",
        "privateKey",
        "stripe_api_key",
        "appSigningKey",
        "DBPassword",
        "serviceAPIKey",
        "config.authHeader",
        "cache-PassPhrase",
        "authToken",
        "WebhookSecret",
        "clientCredentials",
        " service_api_key ",
    ],
)
def test_same_sensitive_names_for_fields_and_literals(name: str) -> None:
    raw = {"items": [{name: LITERAL}]}
    clean = redact_value(raw)
    assert clean == {"items": [{name: MASK}]}
    assert raw["items"][0][name] == LITERAL
    rejected(raw, "credential_assignment")
    assert_redacted(clean)
    for literal in (LITERAL, f'"{LITERAL}"'):
        source = f"{name}={literal}"
        assert "credential_assignment" in find_secret_markers(source)
        rejected(source)
        assert redact_text(source) == f'{name}="{MASK}"'
        assert find_secret_markers(redact_text(source)) == []


@pytest.mark.parametrize(
    "name",
    [
        "n_input_tokens",
        "max_tokens",
        "total_tokens",
        "input_tokens",
        "output_tokens",
        "token_count",
        "source_digest",
        "auth_mode",
        "public_key",
        "key_id",
        "token_usage",
        "maxTokens",
        "tokenCount",
        "notasecret",
        "monkey",
        "credential_type",
        "unbearer",
        "password_hint",
        "detoken",
    ],
)
def test_preserve_benign_names(name: str) -> None:
    raw = {name: LITERAL}
    assert redact_value(raw) == raw
    assert_redacted(raw)
    source = f'{name}="{LITERAL}"'
    assert redact_text(source) == source
    assert not find_secret_markers(source)


@pytest.mark.parametrize(
    "value", ["a", "", 25, False, None, {"nested": LITERAL}, [LITERAL]]
)
def test_structured_fields_require_placeholders_even_for_non_literals(
    value: Any,
) -> None:
    raw = {"db_password": value}
    rejected(raw, "credential_assignment")
    assert redact_value(raw) == {"db_password": MASK}
    assert_redacted(redact_value(raw))


@pytest.mark.parametrize(
    "expression",
    [
        "os.environ['NAME']",
        "Path('file').read_text()",
        "get_secret()",
        "config.token",
        "'abc'",
        "abc",
        '"[REDACTED]"',
    ],
)
def test_new_assignment_names_preserve_source_expressions(expression: str) -> None:
    text = f"signing_secret = {expression}"
    assert redact_text(text) == text
    assert not find_secret_markers(text)
    assert_redacted(text)


@pytest.mark.parametrize(
    "kind",
    [
        "PRIVATE KEY",
        "RSA PRIVATE KEY",
        "OPENSSH PRIVATE KEY",
        "ENCRYPTED PRIVATE KEY",
        "PGP PRIVATE KEY BLOCK",
    ],
)
@pytest.mark.parametrize("closed", [True, False])
def test_key_blocks_cover_the_body_until_matching_end_or_eof(
    kind: str, closed: bool
) -> None:
    block = f"-----BEGIN {kind}-----\n{LITERAL}\n"
    if closed:
        block += f"-----END {kind}-----\nafter"
    raw = "before\n" + block
    expected = "before\n" + MASK + ("\nafter" if closed else "")
    assert "private_key" in find_secret_markers(raw)
    assert redact_text(raw) == expected
    assert redact_value([raw]) == [expected]
    rejected([raw], "private_key")
    assert_redacted([expected])


def test_repeated_partial_headers_do_not_leave_fragments() -> None:
    public = "-----BEGIN PUBLIC KEY-----\npublic\n-----END PUBLIC KEY-----\n"
    raw = public + ("-----BEGIN PRIVATE KEY-----\n" * 300) + LITERAL
    assert redact_text(raw) == public + MASK
    assert not find_secret_markers(public)


@pytest.mark.parametrize(
    "scheme",
    [
        "http",
        "https",
        "ws",
        "wss",
        "postgres",
        "postgresql",
        "mysql",
        "mariadb",
        "redis",
        "rediss",
        "mongodb",
        "mongodb+srv",
        "amqp",
        "amqps",
        "ssh",
        "sftp",
        "ftp",
        "POSTGRES",
    ],
)
@pytest.mark.parametrize("user", ["", "user"])
def test_url_passwords_are_removed_and_host_is_retained(scheme: str, user: str) -> None:
    raw = f"{scheme}://{user}:{LITERAL}@cache.example:123/path"
    expected = MASK + "cache.example:123/path"
    assert "url_credentials" in find_secret_markers(raw)
    assert redact_text(raw) == expected
    assert redact_value({"uri": raw}) == {"uri": expected}
    rejected({"uri": raw}, "url_credentials")
    assert_redacted(expected)


@pytest.mark.parametrize(
    ("prefix", "url"),
    [
        ("", "https://user:p#a/b?c@example.com/path"),
        ("", "https://user:p#a?c@example.com/path"),
        ("", "https://user:p?b#c@example.com/path"),
        ("", "https://us?er:p#c@example.com/path"),
        ("", "https://:123?x@example.com/path"),
        ("https://proxy.example?next=", "https://user:p#c@example.com/path"),
        ("+foo-bar.", "https://user:secret@example.com/path"),
        ("+foo-bar.", "redis://:p#a/b?c@example.com/path"),
    ],
)
def test_redact_url_credentials_with_punctuation_or_prefix(
    prefix: str, url: str
) -> None:
    raw = prefix + url
    expected = prefix + MASK + "example.com/path"
    assert "url_credentials" in find_secret_markers(raw)
    rejected({"uri": raw}, "url_credentials")
    assert redact_text(raw) == expected
    assert redact_value({"uri": raw}) == {"uri": expected}
    assert_redacted(expected)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com:8443/path",
        "postgres://localhost:5432/db",
        "ssh://git@github.com/org/repo",
        "https://host:82?to=a@b",
        "https://host:82/path/a@b",
        "https://host:82#to=a@b",
        "https://[::1]:8443/path/a@b",
    ],
)
def test_urls_without_passwords_remain_public(url: str) -> None:
    assert redact_text(url) == url
    assert not find_secret_markers(url)
    assert_redacted(url)


def test_nested_bom_json_is_safe_at_publication(tmp_path: Path) -> None:
    inner = "\ufeff" + json.dumps({"credential": LITERAL, "output_tokens": 73})
    value = {"metadata": json.dumps([inner])}
    rejected(value)
    path = tmp_path / "artifact.json"
    save(path, value)
    stored = json.loads(path.read_text())
    item = json.loads(stored["metadata"])[0]
    assert json.loads(item) == {"credential": MASK, "output_tokens": 73}
    assert redact_value(stored) == stored
    assert_redacted(stored)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_invalid_json_numbers_cannot_publish_credentials(constant: str) -> None:
    raw = (
        '{"credential":"'
        + LITERAL
        + '","api_key":"'
        + LITERAL
        + '","score":'
        + constant
        + "}"
    )
    rejected(raw)
    cleaned = redact_value(raw)
    assert LITERAL not in cleaned
    assert MASK in cleaned
    assert constant not in cleaned
    json.dumps(json.loads(cleaned), allow_nan=False)
    assert_redacted(cleaned)


@pytest.mark.parametrize("number", [math.nan, math.inf, -math.inf])
def test_nonfinite_numbers_are_not_valid_evidence(number: float) -> None:
    rejected({"score": number})
    with pytest.raises(ContractError):
        redact_value({"score": number})


@pytest.mark.parametrize("shape", ["dict", "list", "json", "wrapped_json"])
def test_excessive_nesting_is_a_contract_error(shape: str) -> None:
    raw: Any = LITERAL
    if shape in ("json", "wrapped_json"):
        raw = "[" * 1200 + json.dumps(raw) + "]" * 1200
        if shape == "wrapped_json":
            raw = {"metadata": raw}
    else:
        for _ in range(1200):
            raw = {"field": raw} if shape == "dict" else [raw]
    rejected(raw)
    with pytest.raises(ContractError) as failure:
        redact_value(raw)
    assert LITERAL not in str(failure.value)


def test_cycle_is_rejected_by_both_paths() -> None:
    raw: list[Any] = []
    raw.append(raw)
    rejected(raw)
    with pytest.raises(ContractError):
        redact_value(raw)


def test_depth_budget_applies_before_the_interpreter_recursion_limit() -> None:
    raw: Any = "ok"
    for _ in range(128):
        raw = [raw]
    assert_redacted(redact_value(raw))
    rejected([raw], "depth limit")
    with pytest.raises(ContractError, match="depth limit"):
        redact_value([raw])


def test_encoded_limits_reject_unchecked_evidence() -> None:
    nested = json.dumps({"db_password": "a"})
    for _ in range(4):
        nested = json.dumps(nested)
    rejected(nested, "depth limit")
    rejected(json.dumps({"log": "x" * 1_048_576}), "size limit")


def test_encoded_short_value_cannot_bypass_validation() -> None:
    raw = '\ufeff{"credential":"x","score":0.75}'
    rejected(raw, "credential_assignment")
    assert json.loads(redact_value(raw)) == {"credential": MASK, "score": 0.75}


def test_mismatched_end_cannot_expose_the_rest_of_a_key() -> None:
    raw = "-----BEGIN RSA PRIVATE KEY-----\n-----END PRIVATE KEY-----\n" + LITERAL
    assert redact_text(raw) == MASK
    rejected(raw, "private_key")
