#!/usr/bin/env python3
"""Print the read-only inventory and ordered prune commands for docker-admin.

Docker CLI rejects `docker system prune --filter until=... --volumes` with
`ERROR: The "until" filter is not supported with "--volumes"` before pruning
anything. This planner keeps the time-bounded prune and the anonymous-volume
prune in separate steps and never executes docker.
"""

import argparse
import calendar
import codecs
import re
import sys
from typing import List, TextIO

_MAX_INT64 = 2**63 - 1
_DURATION_UNIT_NS = {
    "ns": 1,
    "us": 1_000,
    "µs": 1_000,
    "μs": 1_000,
    "ms": 1_000_000,
    "s": 1_000_000_000,
    "m": 60 * 1_000_000_000,
    "h": 3600 * 1_000_000_000,
}
DURATION_RE = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)?(?:ns|us|µs|μs|ms|s|m|h))+\Z")
DURATION_PART_RE = re.compile(r"([0-9]+)(?:\.([0-9]+))?(ns|us|µs|μs|ms|s|m|h)")
_HOUR_MINUTE = r"(?:[01]\d|2[0-3]):[0-5]\d"
TIMESTAMP_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})"
    rf"(?:T{_HOUR_MINUTE}(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-]{_HOUR_MINUTE})?)?\Z",
    re.ASCII,
)
UNIX_RE = re.compile(r"^([0-9]{9,})(?:\.[0-9]{1,9})?\Z")

INVENTORY_COMMANDS = [
    "docker system df",
    "docker system df -v | head -80",
    "docker ps -a --format 'table {{.Names}}\\t{{.Status}}\\t{{.Image}}'",
    "docker image ls --format '{{.Repository}}:{{.Tag}} {{.Size}}' | head -50",
]
VOLUME_INVENTORY = "docker volume ls --format '{{.Name}}' | grep -E '^[0-9a-f]{64}$'"


def _go_fractional_ns(frac_str, unit_ns):
    """Match Go time.ParseDuration's float64 fractional-nanosecond truncation."""
    x = 0
    scale = 1.0
    overflow = False
    for digit in frac_str:
        if overflow:
            continue
        if x > ((1 << 63) - 1) // 10:
            overflow = True
            continue
        y = x * 10 + (ord(digit) - 48)
        if y > 1 << 63:
            overflow = True
            continue
        x = y
        scale *= 10.0
    return int(float(x) * (float(unit_ns) / scale))


def _duration_fits_go_int64(value):
    """Return True when a Go duration string fits within signed int64 nanoseconds."""
    total_ns = 0
    for whole_str, frac_str, unit in DURATION_PART_RE.findall(value):
        unit_ns = _DURATION_UNIT_NS[unit]
        whole_digits = whole_str.lstrip("0") or "0"
        if len(whole_digits) > 19:
            return False
        total_ns += int(whole_digits) * unit_ns
        if total_ns > _MAX_INT64:
            return False
        if frac_str:
            total_ns += _go_fractional_ns(frac_str, unit_ns)
            if total_ns > _MAX_INT64:
                return False
    return True


def validate_until(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError("--until requires a non-empty duration or timestamp")
    if DURATION_RE.match(value):
        if _duration_fits_go_int64(value):
            return value
    unix = UNIX_RE.match(value)
    if unix:
        # Docker parses seconds as int64. Bound the conversion and leave the
        # fractional part untouched so nanoseconds survive plan rendering.
        seconds = unix.group(1).lstrip("0") or "0"
        if len(seconds) <= 19 and int(seconds) <= _MAX_INT64:
            return value
    stamp = TIMESTAMP_RE.match(value)
    if stamp:
        # Validate the calendar date without converting the daemon's local
        # time or losing nanosecond precision in the printed filter.
        year, month, day = map(int, stamp.groups())
        if 1 <= month <= 12 and 1 <= day <= calendar.monthrange(year, month)[1]:
            return value
    raise ValueError(
        "--until must be a Docker duration (for example 24h or 30m), "
        "an RFC3339 timestamp, or a Unix timestamp; got %r" % (value,)
    )


def _until_filter(until: str, *, ascii_units: bool = False) -> str:
    """Format a validated cutoff without rounding or reformatting its digits."""
    if ascii_units:
        # Only durations admit non-ASCII characters. Both the micro sign
        # (U+00B5) and Greek mu (U+03BC) denote the same unit as ASCII us.
        until = until.replace("µs", "us").replace("μs", "us")
    return "--filter until=" + until


def build_plan(until=None, all_images=False, volumes=False, build_cache=False):
    until = validate_until(until)
    inventory = list(INVENTORY_COMMANDS)
    if volumes:
        inventory.append(VOLUME_INVENTORY)
    steps = []
    system = ["docker system prune"]
    if all_images:
        system.append("-a")
    if until:
        system.append(_until_filter(until))
    elif volumes:
        system.append("--volumes")
    steps.append(" ".join(system))
    if until and volumes:
        steps.append("docker volume prune")
    if build_cache:
        builder = ["docker builder prune"]
        if until:
            builder.append(_until_filter(until))
        steps.append(" ".join(builder))
    return {
        "inventory": inventory,
        "steps": steps,
        "until": until,
        "volumes": volumes,
        "split_volumes": bool(until and volumes),
    }


def _needs_ascii_units(stream: TextIO) -> bool:
    """Choose portable units before a lossy encoder can turn 500µs into 500s."""
    encoding = getattr(stream, "encoding", None)
    if not encoding:
        return True
    try:
        return codecs.lookup(encoding).name != "utf-8"
    except LookupError:
        return True


def _render_steps(plan: dict, *, ascii_units: bool) -> List[str]:
    """Keep the original commands available for later UTF-8 rendering."""
    steps = plan["steps"]
    until = plan.get("until")
    if not ascii_units or not until or all(ord(ch) < 128 for ch in until):
        return steps

    original = _until_filter(until)
    portable = _until_filter(until, ascii_units=True)
    return [step.replace(original, portable) for step in steps]


def render_plan(plan: dict, *, ascii_units: bool = False) -> str:
    lines = ["# 1. Read-only inventory (show to the user before pruning)"]
    lines.extend(plan["inventory"])
    lines.append("")
    lines.append("# 2. Prune one step at a time; re-check `docker system df` between steps")
    steps = _render_steps(plan, ascii_units=ascii_units)
    for index, command in enumerate(steps, 1):
        lines.append("# step %d" % index)
        lines.append(command)
        lines.append("docker system df")
    if plan["split_volumes"]:
        lines.append("")
        lines.append("# `docker volume prune` has no time filter: it prunes every unused")
        lines.append("# anonymous volume, so confirm the inventory before running it.")
    return "\n".join(lines)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="docker_prune_plan.py",
        description=(
            "Print the read-only inventory and ordered docker prune commands. "
            "Docker rejects `--filter until` with `--volumes`, so the plan "
            "keeps them in separate steps. Nothing is executed."
        ),
    )
    parser.add_argument(
        "--until",
        metavar="DURATION",
        help="duration such as 24h or 30m, RFC3339 time, or Unix seconds[.nanoseconds]",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        dest="all_images",
        help="prune all unused images, not just dangling ones",
    )
    parser.add_argument(
        "--volumes",
        action="store_true",
        help="include anonymous volume pruning",
    )
    parser.add_argument(
        "--build-cache",
        action="store_true",
        help="include a separate builder cache prune",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        plan = build_plan(
            until=args.until,
            all_images=args.all_images,
            volumes=args.volumes,
            build_cache=args.build_cache,
        )
    except ValueError as error:
        sys.stderr.write("error: %s\n" % error)
        return 2
    print(render_plan(plan, ascii_units=_needs_ascii_units(sys.stdout)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
