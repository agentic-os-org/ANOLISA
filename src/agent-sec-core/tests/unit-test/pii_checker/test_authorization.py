"""Regression tests for HTTP credentials in the V1 PII scanner."""

from agent_sec_cli.pii_checker import PiiScanner
from agent_sec_cli.pii_checker.detectors import RegexPiiDetector


def test_authorization_credentials_are_masked_without_the_scheme() -> None:
    scanner = PiiScanner(detectors=[RegexPiiDetector()])
    for prefix, value in (
        ("Authorization: Basic ", "dXNlcjpwYXNz"),
        ("Authorization: Basic ", "dXNlcjpwYXNzd29yZA=="),
        ("Authorization: Basic ", "dXNlcjpwYXNzd29yZA"),
        ("proxy-AUTHORIZATION \t:\t bAsIc  \t", "dTpw"),
        ("Authorization: Negotiate ", "YIIF+wAB/Ag="),
        ("Proxy-Authorization: NEGOTIATE ", "YWJjZGVmZ2g="),
        ("Authorization: Digest ", 'username="a, b", realm="local", response="abc123"'),
        ("Proxy-Authorization: dIGEst\t", 'username = "a\\"b", qop=auth, nc=00000001'),
    ):
        suffix = "\r\nHost: internal"
        text = prefix + value + suffix
        result = scanner.scan(text, redact_output=True)
        assert result.verdict == "deny"
        (finding,) = result.findings
        assert finding.type == "bearer_token"
        assert finding.category == "credential"
        assert finding.span == (len(prefix), len(prefix) + len(value))
        assert finding.metadata["context"] == prefix.split()[-1].lower()
        assert value not in str(result.to_dict())
        assert result.redacted_text == prefix + finding.evidence_redacted + suffix


def test_authorization_needs_a_header_and_same_line_credentials() -> None:
    scanner = PiiScanner(detectors=[RegexPiiDetector()])
    for text in (
        "Basic dXNlcjpwYXNz or Negotiate YIIF+wAB/Ag=",
        'Digest username="reader", response="abcdef"',
        "X-Authorization: Basic dXNlcjpwYXNz",
        "Not-Proxy-Authorization: Basic dXNlcjpwYXNz",
        "Authorization: Basic",
        "Authorization: Basic \r\ndXNlcjpwYXNz",
        "Authorization:\nNegotiate YWJjZGVmZ2g=",
        "Authorization: Digest authentication",
        "Authorization: Negotiate with the proxy",
        "Authorization: Basic auth",
        "Authorization: Basic authentication is optional",
        "Authorization: Basic a",
        "Authorization: Bearer short",
    ):
        assert scanner.scan(text).verdict == "pass", text


def test_authorization_keeps_bearer_boundaries_and_inline_quotes() -> None:
    text = "Bearer abcdefghijklmnop\ncurl -H 'Authorization: Basic dTpw' -v"
    result = PiiScanner(detectors=[RegexPiiDetector()]).scan(
        text, raw_evidence=True, redact_output=True
    )
    assert [f.raw_evidence for f in result.findings] == ["abcdefghijklmnop", "dTpw"]
    assert result.findings[0].metadata["context"] == "bearer"
    assert result.redacted_text == (
        "Bearer abcd...[REDACTED]...mnop\ncurl -H 'Authorization: Basic [REDACTED]' -v"
    )


def test_long_incomplete_digest_preserves_next_header() -> None:
    text = 'Authorization: Digest username="' + "a" * 50_000
    text += "\nAuthorization: Basic dTpw"
    result = PiiScanner(detectors=[RegexPiiDetector()]).scan(text)
    assert result.findings[-1].span == (len(text) - 4, len(text))
