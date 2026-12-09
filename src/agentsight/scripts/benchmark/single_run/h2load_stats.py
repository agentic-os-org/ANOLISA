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
        r"^[ \t]*requests:[ \t]+\d+ total,[ \t]+(?P<started>\d+) started,[ \t]+\d+ done,[ \t]+"
        r"(?P<succeeded>\d+) succeeded,[ \t]+\d+ failed,[ \t]+\d+ errored,[ \t]+"
        r"(?P<timeouts>\d+) timeout\b"
        r"(?:[ \t]*\r?\n[ \t]*status codes:[ \t]+(?P<received_2xx>\d+) 2xx,[ \t]+"
        r"(?P<received_3xx>\d+) 3xx,[ \t]+\d+ 4xx,[ \t]+\d+ 5xx\b)?",
        text,
        re.MULTILINE,
    )
    finished = re.search(r"finished in\s+\S+,\s+([0-9]+(?:\.[0-9]+)?) req/s", text)
    timing = re.search(r"(?m)^[ \t]*(time for request|request)[ \t]*:[ \t]*([^\r\n]*)", text)
    if requests:
        result["available"] = True
        started = int(requests["started"])
        succeeded = int(requests["succeeded"])
        result["requests"] = started
        result["timeouts"] = int(requests["timeouts"])
        if succeeded == 0:
            result["http_success"] = 0
        elif requests["received_2xx"] is not None and succeeded <= started:
            received_2xx = int(requests["received_2xx"])
            received_3xx = int(requests["received_3xx"])
            # Status classes are counted at headers. The succeeded total counts
            # completed 2xx and 3xx responses, so the class counts bound its split.
            lower = max(0, succeeded - received_3xx)
            upper = min(succeeded, received_2xx)
            if lower == upper:
                result["http_success"] = lower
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
