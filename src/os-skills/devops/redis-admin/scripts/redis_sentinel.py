"""Read a redis-cli -2 --json Sentinel listing or master address from stdin."""

import argparse
import json
import os
import sys
from typing import Dict, Sequence

LIMIT = 20
IDENTITY = ("name", "ip", "port", "flags")
DETAILS = (
    "config-epoch",
    "failover-state",
    "num-slaves",
    "num-other-sentinels",
    "quorum",
    "master-link-status",
    "master-link-down-time",
)
ALERTS = {"s_down", "o_down", "disconnected", "master_down", "failover_in_progress"}


def instance(fields: object) -> Dict[str, str]:
    # RESP2 represents each instance as alternating field names and values.
    if not isinstance(fields, list) or not all(isinstance(s, str) for s in fields):
        raise ValueError
    row = dict(zip(fields[::2], fields[1::2]))
    if len(row) * 2 != len(fields) or not all(row.get(key) for key in IDENTITY):
        raise ValueError
    return {key: row[key] for key in IDENTITY + DETAILS if key in row}


def load_reply(stream=None):
    """Parse one Sentinel reply from a binary or text stdin stream."""
    if stream is None:
        stream = sys.stdin
    try:
        if stream is None:
            raise OSError("stdin is unavailable")
        buffer = getattr(stream, "buffer", None)
        raw = buffer.read() if buffer is not None else stream.read()
    except (OSError, ValueError, AttributeError):
        raise ValueError("stdin is unreadable") from None
    if isinstance(raw, bytes):
        return json.loads(raw)
    if not isinstance(raw, str):
        raise ValueError("stdin is not text or bytes")
    # Text streams can still surface a UTF-8 BOM that binary stdin strips.
    return json.loads(raw.lstrip("\ufeff"))


def master_address(reply: object) -> str:
    # RESP2 encodes both the advertised host and port as bulk strings.
    if not isinstance(reply, list) or len(reply) != 2:
        raise ValueError
    host, port = reply
    if not isinstance(host, str) or not host or not host.isprintable() or " " in host:
        raise ValueError
    if not (
        isinstance(port, str)
        and 1 <= len(port) <= 5
        and all("0" <= digit <= "9" for digit in port)
        and 1 <= int(port) <= 65535
    ):
        raise ValueError
    return f"{host}\n{port}"


def _report_stdout_failure(error: OSError) -> int:
    """Report a failed stdout write and keep shutdown from raising again."""
    sys.stderr.write("error: cannot write Sentinel summary: %s\n" % error)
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


def _write_lines(lines: Sequence[str]) -> int:
    try:
        if sys.stdout is None:
            raise OSError("stdout is unavailable")
        for line in lines:
            print(line)
        sys.stdout.flush()
    except OSError as error:
        return _report_stdout_failure(error)
    return 0


def _run_cli(argv: Sequence[str] | None = None) -> int:
    """Run main() and report closed or failed stdout writes with status 1."""
    try:
        code = main(() if argv is None else argv)
    except OSError as error:
        return _report_stdout_failure(error)
    except SystemExit as error:
        if error.code not in (None, 0):
            raise
        code = 0
    if code != 0:
        return code
    if sys.stdout is None:
        return _report_stdout_failure(OSError("stdout is unavailable"))
    try:
        sys.stdout.flush()
    except OSError as error:
        return _report_stdout_failure(error)
    return code


def main(argv: Sequence[str] = ()) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--master-addr", action="store_true", help="read a master address reply"
    )
    args = parser.parse_args(argv)
    alerts, others = [], []
    try:
        reply = load_reply(sys.stdin)
        if args.master_addr:
            if reply is None:
                print("Sentinel reported an unknown master name", file=sys.stderr)
                return 1
            address = master_address(reply)
        elif not isinstance(reply, list):
            raise ValueError
        else:
            address = None
            # Check every row before displaying a bounded view of the reply.
            for fields in reply:
                row = instance(fields)
                flags = row["flags"].split(",")
                if ALERTS.intersection(flags) or row.get("master-link-status") == "err":
                    alerts.append(row)
                else:
                    others.append(row)
    except (ValueError, OSError, RecursionError):
        kind = "master address" if args.master_addr else "list"
        print(f"Expected a Sentinel {kind} from redis-cli -2 --json", file=sys.stderr)
        return 1

    if address is not None:
        return _write_lines([address])
    shown = (alerts + others)[:LIMIT]
    lines = [f"total={len(reply)} flagged={len(alerts)} omitted={len(reply) - len(shown)}"]
    lines.extend(json.dumps(row) for row in shown)
    return _write_lines(lines)


if __name__ == "__main__":
    sys.exit(_run_cli(sys.argv[1:]))
