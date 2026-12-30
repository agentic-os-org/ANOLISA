# SPDX-License-Identifier: Apache-2.0
"""Print the resource ID in an ECS CreateImage or CopySnapshot response."""

import re
import sys

from json_get import load_json

FIELDS = {"CreateImage": ("ImageId", "m"), "CopySnapshot": ("SnapshotId", "s")}


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in FIELDS:
        sys.exit("Usage: ecs_backup_id.py CreateImage|CopySnapshot")
    action = sys.argv[1]
    field, prefix = FIELDS[action]
    stream = getattr(sys.stdin, "buffer", None) or sys.stdin
    if stream is None:
        sys.exit(f"Cannot read the {action} response")
    try:
        response = load_json(stream)
    except (OSError, ValueError, RecursionError):
        sys.exit(f"Cannot parse the {action} response")
    value = response.get(field) if isinstance(response, dict) else None
    if not isinstance(value, str) or not re.fullmatch(
        rf"{prefix}-[A-Za-z0-9][A-Za-z0-9_-]*", value
    ):
        sys.exit(f"Missing or invalid {field} in the {action} response")
    print(value)


if __name__ == "__main__":
    main()
