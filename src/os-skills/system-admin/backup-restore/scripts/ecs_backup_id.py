# SPDX-License-Identifier: Apache-2.0
"""Print the resource ID in an ECS CreateImage or CopySnapshot response."""

import io
import os
import re
import sys

from json_get import load_json

FIELDS = {"CreateImage": ("ImageId", "m"), "CopySnapshot": ("SnapshotId", "s")}


def read_response(stream=None):
    """Read the raw JSON payload from a binary or text stdin stream."""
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
        return raw
    if not isinstance(raw, str):
        raise ValueError("stdin is not text or bytes")
    # Text streams can still surface a UTF-8 BOM that binary stdin strips.
    return raw.lstrip("\ufeff")


def emit(value: str) -> None:
    """Print the ID, exiting 1 if stdout is unavailable or a broken pipe."""
    if sys.stdout is None:
        sys.exit("Cannot write the ID to stdout")
    try:
        # Shell command substitution captures any BOM added by a text codec.
        buffer = getattr(sys.stdout, "buffer", None)
        if buffer is None:
            print(value, flush=True)
        else:
            buffer.write((value + "\n").encode("ascii"))
            buffer.flush()
    except OSError:
        # Python flushes sys.stdout at shutdown; point it at devnull so a
        # closed pipe cannot raise again and change the exit status.
        try:
            target = sys.stdout.fileno()
            devnull = os.open(os.devnull, os.O_WRONLY)
            # If fd 1 was already closed, devnull reuses it; keep it open.
            if devnull != target:
                try:
                    os.dup2(devnull, target)
                finally:
                    os.close(devnull)
        except (AttributeError, OSError, ValueError):
            pass
        sys.exit("Cannot write the ID to stdout")

def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in FIELDS:
        sys.exit("Usage: ecs_backup_id.py CreateImage|CopySnapshot")
    action = sys.argv[1]
    field, prefix = FIELDS[action]
    try:
        raw = read_response(sys.stdin)
    except ValueError:
        sys.exit(f"Cannot read the {action} response")
    payload = io.BytesIO(raw) if isinstance(raw, bytes) else io.StringIO(raw)
    try:
        response = load_json(payload)
    except (OSError, ValueError, RecursionError):
        sys.exit(f"Cannot parse the {action} response")
    value = response.get(field) if isinstance(response, dict) else None
    if not isinstance(value, str) or not re.fullmatch(
        rf"{prefix}-[A-Za-z0-9][A-Za-z0-9_-]*", value
    ):
        sys.exit(f"Missing or invalid {field} in the {action} response")
    emit(value)


if __name__ == "__main__":
    main()
