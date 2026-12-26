#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Read a dotted JSON field from stdin without eval."""

import json
import sys


def load_json(stream):
    try:
        return json.load(stream)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc


def get_path(data, path):
    if not path or path == ".":
        raise ValueError("path must name at least one field")
    current = data
    for key in path.lstrip(".").split("."):
        if not key:
            raise ValueError(f"empty path segment in {path!r}")
        if not isinstance(current, dict):
            raise ValueError(f"cannot read {key!r} from non-object value")
        if key not in current:
            raise ValueError(f"missing field {key!r}")
        current = current[key]
    return current


def format_value(value):
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def main(argv):
    if len(argv) == 2 and argv[1] in ("-h", "--help"):
        print("Usage: json_get.py <dotted.path>  (reads JSON from stdin)")
        return 0
    if len(argv) != 2:
        print("Usage: json_get.py <dotted.path>  (reads JSON from stdin)", file=sys.stderr)
        return 2
    try:
        data = load_json(sys.stdin)
        value = get_path(data, argv[1])
    except ValueError as exc:
        print(f"json_get: {exc}", file=sys.stderr)
        return 1
    print(format_value(value))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
