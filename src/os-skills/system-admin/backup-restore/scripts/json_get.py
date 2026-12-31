#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Read a dotted JSON field from stdin without eval."""

import errno
import io
import json
import os
import re
import sys


def reject_constant(token: str):
    raise ValueError(f"non-standard number {token}")


def reject_duplicate_keys(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("duplicate JSON key")
        fields[key] = value
    return fields


def configure_streams():
    """Force UTF-8 on inherited stdio so the caller's locale cannot corrupt JSON."""
    for stream, encoding, errors in (
        (sys.stdin, "utf-8-sig", "strict"),
        (sys.stdout, "utf-8", "strict"),
        (sys.stderr, "utf-8", "backslashreplace"),
    ):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding=encoding, errors=errors)
        except (ValueError, OSError, AttributeError):
            continue


def _report_stdout_failure(what, error):
    """Report a failed stdout write and keep shutdown from raising again."""
    sys.stderr.write("error: cannot write %s: %s\n" % (what, error))
    # Python flushes sys.stdout at shutdown; point it at devnull so a closed
    # pipe cannot raise again and change the exit status.
    try:
        target = sys.stdout.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            if devnull != target:
                os.dup2(devnull, target)
        finally:
            if devnull != target:
                os.close(devnull)
    except (AttributeError, OSError, ValueError):
        pass
    return 1


def write_output(output):
    """Write one line as UTF-8 even if stdout still uses a legacy codec."""
    if sys.stdout is None:
        raise OSError(errno.EBADF, os.strerror(errno.EBADF))
    text = output + "\n"
    try:
        sys.stdout.write(text)
    except UnicodeEncodeError:
        buffer = getattr(sys.stdout, "buffer", None)
        if buffer is None:
            raise
        buffer.write(text.encode("utf-8"))
    finally:
        if sys.stdout is not None:
            sys.stdout.flush()

def reject_invalid_unicode(value):
    """Reject lone surrogates anywhere in the decoded document."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError("unpaired surrogate in input") from exc
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def read_stdin():
    """Return the raw JSON document from stdin, rejecting a missing stream."""
    stream = sys.stdin
    if stream is None:
        raise ValueError("stdin is unavailable")
    try:
        raw = stream.read()
    except UnicodeDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc
    except (OSError, ValueError, AttributeError) as exc:
        raise ValueError(f"cannot read stdin: {exc}") from exc
    if not isinstance(raw, (str, bytes)):
        raise ValueError("stdin is not text or bytes")
    return raw


def load_json(stream):
    try:
        data = json.load(
            stream,
            object_pairs_hook=reject_duplicate_keys,
            parse_constant=reject_constant,
        )
        reject_invalid_unicode(data)
        return data
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc


def get_path(data, path):
    if not path or path == ".":
        raise ValueError("path must name at least one field")
    current = data
    fields = path[1:] if path.startswith(".") else path
    for key in fields.split("."):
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
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def main(argv):
    configure_streams()
    if len(argv) == 2 and argv[1] in ("-h", "--help"):
        try:
            write_output("Usage: json_get.py <dotted.path>  (reads JSON from stdin)")
        except OSError as exc:
            return _report_stdout_failure("usage text", exc)
        return 0
    if len(argv) != 2:
        print("Usage: json_get.py <dotted.path>  (reads JSON from stdin)", file=sys.stderr)
        return 2
    try:
        raw = read_stdin()
        payload = io.BytesIO(raw) if isinstance(raw, bytes) else io.StringIO(raw)
        data = load_json(payload)
        value = get_path(data, argv[1])
        output = format_value(value)
        # stdout may allow surrogateescape, silently producing invalid UTF-8.
        if re.search(r"[\ud800-\udfff]", output):
            raise ValueError("unpaired surrogate in field value")
    except (ValueError, RecursionError) as exc:
        print(f"json_get: {exc}", file=sys.stderr)
        return 1
    try:
        write_output(output)
    except OSError as exc:
        return _report_stdout_failure("JSON value", exc)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
