"""Corrupt readings must not suppress spikes or poison report counters."""

from __future__ import annotations

import math
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "single_run"))

import benchmark_stats as stats
from render_report import counter_delta


@pytest.mark.parametrize("flag", [False, True])
def test_flags_are_not_numeric_samples(flag: bool) -> None:
    assert not stats._is_finite(flag)
    assert stats.percentile([flag, 10], 0) == 10
    assert stats.stats([flag, 10]) == stats.stats([10])
    assert stats.linear_slope([(0, flag), (1, 10)]) is None
    assert stats.linear_slope([(flag, 3), (2, 10)]) is None


@pytest.mark.parametrize(
    "window",
    [
        True,
        False,
        None,
        "1",
        Decimal(1),
        -0.5,
        math.nan,
        math.inf,
        -math.inf,
        10**1000,
    ],
)
def test_invalid_window_rejected_even_without_samples(window: Any) -> None:
    with pytest.raises(ValueError, match="window_seconds"):
        stats.rolling_max_increase([], window)


@pytest.mark.parametrize("bad", [True, False, math.nan, math.inf, -math.inf, 10**1000])
def test_corrupt_rolling_values_are_omitted(bad: float) -> None:
    assert stats.rolling_max_increase([(0, bad), (1, 10), (2, 30)]) == 20
    assert stats.rolling_max_increase([(0, 10), (1, bad)]) is None
    samples = [(0, 10), (100, bad), (310, 100), (350, 300)]
    assert stats.rolling_max_increase(samples, 300) == 200


@pytest.mark.parametrize("bad", [True, False, math.nan, math.inf, -math.inf, 10**1000])
def test_corrupt_timestamps_cannot_seed_a_trough(bad: float) -> None:
    assert stats.rolling_max_increase([(bad, 0), (1, 10), (2, 13)]) == 3
    assert stats.rolling_max_increase([(bad, 0), (2, 13)]) is None


def test_rolling_preserves_tie_order_and_does_not_reorder_input() -> None:
    samples = [(7, 1), (4, 100), (4, 2), (4, 8)]
    assert stats.rolling_max_increase(samples, 0) == 6
    assert samples == [(7, 1), (4, 100), (4, 2), (4, 8)]
    assert stats.rolling_max_increase([(100, 10), (50, 200)]) == 0
    assert stats.rolling_max_increase([(1, 20), (2, 24), (0, 3)], 1) == 17


def test_inclusive_rolling_window_evicts_older_values() -> None:
    assert stats.rolling_max_increase([(0, 0), (1, 5), (2, 12)], 1) == 7


def test_overflowing_difference_preserves_finite_peak() -> None:
    samples = [(0, 2), (1, 7), (10, -1e308), (11, 1e308)]
    assert stats.rolling_max_increase(samples, 1) == 5


def test_comparable_samples_need_no_float_conversion() -> None:
    class Reading:
        comparisons = 0

        def __init__(self, value: int) -> None:
            self.value = value

        def __lt__(self, other: Reading) -> bool:
            Reading.comparisons += 1
            return self.value < other.value

        def __sub__(self, other: Reading) -> int:
            return self.value - other.value

    samples = [(i, Reading(i)) for i in range(500)]
    assert stats.rolling_max_increase(samples, 200) == 200
    assert Reading.comparisons <= 3 * len(samples)


@pytest.mark.parametrize(
    "bad", [True, False, math.nan, math.inf, -math.inf, -5, 10**1000]
)
def test_bad_counter_samples_do_not_start_epochs(bad: float) -> None:
    values = [bad, 10, bad, 15, bad]
    assert stats.counter_increase(iter(values)) == 5
    assert counter_delta(values) == 5
    assert counter_delta([bad, bad]) == 0


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([100, 20, 35], 35),
        ([0, -10], 0),
        ([10, -5, 20], 10),
        ([10, 0, 3], 3),
        ([10, 10, 12.5], 2.5),
        ([1, 3, 2, 5, 1, 2], 9),
    ],
)
def test_counter_epoch_semantics(values: list[float], expected: float) -> None:
    assert stats.counter_increase(iter(values)) == expected


def test_counter_total_stays_finite_and_convertible_after_overflow() -> None:
    values = [0.0, 1e308, 0.0, 1e308]
    assert stats.counter_increase(values) == sys.float_info.max
    assert counter_delta(values) == int(sys.float_info.max)
