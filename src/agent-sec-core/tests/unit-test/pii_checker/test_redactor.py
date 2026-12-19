"""Unit tests for PII value redaction."""

from agent_sec_cli.pii_checker.redactor import _mask_middle


def test_short_secrets_are_fully_masked() -> None:
    # Keeping prefix+suffix (8) clear for a 9-12 char secret exposes most of
    # the value. Short secrets must be fully masked.
    for length in range(1, 17):
        value = "Ab3xK9zQ2mN5pR7tU"[:length]
        masked = _mask_middle(value)
        if length <= 16:
            assert masked == "[REDACTED]", f"len={length}: {masked}"
        else:
            assert value[:4] in masked and value[-4:] in masked


def test_long_secret_keeps_only_prefix_and_suffix() -> None:
    value = "Ab3xK9zQ2mN5pR7tUvWxYz"
    masked = _mask_middle(value)
    assert masked.startswith("Ab3x...")
    assert masked.endswith("...WxYz")
    assert "K9zQ2mN5pR7tUv" not in masked
