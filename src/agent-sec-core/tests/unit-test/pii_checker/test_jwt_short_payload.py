"""Regression tests for short JWT payload segments in the V1 PII scanner."""

import base64

import pytest
from agent_sec_cli.pii_checker.scanner import PiiScanner
from agent_sec_cli.pii_checker.validators import validate_jwt


@pytest.fixture(autouse=True)
def _isolate_custom_rules_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))


def _token(payload: bytes) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode("ascii").rstrip("=")
    body = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{header}.{body}.A1b2C3d4E5f6G7h8I9j0"


def test_jwt_with_three_character_payload_is_detected():
    token = _token(b"{}")
    assert token.split(".")[1] == "e30"
    result = PiiScanner().scan(token).to_dict()

    assert result["verdict"] != "pass"
    assert "jwt" in {finding["type"] for finding in result["findings"]}


def test_jwt_with_two_character_payload_is_not_detected():
    token = _token(b"{")
    assert len(token.split(".")[1]) == 2
    result = PiiScanner().scan(token).to_dict()

    assert "jwt" not in {finding["type"] for finding in result["findings"]}


def test_short_payload_still_requires_json_objects():
    assert validate_jwt(_token(b"{}"))
    assert not validate_jwt(_token(b"[]"))
