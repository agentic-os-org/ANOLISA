"""Summarize redis-cli -2 --json SENTINEL masters or replicas on stdin."""

import json
import sys
from typing import Dict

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


def main() -> int:
    alerts, others = [], []
    try:
        reply = json.load(sys.stdin.buffer)
        if not isinstance(reply, list):
            raise ValueError
        # Check every row before displaying a bounded view of the reply.
        for fields in reply:
            row = instance(fields)
            flags = row["flags"].split(",")
            if ALERTS.intersection(flags) or row.get("master-link-status") == "err":
                alerts.append(row)
            else:
                others.append(row)
    except (ValueError, OSError, RecursionError):
        print("Expected a Sentinel list from redis-cli -2 --json", file=sys.stderr)
        return 1

    shown = (alerts + others)[:LIMIT]
    print(f"total={len(reply)} flagged={len(alerts)} omitted={len(reply) - len(shown)}")
    for row in shown:
        print(json.dumps(row))
    return 0


if __name__ == "__main__":
    sys.exit(main())
