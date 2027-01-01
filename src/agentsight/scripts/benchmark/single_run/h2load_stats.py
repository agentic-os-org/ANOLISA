"""Parse the stable summary fields emitted by h2load."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from benchmark_stats import stats


def duration_ms(value: str) -> float | None:
    """Convert an h2load duration token to milliseconds."""
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(us|ms|s)", value)
    if not match:
        return None
    unit_scale = {"us": 0.001, "ms": 1.0, "s": 1000.0}[match.group(2)]
    milliseconds = float(match.group(1)) * unit_scale
    return milliseconds if math.isfinite(milliseconds) else None


def _completed_2xx(requests: re.Match[str], started: int, succeeded: int) -> int | None:
    """Return the completed 2xx count only when the header counters determine it."""
    if succeeded == 0:
        return 0
    if requests["received_2xx"] is None:
        return None
    try:
        received_2xx, received_3xx, received_4xx, received_5xx = map(
            int, requests.group("received_2xx", "received_3xx", "received_4xx", "received_5xx")
        )
    except ValueError:
        return None
    if received_2xx + received_3xx + received_4xx + received_5xx > started:
        return None
    # Headers can precede a reset. Only completed 2xx and 3xx requests
    # contribute to succeeded, so the two bounds must agree.
    lower = max(0, succeeded - received_3xx)
    upper = min(succeeded, received_2xx)
    return lower if lower == upper else None


def summarize_h2load(path: Path | None) -> dict[str, Any]:
    """Parse h2load's request, throughput, timeout, and latency summary."""
    result: dict[str, Any] = {
        "available": False,
        "requests": 0,
        "http_success": None,
        "timeouts": 0,
        "throughput": None,
        "latency": stats([]),
        "latency_metric": "h2load_request_time",
        "latency_label": "h2load request time (ms)",
    }
    if path is None:
        return result
    try:
        if not path.is_file():
            return result
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result
    requests = re.search(
        r"^[ \t]*requests:[ \t]+(?P<total>\d+) total,[ \t]+(?P<started>\d+) started,[ \t]+"
        r"(?P<done>\d+) done,[ \t]+(?P<succeeded>\d+) succeeded,[ \t]+"
        r"(?P<failed>\d+) failed,[ \t]+(?P<errored>\d+) errored,[ \t]+(?P<timeouts>\d+) timeout\b"
        r"(?:[ \t]*\r?\n[ \t]*status codes:[ \t]+(?P<received_2xx>\d+) 2xx,[ \t]+"
        r"(?P<received_3xx>\d+) 3xx,[ \t]+(?P<received_4xx>\d+) 4xx,[ \t]+"
        r"(?P<received_5xx>\d+) 5xx\b)?",
        text,
        re.MULTILINE,
    )
    finished = re.search(r"finished in\s+\S+,\s+([0-9]+(?:\.[0-9]+)?) req/s", text)
    timing = re.search(r"(?m)^[ \t]*(time for request|request)[ \t]*:[ \t]*([^\r\n]*)", text)
    if requests:
        try:
            total, started, done, succeeded, failed, errored, timeouts = map(
                int,
                requests.group("total", "started", "done", "succeeded", "failed", "errored", "timeouts"),
            )
        except ValueError:
            # A damaged counter must not discard independent rate and latency rows.
            pass
        else:
            # Bound size_t before deriving a rate. The fixed-count runner
            # includes unissued requests in failed, so successes and failures
            # add up to the planned total even when fewer requests started.
            if (
                total.bit_length() <= 64
                and succeeded <= done <= started <= total
                and succeeded + failed == total
                and timeouts <= errored <= failed
                and succeeded + timeouts <= started
            ):
                result.update(
                    available=True,
                    requests=started,
                    http_success=_completed_2xx(requests, started, succeeded),
                    timeouts=timeouts,
                )
    if finished:
        throughput = float(finished.group(1))
        if math.isfinite(throughput):
            result["throughput"] = throughput
    if timing:
        # Newer h2load puts median/p95/p99 before mean; legacy output has no percentiles.
        fields = (
            ("min", "max", "avg")
            if timing.group(1) == "time for request"
            else ("min", "max", "p50", "p95", "p99", "avg")
        )
        columns = timing.group(2).split()
        # Require the trailing standard deviation too, without crossing into another row.
        if len(columns) >= len(fields) + 1:
            result["latency"].update(
                (field, duration_ms(value)) for field, value in zip(fields, columns)
            )
    return result
