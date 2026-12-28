# SPDX-License-Identifier: Apache-2.0
"""Read the snapshot ID from one ECS CreateSnapshot response on stdin."""

import json
import re
import sys


def unique_fields(pairs: list) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key")
    return fields


def reject_constant(token: str) -> None:
    raise ValueError(f"non-standard JSON number {token}")


def main() -> None:
    try:
        response = json.load(
            sys.stdin, object_pairs_hook=unique_fields, parse_constant=reject_constant
        )
    except (ValueError, RecursionError):
        sys.exit("Cannot read an unambiguous CreateSnapshot response")

    snapshot_id = response.get("SnapshotId") if isinstance(response, dict) else None
    if not isinstance(snapshot_id, str) or not re.fullmatch(
        r"s-[A-Za-z0-9][A-Za-z0-9_-]*", snapshot_id
    ):
        sys.exit("Missing or invalid SnapshotId in CreateSnapshot response")
    print(snapshot_id)


if __name__ == "__main__":
    main()
