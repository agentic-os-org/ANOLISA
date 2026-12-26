"""Unit tests for V1 Alibaba Cloud credential alias detection."""

import json

import pytest
from agent_sec_cli.pii_checker.audit import build_audit_details
from agent_sec_cli.pii_checker.detectors.aliyun import ALIYUN_CREDENTIAL_ALIASES
from agent_sec_cli.pii_checker.scanner import PiiScanner, scan_text

_SYNTHETIC_VALUE = "qwertyFixtureAlphaValue"
_SYNTHETIC_KEY = "sk-abcdefghijklmnopqrstuvwxyzFixture"
_SYNTHETIC_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)

_EXPECTED_ALIAS_GROUPS = [
    (
        (
            "ALIBABA_CLOUD_ACCESS_KEY_ID",
            "ALIBABACLOUD_ACCESS_KEY_ID",
            "ALICLOUD_ACCESS_KEY_ID",
            "ALICLOUD_ACCESS_KEY",
            "OSS_ACCESS_KEY_ID",
            "ALIYUN_ACCESS_KEY_ID",
        ),
        "aliyun_access_key_id",
        "access_key_id",
        "warn",
        "qwer...[REDACTED]...alue",
    ),
    (
        (
            "ALIBABA_CLOUD_ACCESS_KEY_SECRET",
            "ALIBABACLOUD_ACCESS_KEY_SECRET",
            "ALICLOUD_ACCESS_KEY_SECRET",
            "ALICLOUD_SECRET_KEY",
            "OSS_ACCESS_KEY_SECRET",
            "ALIYUN_ACCESS_KEY_SECRET",
        ),
        "aliyun_access_key_secret",
        "access_key_secret",
        "deny",
        "[REDACTED_SECRET]",
    ),
    (
        (
            "ALIBABA_CLOUD_SECURITY_TOKEN",
            "ALIBABACLOUD_SECURITY_TOKEN",
            "ALICLOUD_SECURITY_TOKEN",
            "ALICLOUD_ACCESS_KEY_STS_TOKEN",
            "OSS_SESSION_TOKEN",
            "OSS_SECURITY_TOKEN",
            "ALIYUN_SECURITY_TOKEN",
        ),
        "generic_secret_field",
        "security_token",
        "deny",
        "[REDACTED_TOKEN]",
    ),
    (
        ("ALIBABA_CLOUD_BEARER_TOKEN",),
        "bearer_token",
        "bearer_token",
        "deny",
        "[REDACTED_TOKEN]",
    ),
    (
        ("DASHSCOPE_API_KEY",),
        "api_key",
        "model_studio_api_key",
        "deny",
        "[REDACTED_API_KEY]",
    ),
]

_ALL_ALIAS_CASES = [
    (name, finding_type, credential_kind, severity, mask)
    for names, finding_type, credential_kind, severity, mask in _EXPECTED_ALIAS_GROUPS
    for name in names
]


@pytest.fixture(autouse=True)
def _isolate_custom_rules_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))


def test_documented_alias_table_has_exact_21_entries():
    expected_names = {name for name, *_ in _ALL_ALIAS_CASES}
    assert len(expected_names) == 21
    assert set(ALIYUN_CREDENTIAL_ALIASES) == expected_names


@pytest.mark.parametrize(
    ("alias", "finding_type", "credential_kind", "severity", "mask"),
    _ALL_ALIAS_CASES,
    ids=[case[0] for case in _ALL_ALIAS_CASES],
)
def test_all_21_documented_aliases_have_exact_types_spans_and_masks(
    alias, finding_type, credential_kind, severity, mask
):
    for prefix, suffix in (
        (f"{alias}=", ""),
        (f'中文🙂 export {alias} \t= \t"', '"'),
        (f"export {alias}='", "'"),
    ):
        text = f"{prefix}{_SYNTHETIC_VALUE}{suffix}"
        result = scan_text(text, redact_output=True, raw_evidence=True)
        payload = result.to_dict()

        assert payload["verdict"] == severity, text
        assert payload["summary"]["total"] == 1, f"{text}: {payload['findings']}"
        finding = payload["findings"][0]
        assert finding["type"] == finding_type
        assert finding["category"] == "credential"
        assert finding["severity"] == severity
        assert finding["metadata"]["provider"] == "alibaba_cloud"
        assert finding["metadata"]["credential_kind"] == credential_kind
        assert finding["metadata"]["detector"] == "regex"
        assert finding["metadata"]["engine"] == "regex_v1"
        assert finding["raw_evidence"] == _SYNTHETIC_VALUE
        assert finding["evidence_redacted"] == mask
        assert finding["span"] == {
            "start": len(prefix),
            "end": len(prefix) + len(_SYNTHETIC_VALUE),
        }
        assert "full_mask" not in finding
        assert "full_mask" not in result.findings[0].model_dump()
        assert payload["redacted_text"] == f"{prefix}{mask}{suffix}"


def test_issue_13555_reproducer_aliases_are_denied():
    for alias, expected_type in (
        ("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "aliyun_access_key_secret"),
        ("DASHSCOPE_API_KEY", "api_key"),
        ("OSS_ACCESS_KEY_SECRET", "aliyun_access_key_secret"),
    ):
        result = scan_text(f"{alias}=aB3dE5gH7jK9mN1pQ3sT5vX7z")
        assert result.verdict == "deny"
        assert len(result.findings) == 1
        assert result.findings[0].type == expected_type


@pytest.mark.parametrize(
    "rhs",
    (
        "",
        "   ",
        '""',
        '"   "',
        "''",
        "your_access_key_secret",
        "YOUR-ACCESS-KEY-SECRET-HERE",
        '"your access key secret"',
        "$SYNTHETIC_SECRET",
        '"${SYNTHETIC_SECRET}"',
        "'<your_access_key_secret>'",
        "<your_access_key_secret>",
        "<not-a-placeholder>",
        "<spaced value>",
        "<" + "a" * 100 + ">",
        "<unclosed-angle",
        '"unclosed-quote',
        "placeholder",
        "changeme",
        "change_me",
        "replace-me",
        "example",
        "dummy",
        "test",
        "sample",
        'abc"def',
        "abc'def",
    ),
)
def test_placeholders_variable_refs_and_malformed_values_are_ignored(rhs):
    text = f"ALIBABA_CLOUD_ACCESS_KEY_SECRET={rhs}"
    result = scan_text(text)
    assert result.verdict == "pass", f"{text}: {result.findings}"
    assert result.findings == []


@pytest.mark.parametrize(
    "name",
    (
        "OTHER_ALIBABA_CLOUD_ACCESS_KEY_SECRET",
        "ALIBABA_CLOUD_ACCESS_KEY_SECRET_EXTRA",
        "alibaba_cloud_access_key_secret",
        "éALIBABA_CLOUD_ACCESS_KEY_SECRET",
        "中ALIBABA_CLOUD_ACCESS_KEY_SECRET",
        "$env:ALIBABA_CLOUD_ACCESS_KEY_SECRET",
        "cfg.ALIBABA_CLOUD_ACCESS_KEY_SECRET",
        "--ALIBABA_CLOUD_ACCESS_KEY_SECRET",
        "$ALIBABA_CLOUD_ACCESS_KEY_SECRET",
    ),
)
def test_non_matching_alias_names_and_boundaries_do_not_trigger(name):
    result = scan_text(f"{name}={_SYNTHETIC_VALUE}")
    assert result.verdict == "pass"
    assert all("provider" not in f.metadata for f in result.findings)


def test_colon_syntax_and_prose_do_not_false_positive():
    text = (
        "Set ALIBABA_CLOUD_ACCESS_KEY_SECRET: required in deployment docs.\n"
        "DASHSCOPE_API_KEY must be configured via secret manager."
    )
    result = scan_text(text)
    assert result.verdict == "pass"
    assert result.findings == []


@pytest.mark.parametrize(
    "value",
    (
        "has-test-example-inside-key",
        "$1234567890",
        "$",
        "${}",
        "a" * 100,
        "中文密钥值12345678",
    ),
)
def test_non_placeholder_values_are_still_detected(value):
    result = scan_text(f'DASHSCOPE_API_KEY="{value}"', redact_output=True)
    assert result.verdict == "deny"
    assert len(result.findings) == 1
    assert result.findings[0].type == "api_key"
    assert result.findings[0].evidence_redacted == "[REDACTED_API_KEY]"
    assert result.redacted_text == 'DASHSCOPE_API_KEY="[REDACTED_API_KEY]"'


def test_quoted_escapes_and_shell_delimiters_preserve_boundaries():
    double_escaped = r'ALIBABA_CLOUD_ACCESS_KEY_SECRET="abc\"def\\" && echo ok'
    res_double = scan_text(double_escaped, raw_evidence=True, redact_output=True)
    assert len(res_double.findings) == 1
    assert res_double.findings[0].raw_evidence == r"abc\"def\\"
    assert (
        res_double.redacted_text
        == 'ALIBABA_CLOUD_ACCESS_KEY_SECRET="[REDACTED_SECRET]" && echo ok'
    )

    single_backslash = r"ALIBABA_CLOUD_ACCESS_KEY_SECRET='abc\' ; echo ok"
    res_single = scan_text(single_backslash, raw_evidence=True, redact_output=True)
    assert len(res_single.findings) == 1
    assert res_single.findings[0].raw_evidence == "abc\\"
    assert (
        res_single.redacted_text
        == "ALIBABA_CLOUD_ACCESS_KEY_SECRET='[REDACTED_SECRET]' ; echo ok"
    )

    delimited = "ALICLOUD_SECRET_KEY=secretVal123;OSS_ACCESS_KEY_ID=shortID1"
    res_delim = scan_text(delimited, raw_evidence=True, redact_output=True)
    assert len(res_delim.findings) == 2
    assert res_delim.findings[0].raw_evidence == "secretVal123"
    assert res_delim.findings[1].raw_evidence == "shortID1"
    assert res_delim.findings[1].evidence_redacted == "[REDACTED]"
    assert (
        res_delim.redacted_text
        == "ALICLOUD_SECRET_KEY=[REDACTED_SECRET];OSS_ACCESS_KEY_ID=[REDACTED]"
    )


def test_dashscope_replaces_token_prefix_and_sts_retains_jwt_and_audit_metadata():
    text = f'DASHSCOPE_API_KEY="{_SYNTHETIC_KEY}"\nOSS_SESSION_TOKEN={_SYNTHETIC_JWT}'
    result = scan_text(text, redact_output=True, raw_evidence=True)
    payload = result.to_dict()

    assert payload["verdict"] == "deny"
    assert payload["summary"]["total"] == 3
    assert payload["redacted_text"] == (
        'DASHSCOPE_API_KEY="[REDACTED_API_KEY]"\nOSS_SESSION_TOKEN=[REDACTED_TOKEN]'
    )
    findings = payload["findings"]
    assert findings[0]["type"] == "api_key"
    assert findings[0]["metadata"]["provider"] == "alibaba_cloud"
    assert findings[0]["metadata"]["credential_kind"] == "model_studio_api_key"
    assert findings[0]["evidence_redacted"] == "[REDACTED_API_KEY]"

    assert findings[1]["type"] == "generic_secret_field"
    assert findings[1]["metadata"]["provider"] == "alibaba_cloud"
    assert findings[1]["metadata"]["credential_kind"] == "security_token"
    assert findings[1]["evidence_redacted"] == "[REDACTED_TOKEN]"

    assert findings[2]["type"] == "jwt"
    assert "...[REDACTED]..." in findings[2]["evidence_redacted"]

    audit = build_audit_details(payload, {"text": text, "source": "tool_output"})
    audited_findings = audit["result"]["findings"]
    assert audited_findings[0]["metadata"]["provider"] == "alibaba_cloud"
    assert audited_findings[0]["metadata"]["credential_kind"] == "model_studio_api_key"
    assert audited_findings[1]["metadata"]["provider"] == "alibaba_cloud"
    assert audited_findings[1]["metadata"]["credential_kind"] == "security_token"
    assert "provider" not in audited_findings[2]["metadata"]
    audit_json = json.dumps(audit)
    for forbidden in (_SYNTHETIC_KEY, _SYNTHETIC_JWT, "raw_evidence", "redacted_text"):
        assert forbidden not in audit_json


def test_shorter_token_prefix_does_not_duplicate_dashscope_assignment():
    text = f'DASHSCOPE_API_KEY="{_SYNTHETIC_KEY}-="'
    result = scan_text(text, redact_output=True, raw_evidence=True)

    assert result.summary["total"] == 1
    finding = result.findings[0]
    assert finding.type == "api_key"
    assert finding.metadata["provider"] == "alibaba_cloud"
    assert finding.span == (len('DASHSCOPE_API_KEY="'), len(text) - 1)
    assert result.redacted_text == 'DASHSCOPE_API_KEY="[REDACTED_API_KEY]"'


def test_sts_assignment_with_api_key_value_redacts_with_full_token_mask():
    text = f"OSS_SESSION_TOKEN={_SYNTHETIC_KEY}"
    result = scan_text(text, redact_output=True)

    assert result.verdict == "deny"
    assert {f.type for f in result.findings} == {"generic_secret_field", "api_key"}
    assert result.redacted_text == "OSS_SESSION_TOKEN=[REDACTED_TOKEN]"


def test_long_unclosed_quote_does_not_consume_next_line():
    text = f'OSS_SESSION_TOKEN="{"nonmatching" * 8192}\nOSS_SESSION_TOKEN={_SYNTHETIC_VALUE}'
    result = scan_text(text, redact_output=True)

    assert result.summary["total"] == 1
    assert result.findings[0].evidence_redacted == "[REDACTED_TOKEN]"
    assert result.redacted_text is not None
    assert result.redacted_text.endswith("OSS_SESSION_TOKEN=[REDACTED_TOKEN]")


def test_ltai_literal_inside_assignment_uses_assignment_semantics_while_bare_ltai_remains():
    text = (
        "bare1=LTAI4G4W1RA4JXz2QhogRtPs\n"
        "ALIBABA_CLOUD_ACCESS_KEY_ID=LTAI5tQnKxFixtureToken12\n"
        "ALIBABA_CLOUD_ACCESS_KEY_SECRET=LTAI6uRoLyFixtureToken34\n"
        "bare2=LTAI7vSpMzFixtureToken56"
    )
    result = PiiScanner().scan(text, redact_output=True, raw_evidence=True)

    assert result.summary["total"] == 4
    f0, f1, f2, f3 = result.findings

    assert f0.type == "aliyun_access_key_id"
    assert f0.severity == "deny"
    assert "provider" not in f0.metadata

    assert f1.type == "aliyun_access_key_id"
    assert f1.severity == "warn"
    assert f1.metadata["provider"] == "alibaba_cloud"
    assert f1.metadata["credential_kind"] == "access_key_id"
    assert f1.evidence_redacted == "LTAI...[REDACTED]...en12"

    assert f2.type == "aliyun_access_key_secret"
    assert f2.severity == "deny"
    assert f2.metadata["provider"] == "alibaba_cloud"
    assert f2.metadata["credential_kind"] == "access_key_secret"
    assert f2.evidence_redacted == "[REDACTED_SECRET]"

    assert f3.type == "aliyun_access_key_id"
    assert f3.severity == "deny"
    assert "provider" not in f3.metadata

    assert result.redacted_text == (
        "bare1=LTAI...[REDACTED]...RtPs\n"
        "ALIBABA_CLOUD_ACCESS_KEY_ID=LTAI...[REDACTED]...en12\n"
        "ALIBABA_CLOUD_ACCESS_KEY_SECRET=[REDACTED_SECRET]\n"
        "bare2=LTAI...[REDACTED]...en56"
    )


def test_access_key_id_assignment_with_ltai_alone_is_warn():
    result = scan_text(
        "ALIBABA_CLOUD_ACCESS_KEY_ID=LTAI4G4W1RA4JXz2QhogRtPs",
        redact_output=True,
    )
    assert result.verdict == "warn"
    assert result.summary["total"] == 1
    assert result.findings[0].type == "aliyun_access_key_id"
    assert result.findings[0].severity == "warn"
    assert result.findings[0].metadata["provider"] == "alibaba_cloud"
    assert (
        result.redacted_text == "ALIBABA_CLOUD_ACCESS_KEY_ID=LTAI...[REDACTED]...RtPs"
    )
