#!/usr/bin/env python3
"""Print the read-only inventory and ordered prune commands for docker-admin.

Docker CLI rejects `docker system prune --filter until=... --volumes` with
`ERROR: The "until" filter is not supported with "--volumes"` before pruning
anything. This planner keeps the time-bounded prune and the volume
prune in separate steps and never executes docker.
"""

import argparse
import calendar
import codecs
import os
import re
import sys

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
_DURATION_NUMBER = r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
DURATION_RE = re.compile(
    rf"^(?:{_DURATION_NUMBER}(?:ns|us|µs|μs|ms|s|m|h))+\Z"
)
DURATION_PART_RE = re.compile(
    rf"({_DURATION_NUMBER})(ns|us|µs|μs|ms|s|m|h)"
)
_HOUR_MINUTE = r"(?:[01]\d|2[0-3]):[0-5]\d"
TIMESTAMP_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})"
    rf"(?:T{_HOUR_MINUTE}(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-]{_HOUR_MINUTE})?)?\Z",
    re.ASCII,
)
UNIX_RE = re.compile(r"^([0-9]{9,})(?:\.[0-9]{1,9})?\Z")

INVENTORY_COMMANDS = [
    "docker system df",
    "bash -o pipefail -c 'docker system df -v | sed -n 1,80p'",
    "docker ps -a --format 'table {{.Names}}\\t{{.Status}}\\t{{.Image}}'",
    "bash -o pipefail -c 'docker image ls --format \"{{.Repository}}:{{.Tag}} {{.Size}}\" | sed -n 1,50p'",
]
_VOLUME_FORMAT = "'{{.Name}}\\t{{.Driver}}'"
VOLUME_INVENTORY = "docker volume ls --format " + _VOLUME_FORMAT
UNUSED_VOLUMES = "docker volume ls --filter dangling=true --format " + _VOLUME_FORMAT


def _volume_inventory_commands():
    """Return direct Docker queries for all volumes and dangling candidates."""
    return VOLUME_INVENTORY, UNUSED_VOLUMES


def _volume_review_notes():
    """Explain why volume output needs review before a destructive operation."""
    return (
        "# Volume output may be empty and still represents a successful query.",
        "# dangling=true identifies unreferenced candidates; a name is not a volume type.",
        "# Client API below 1.42 can also prune unused named volumes.",
        "# Check all container mounts. Removing stopped containers can release more volumes.",
        "# Stop if the API or affected volumes are unclear. Confirm the scope before pruning.",
    )


def _append_volume_inventory(inventory, volumes):
    """Append volume queries only when the plan includes volume pruning."""
    if volumes:
        inventory.append(
            "docker version --format 'client={{.Client.APIVersion}} server={{.Server.APIVersion}}'"
        )
        inventory.append(
            "docker ps -a --no-trunc --format '{{.Names}}\\t{{.Status}}\\t{{.Mounts}}'"
        )
        inventory.extend(_volume_inventory_commands())


def _append_volume_review(lines, volumes):
    """Add the review guidance immediately after the read-only inventory."""
    if volumes:
        lines.append("")
        lines.append("# Volume review")
        lines.extend(_volume_review_notes())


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


def _scan_duration_parts(value):
    """Return contiguous Go duration components with their decimal pieces."""
    parts = []
    position = 0
    while position < len(value):
        match = DURATION_PART_RE.match(value, position)
        if match is None:
            return ()
        number, unit = match.groups()
        whole, separator, fraction = number.partition(".")
        parts.append((whole, fraction if separator else "", unit))
        position = match.end()
    return tuple(parts)


def _duration_part_ns(whole_str, frac_str, unit):
    """Convert one Go duration component to truncated nanoseconds."""
    unit_ns = _DURATION_UNIT_NS[unit]
    whole_digits = whole_str.lstrip("0") or "0"
    if len(whole_digits) > 19:
        return None
    total_ns = int(whole_digits) * unit_ns
    if total_ns > _MAX_INT64:
        return None
    if frac_str:
        total_ns += _go_fractional_ns(frac_str, unit_ns)
    return total_ns if total_ns <= _MAX_INT64 else None

NETWORK_INVENTORY = (
    "docker network ls --filter type=custom "
    "--format 'table {{.ID}}\\t{{.Name}}\\t{{.Driver}}\\t{{.Scope}}'"
)
NETWORK_INSPECT_FORMAT = (
    "name={{.Name}} created={{.Created}} driver={{.Driver}} "
    "scope={{.Scope}} internal={{.Internal}} attachable={{.Attachable}} "
    "endpoints={{len .Containers}}"
)


def _network_inspect_command() -> str:
    """Return a read-only inspection loop for the custom networks just listed."""
    # Only a successful lookup by full ID can distinguish a removal from an
    # inspect error. Keep the failure status even if later inspections succeed.
    return (
        "(ids=$(docker network ls --filter type=custom --no-trunc --format '{{.ID}}') "
        "|| exit $?; inspect_rc=0; for network_id in $ids; do "
        "docker network inspect --format '"
        + NETWORK_INSPECT_FORMAT
        + "' \"$network_id\" || { rc=$?; "
        "present=$(docker network ls -q --filter \"id=$network_id\") || exit $?; "
        "if [ -n \"$present\" ]; then "
        "printf 'cannot inspect network %s\\n' \"$network_id\" >&2; inspect_rc=$rc; "
        "else printf 'network %s disappeared before inspection\\n' \"$network_id\" >&2; "
        "fi; }; done; exit \"$inspect_rc\")"
    )


def _network_inventory_commands():
    """Return commands that expose candidate networks and their endpoints."""
    return [NETWORK_INVENTORY, _network_inspect_command()]


def _network_review_notes(until=None):
    """Return the operator checks that make the network preflight actionable."""
    notes = [
        "# Review custom networks before the first prune step",
        "# Check each network's endpoint count, scope, driver, and attachment flags.",
        "# The list is a candidate inventory; do not assume every listed network is unused.",
        "# Stop before pruning if the network inventory command fails.",
    ]
    if until:
        notes.append(
            "# Compare each Created timestamp with the until cutoff before proceeding."
        )
    else:
        notes.append(
            "# Without an until cutoff, confirm the intended unused-network set manually."
        )
    notes.append(
        "# If a network disappears during inspect, refresh the list before pruning."
    )
    return notes


def _duration_fits_go_int64(value):
    """Return True when a Go duration string fits within signed int64 nanoseconds."""
    parts = _scan_duration_parts(value)
    if not parts:
        return False
    total_ns = 0
    for whole_str, frac_str, unit in parts:
        part_ns = _duration_part_ns(whole_str, frac_str, unit)
        if part_ns is None:
            return False
        total_ns += part_ns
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


def build_plan(until=None, all_images=False, volumes=False, build_cache=False):
    until = validate_until(until)
    # Buildx parses builder prune's "until" with Go's time.ParseDuration.
    if build_cache and until is not None and not DURATION_RE.fullmatch(until):
        raise ValueError(
            "--build-cache requires a duration such as 24h for --until"
        )
    inventory = list(INVENTORY_COMMANDS)
    inventory.extend(_network_inventory_commands())
    _append_volume_inventory(inventory, volumes)
    steps = []
    system = ["docker system prune"]
    if all_images:
        system.append("-a")
    split_volumes = bool((until or all_images) and volumes)
    if split_volumes:
        if until:
            system.extend(["--filter", "until=" + until])
        steps.append(" ".join(system))
        steps.append("docker volume prune")
    elif until:
        system.extend(["--filter", "until=" + until])
        steps.append(" ".join(system))
    elif volumes:
        system.append("--volumes")
        steps.append(" ".join(system))
    else:
        steps.append(" ".join(system))
    if build_cache:
        builder = ["docker builder prune"]
        if until:
            builder.extend(["--filter", "until=" + until])
        steps.append(" ".join(builder))
    return {
        "inventory": inventory,
        "steps": steps,
        "until": until,
        "volumes": volumes,
        "split_volumes": split_volumes,
        "network_review": _network_review_notes(until),
    }


def render_plan(plan):
    lines = ["# 1. Read-only inventory (show to the user before pruning)"]
    lines.extend(plan["inventory"])
    lines.extend(plan.get("network_review", _network_review_notes(plan.get("until"))))
    _append_volume_review(lines, plan["volumes"])
    lines.append("")
    lines.append("# 2. Prune one step at a time; re-check `docker system df` between steps")
    for index, command in enumerate(plan["steps"], 1):
        lines.append("# step %d" % index)
        if command == "docker volume prune":
            lines.append("# Volume prune has no time filter. Recheck unused volumes and confirm again.")
            lines.append(UNUSED_VOLUMES)
        lines.append(command)
        lines.append("docker system df")
    return "\n".join(lines)


class _PruneArgumentParser(argparse.ArgumentParser):
    """Fail with OSError instead of diverting --help to stderr when stdout is None."""

    def print_help(self, file=None):
        if file is None:
            if sys.stdout is None:
                raise OSError("stdout is unavailable")
            file = sys.stdout
        super().print_help(file)


def parse_args(argv):
    parser = _PruneArgumentParser(
        prog="docker_prune_plan.py",
        allow_abbrev=False,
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
        help="include volume pruning (API below 1.42 also prunes unused named volumes)",
    )
    parser.add_argument(
        "--build-cache",
        action="store_true",
        help="include a separate builder prune (only durations for --until)",
    )
    return parser.parse_args(argv)


def _report_stdout_failure(error):
    """Report a failed stdout write and keep shutdown from raising again."""
    sys.stderr.write("error: cannot write prune plan: %s\n" % error)
    # Python flushes sys.stdout at shutdown; point it at devnull so a closed
    # pipe cannot raise again and change the exit status. When fd 1 is already
    # closed, os.open() returns fd 1 itself, so keep it open as devnull.
    try:
        target = sys.stdout.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
        if devnull != target:
            try:
                os.dup2(devnull, target)
            finally:
                os.close(devnull)
    except (AttributeError, OSError, ValueError):
        pass
    return 1


def _run_cli(argv=None):
    """Run main() and report closed or failed stdout writes with status 1."""
    try:
        code = main(argv)
    except OSError as exc:
        return _report_stdout_failure(exc)
    except SystemExit as exc:
        if exc.code not in (None, 0):
            raise
        code = 0
    if code != 0:
        return code
    if sys.stdout is None:
        return _report_stdout_failure(OSError("stdout is unavailable"))
    try:
        sys.stdout.flush()
    except OSError as exc:
        return _report_stdout_failure(exc)
    return code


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
    text = render_plan(plan)
    # A lossy stream can silently turn 500µs into 500s. Go accepts "us"
    # for both microsecond spellings, so use it only at the output boundary.
    encoding = getattr(sys.stdout, "encoding", None)
    try:
        codec = codecs.lookup(encoding).name if encoding else None
    except LookupError:
        codec = None
    if codec not in ("utf-8", "utf-8-sig"):
        text = text.replace("µs", "us").replace("μs", "us")
    try:
        if sys.stdout is None:
            raise OSError("stdout is unavailable")
        print(text, flush=True)
    except OSError as error:
        return _report_stdout_failure(error)
    return 0


if __name__ == "__main__":
    sys.exit(_run_cli())
