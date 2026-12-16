"""Unit tests for shared timestamp helpers."""

import os
import time
from datetime import datetime, timezone

import pytest
from agent_sec_cli.utils.timestamp import (
    epoch_to_utc_iso,
    normalize_iso_to_utc_iso,
    ns_to_utc_iso,
    utc_iso_to_epoch,
)


def test_normalize_iso_to_utc_iso_converts_offset_timestamp() -> None:
    assert (
        normalize_iso_to_utc_iso("2026-05-20T12:00:00+08:00")
        == "2026-05-20T04:00:00+00:00"
    )


def test_normalize_iso_to_utc_iso_treats_naive_as_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is required to validate local timezone parsing")

    old_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    time.tzset()
    try:
        assert (
            normalize_iso_to_utc_iso("2026-05-20T12:00:00")
            == "2026-05-20T04:00:00+00:00"
        )
    finally:
        if old_tz is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", old_tz)
        time.tzset()


@pytest.mark.parametrize(
    "value",
    ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"],
)
def test_normalize_iso_to_utc_iso_rejects_unrepresentable_boundaries(
    value: str,
) -> None:
    # Offset shifts across the datetime range must surface as ValueError so
    # boundary callers answer with a client error rather than an internal one.
    with pytest.raises(ValueError, match="out of range"):
        normalize_iso_to_utc_iso(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0001-01-01T01:00:00+01:00", "0001-01-01T00:00:00+00:00"),
        ("9999-12-31T23:59:59+00:00", "9999-12-31T23:59:59+00:00"),
    ],
)
def test_normalize_iso_to_utc_iso_accepts_representable_neighbors(
    value: str, expected: str
) -> None:
    assert normalize_iso_to_utc_iso(value) == expected


def test_normalize_iso_to_utc_iso_rejects_naive_local_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is required to validate local timezone parsing")

    old_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    time.tzset()
    try:
        with pytest.raises(ValueError, match="out of range"):
            normalize_iso_to_utc_iso("0001-01-01T00:00:00")
    finally:
        if old_tz is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", old_tz)
        time.tzset()


def test_utc_iso_to_epoch_requires_utc_aware_input() -> None:
    epoch = datetime(2026, 5, 20, 4, 0, tzinfo=timezone.utc).timestamp()

    assert utc_iso_to_epoch("2026-05-20T04:00:00+00:00") == epoch
    with pytest.raises(ValueError, match="timezone information"):
        utc_iso_to_epoch("2026-05-20T12:00:00")
    with pytest.raises(ValueError, match="normalized to UTC"):
        utc_iso_to_epoch("2026-05-20T12:00:00+08:00")


def test_epoch_and_ns_helpers_emit_utc_iso() -> None:
    assert epoch_to_utc_iso(1_768_000_000.0).endswith("+00:00")
    assert ns_to_utc_iso(1_768_000_000_000_000_000).endswith("+00:00")


def test_ns_to_utc_iso_preserves_sub_second_precision() -> None:
    # Integer nanoseconds close to the next second must not round forward
    # through the float divide used previously.
    assert (
        ns_to_utc_iso(1_700_000_000_999_999_999) == "2023-11-14T22:13:20.999999+00:00"
    )
    assert (
        ns_to_utc_iso(1_699_999_999_999_999_999) == "2023-11-14T22:13:19.999999+00:00"
    )
    # Microsecond values must not drift by one through float rounding.
    assert (
        ns_to_utc_iso(1_700_000_000_123_456_789) == "2023-11-14T22:13:20.123456+00:00"
    )
    # Sub-microsecond nanoseconds are truncated, not rounded.
    assert ns_to_utc_iso(1_700_000_000_000_000_999) == "2023-11-14T22:13:20+00:00"


def test_ns_to_utc_iso_handles_negative_epoch_values() -> None:
    # Floor semantics keep sub-second nanoseconds on the correct second.
    assert ns_to_utc_iso(-1) == "1969-12-31T23:59:59.999999+00:00"
    assert ns_to_utc_iso(-1_000_000_000) == "1969-12-31T23:59:59+00:00"
    assert ns_to_utc_iso(-1_000_000_001) == "1969-12-31T23:59:58.999999+00:00"
