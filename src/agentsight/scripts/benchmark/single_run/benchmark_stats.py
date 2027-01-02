"""Shared finite-number, percentile, and trend calculations for benchmark reports."""

from __future__ import annotations

import math
import sys
from collections import deque
from collections.abc import Iterable
from itertools import pairwise
from statistics import fmean
from typing import Any


def _is_finite(value: Any) -> bool:
    """Return True for non-boolean numbers convertible to a finite float."""
    if isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except (TypeError, OverflowError):
        return False


def _finite_values(values: list[float]) -> list[float]:
    """Keep finite numeric samples in their original order."""
    return [value for value in values if _is_finite(value)]


def _finite_mean(values: list[float]) -> float | None:
    """Return a finite arithmetic mean, or None when summation overflows."""
    try:
        mean = fmean(values)
    except OverflowError:
        return None
    return mean if math.isfinite(mean) else None


def _validate_fraction(fraction: float) -> float:
    """Validate that a percentile fraction is finite and within [0, 1]."""
    if not _is_finite(fraction):
        raise ValueError(
            f"percentile fraction must be finite and in [0, 1]: {fraction!r}"
        )
    value = float(fraction)
    if not 0.0 <= value <= 1.0:
        raise ValueError(
            f"percentile fraction must be finite and in [0, 1]: {fraction!r}"
        )
    return value


def numeric(value: Any) -> float | None:
    """Convert a finite number to float, ignoring malformed values."""
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def counter_increase(values: Iterable[float]) -> float:
    """Count increases after the first sample, including new counter epochs."""
    total = 0.0
    readings = (value for value in values if _is_finite(value) and value >= 0)
    for previous, current in pairwise(readings):
        # A smaller value starts a new epoch whose observed count is included.
        total += current if current < previous else current - previous
        if not math.isfinite(total):
            # The total can only grow. Keep it convertible to an integer.
            return sys.float_info.max
    return total


def percentile(values: list[float], fraction: float = 0.95) -> float | None:
    """Return the nearest-rank percentile, or None when no samples exist."""
    validated = _validate_fraction(fraction)
    finite = _finite_values(values)
    if not finite:
        return None
    ordered = sorted(finite)
    return _percentile_from_sorted(ordered, validated)


def _percentile_from_sorted(ordered: list[float], fraction: float) -> float | None:
    """Select a nearest rank from an already ordered snapshot."""
    validated = _validate_fraction(fraction)
    if not ordered:
        return None
    index = max(0, math.ceil(len(ordered) * validated) - 1)
    return ordered[index]


def stats(values: list[float]) -> dict[str, float | None]:
    """Calculate the values most useful when scanning a report."""
    finite = _finite_values(values)
    ordered = sorted(finite)
    return {
        "first": finite[0] if finite else None,
        "last": finite[-1] if finite else None,
        "min": ordered[0] if ordered else None,
        "avg": _finite_mean(finite) if finite else None,
        "p50": _percentile_from_sorted(ordered, 0.50),
        "p95": _percentile_from_sorted(ordered, 0.95),
        "p99": _percentile_from_sorted(ordered, 0.99),
        "max": ordered[-1] if ordered else None,
    }


def linear_slope(samples: list[tuple[float, float]]) -> float | None:
    """Return a least-squares slope per hour for timestamped samples."""
    finite = [
        (timestamp, value)
        for timestamp, value in samples
        if _is_finite(timestamp) and _is_finite(value)
    ]
    if len(finite) < 2:
        return None
    origin = finite[0][0]
    xs = [timestamp - origin for timestamp, _ in finite]
    ys = [value for _, value in finite]
    if not all(_is_finite(value) for value in xs):
        return None
    try:
        mean_x = fmean(xs)
        mean_y = fmean(ys)
        denominator = sum((value - mean_x) ** 2 for value in xs)
        if not math.isfinite(denominator) or denominator <= 0:
            return None
        numerator = sum(
            (x_value - mean_x) * (y_value - mean_y)
            for x_value, y_value in zip(xs, ys, strict=True)
        )
    except OverflowError:
        return None
    slope = (numerator / denominator) * 3600
    return slope if math.isfinite(slope) else None


def rolling_max_increase(
    samples: list[tuple[float, float]], window_seconds: float = 300
) -> float | None:
    """Return the largest increase between samples at most one window apart."""
    if (
        not isinstance(window_seconds, (int, float))
        or not _is_finite(window_seconds)
        or window_seconds < 0
    ):
        raise ValueError("window_seconds must be finite and non-negative")

    ordered = True
    valid = []
    for timestamp, value in samples:
        if not _is_finite(timestamp):
            continue
        # Comparable readings can support subtraction without float conversion.
        if isinstance(value, (int, float)) and not _is_finite(value):
            continue
        if valid and timestamp < valid[-1][0]:
            ordered = False
        valid.append((timestamp, value))
    if len(valid) < 2:
        return None
    if not ordered:
        valid.sort(key=lambda item: item[0])

    largest = 0.0
    minimums: deque[tuple[float, float]] = deque()
    for timestamp, value in valid:
        while minimums and timestamp - minimums[0][0] > window_seconds:
            minimums.popleft()
        while minimums and value < minimums[-1][1]:
            minimums.pop()
        minimums.append((timestamp, value))
        increase = value - minimums[0][1]
        if _is_finite(increase):
            largest = max(largest, increase)
    return largest
