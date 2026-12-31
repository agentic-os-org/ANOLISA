#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Read the snapshot ID from one ECS CreateSnapshot response on stdin."""

import argparse
import json
import os
import re
import sys

SNAPSHOT_ID_PATTERN = re.compile(r"s-[A-Za-z0-9][A-Za-z0-9_-]*")


def unique_fields(pairs: list) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key")
    return fields


def reject_constant(token: str) -> None:
    raise ValueError(f"non-standard JSON number {token}")


def decode_response(raw: bytes) -> str:
    # Accept a UTF-8 BOM the way other JSON helpers in the repository do.
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("response is not valid UTF-8") from exc


def read_response(stream=None) -> str:
    if stream is None:
        stream = sys.stdin
    try:
        if stream is None:
            raise OSError("stdin is unavailable")
        buffer = getattr(stream, "buffer", None)
        raw = buffer.read() if buffer is not None else stream.read()
    except (OSError, ValueError):
        raise ValueError("Cannot read an unambiguous CreateSnapshot response") from None
    if isinstance(raw, bytes):
        return decode_response(raw)
    return raw.lstrip("\ufeff")


def parse_response(text: str):
    return json.loads(
        text,
        object_pairs_hook=unique_fields,
        parse_constant=reject_constant,
    )


def extract_snapshot_id(response) -> str:
    snapshot_id = response.get("SnapshotId") if isinstance(response, dict) else None
    if (
        not isinstance(snapshot_id, str)
        or SNAPSHOT_ID_PATTERN.fullmatch(snapshot_id) is None
    ):
        raise ValueError("Missing or invalid SnapshotId in CreateSnapshot response")
    return snapshot_id


def _silence_stdout() -> None:
    """Point stdout at devnull so the shutdown flush cannot raise again."""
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


def emit(value: str) -> None:
    """Print the ID, exiting 1 if stdout is unavailable or broken."""
    write_error = "Cannot write the ID to stdout"
    if sys.stdout is None:
        sys.exit(write_error)

    try:
        # Shell command substitution captures any BOM added by a text codec.
        buffer = getattr(sys.stdout, "buffer", None)
        if buffer is None:
            print(value, flush=True)
        else:
            buffer.write((value + "\n").encode("ascii"))
            buffer.flush()
    except OSError:
        _silence_stdout()
        sys.exit(write_error)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.parse_args([] if argv is None else argv)
    try:
        response = parse_response(read_response(sys.stdin))
    except (ValueError, RecursionError):
        sys.exit("Cannot read an unambiguous CreateSnapshot response")

    try:
        snapshot_id = extract_snapshot_id(response)
    except ValueError:
        sys.exit("Missing or invalid SnapshotId in CreateSnapshot response")
    emit(snapshot_id)


def _flush_stdout() -> None:
    """Exit 1 when stdout is unavailable or its flush fails."""
    if sys.stdout is None:
        sys.exit("Cannot write the ID to stdout")
    try:
        sys.stdout.flush()
    except OSError:
        _silence_stdout()
        sys.exit("Cannot write the ID to stdout")


def _run_cli(argv: list[str]) -> None:
    """Run main() and report closed or broken stdout from help output."""
    try:
        main(argv)
    except BrokenPipeError:
        _silence_stdout()
        sys.exit("Cannot write the ID to stdout")
    except SystemExit as error:
        if error.code not in (None, 0):
            raise
    _flush_stdout()


if __name__ == "__main__":
    _run_cli(sys.argv[1:])
