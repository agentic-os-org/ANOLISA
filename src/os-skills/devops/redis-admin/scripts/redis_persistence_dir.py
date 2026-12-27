#!/usr/bin/env python3
"""Resolve the Redis persistence directory from a live server.

Runs the read-only ``CONFIG GET dir`` command through ``redis-cli`` and
separates a usable absolute path from authentication, ACL, connection,
and remote-host failures. Put ``--for-df`` before connection options when
capturing the directory with shell command substitution.

Exit codes: 0 absolute local dir; 2 relative dir; 3 auth required/failed;
4 CONFIG denied/unavailable; 5 redis-cli missing/connection failed/unexpected
reply; 6 remote host (run df on the server); 64 usage error (password flag).
"""

import ipaddress
import subprocess
import sys
from typing import Sequence, Tuple

TIMEOUT_SECONDS = 10
EXIT_OK = 0
EXIT_RELATIVE = 2
EXIT_AUTH = 3
EXIT_CONFIG = 4
EXIT_CLI = 5
EXIT_REMOTE = 6
EXIT_USAGE = 64

VALUE_OPTIONS = set("-h -p -t -s -u -n --user --name --sni --cacert --cacertdir --cert --key --tls-expected-peer-name --tls-ciphers --tls-ciphersuites --tls-groups".split())
FLAG_OPTIONS = set("-e -2 -3 -4 -6 --tls --insecure --no-verify-hostname --no-auth-warning".split())


def _is_local_host(host):
    host = host.strip().strip("[]").lower()
    if not host or host in ("localhost", "localhost."):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if getattr(address, "ipv4_mapped", None) is not None:
        address = address.ipv4_mapped
    return address.is_loopback or address.is_unspecified


def _validate_args(argv):
    parsed = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("-a", "--pass", "--askpass") or arg.startswith(
            ("-a", "--pass=", "--askpass=")
        ):
            return None, "password flags are not allowed; set REDISCLI_AUTH instead"
        if arg in FLAG_OPTIONS:
            parsed.append(arg)
            index += 1
            continue
        if arg in VALUE_OPTIONS:
            if index + 1 >= len(argv):
                return None, "option %s requires a value" % arg
            value = argv[index + 1]
            if arg == "-h" and ("@" in value or value.startswith("-")):
                return None, (
                    "invalid host value; pass a hostname or IP without userinfo"
                )
            if arg == "-u":
                if not value.startswith(("redis://", "rediss://")):
                    return None, (
                        "unsupported URI scheme; use redis:// or rediss://, "
                        "or -s for a Unix socket"
                    )
                userinfo, _authority = _split_uri(value)
                if ":" in userinfo and userinfo.split(":", 1)[1]:
                    return None, "URI contains a password; set REDISCLI_AUTH instead"
            parsed.extend((arg, value))
            index += 2
            continue
        return None, "unexpected argument; only connection options are allowed"
    return parsed, None


def _split_uri(uri):
    rest = uri.split("://", 1)[1]
    userinfo = ""
    if "@" in rest:
        userinfo, rest = rest.split("@", 1)
    return userinfo, rest.split("/", 1)[0]


def _uri_host(uri):
    rest = None
    for scheme in ("redis://", "rediss://"):
        if uri.startswith(scheme):
            rest = uri[len(scheme):]
            break
    if rest is None:
        return False, ""
    if "@" in rest:
        rest = rest.split("@", 1)[1]
    authority = rest.split("/", 1)[0]
    if authority.startswith("["):
        end = authority.find("]")
        host = authority[1:end] if end != -1 else authority[1:]
    else:
        host = authority.split(":", 1)[0]
    return _is_local_host(host), host


def _connection_target(args):
    host = "127.0.0.1"
    local = True
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "-s" and index + 1 < len(args):
            return True, ""
        if arg == "-h" and index + 1 < len(args):
            host = args[index + 1]
            local = _is_local_host(host)
            index += 2
            continue
        if arg == "-u" and index + 1 < len(args):
            local, host = _uri_host(args[index + 1])
            index += 2
            continue
        if arg in VALUE_OPTIONS and index + 1 < len(args):
            index += 2
            continue
        index += 1
    return local, host


def _classify_error(text):
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        upper = line.upper()
        if (
            upper.startswith("NOAUTH")
            or upper.startswith("WRONGPASS")
            or upper.startswith("ERR AUTH")
            or upper.startswith("ERR INVALID PASSWORD")
            or upper.startswith("AUTH FAILED")
            or upper.startswith("WARNING: AUTH FAILED")
            or "SENT AUTH" in upper
        ):
            return EXIT_AUTH, (
                "authentication required or failed: %s; ask the user for "
                "REDISCLI_AUTH (never pass -a on the command line)" % line
            )
        if upper.startswith("NOPERM"):
            return EXIT_CONFIG, (
                "CONFIG is denied by ACL: %s; read config_file from INFO server "
                "and aof_enabled from INFO persistence instead" % line
            )
        if "UNKNOWN COMMAND" in upper or (
            upper.startswith("ERR") and "CONFIG" in upper
        ):
            return EXIT_CONFIG, (
                "CONFIG is unavailable: %s; read config_file from INFO server "
                "and aof_enabled from INFO persistence instead" % line
            )
    return None


def _decode_diagnostic(data: bytes) -> str:
    """Keep warnings and error messages readable even with invalid bytes."""
    return data.decode(sys.getfilesystemencoding(), errors="replace")


def _query_error(
    stdout: bytes, stderr: bytes, returncode: int
) -> Tuple[int, bytes, str]:
    message = _decode_diagnostic(stdout).strip()
    diagnostic = _decode_diagnostic(stderr).strip()
    classified = _classify_error(message) or _classify_error(diagnostic)
    if classified:
        return classified[0], b"", classified[1]
    if message:
        return EXIT_CLI, b"", "unexpected reply from CONFIG GET dir: %s" % message
    if returncode != 0:
        reason = diagnostic or "exit status %d" % returncode
        return EXIT_CLI, b"", "redis-cli failed: %s" % reason
    if diagnostic:
        return EXIT_CLI, b"", "unexpected stderr from redis-cli: %s" % diagnostic
    return EXIT_CLI, b"", "redis-cli returned no output for CONFIG GET dir"


def _decode_cli_reply(
    stdout: bytes, stderr: bytes, returncode: int, for_df: bool
) -> Tuple[int, bytes, str]:
    """Validate the raw path without translating any of its bytes."""
    key, _, value = stdout.partition(b"\n")
    if key.lower() not in (b"dir", b"dir\r"):
        return _query_error(stdout, stderr, returncode)
    if returncode != 0:
        # A failed wrapper can leave a partial path that looks like an error.
        return _query_error(b"", stderr, returncode)

    # Only the key establishes the line ending. A CR before LF in a path
    # from an LF client belongs to the filename.
    eol = b"\r\n" if key.endswith(b"\r") else b"\n"
    if value.endswith(eol):
        value = value[: -len(eol)]
        # Display mode historically accepts an extra blank line. In command
        # substitution it is indistinguishable from a path ending in LF.
        if not for_df and value.endswith(eol):
            value = value[: -len(eol)]
    elif for_df:
        return EXIT_CLI, b"", "incomplete CONFIG GET dir reply"
    if for_df and b"\n" in value:
        return EXIT_CLI, b"", "CONFIG GET dir reply contains an embedded newline"
    return _validate_directory(value)


def _validate_directory(value: bytes) -> Tuple[int, bytes, str]:
    """Keep the validated bytes for stdout even if the codec has aliases."""
    if not value:
        return EXIT_CLI, b"", "CONFIG GET dir returned an empty dir value"
    if b"\0" in value or value.endswith(b"\n"):
        return EXIT_CLI, b"", "CONFIG GET dir contains a NUL or trailing newline"

    encoding = sys.getfilesystemencoding()
    try:
        path = value.decode(encoding, errors="strict")
    except UnicodeDecodeError:
        return EXIT_CLI, b"", "cannot decode CONFIG GET dir reply as %s" % encoding
    if not value.startswith(b"/"):
        return EXIT_RELATIVE, b"", (
            "persistence dir is relative to the server working directory: "
            "%s; resolve it on the server host before checking disk space" % path
        )
    return EXIT_OK, value, ""


def _run(args: Sequence[str], for_df: bool) -> Tuple[int, bytes, str]:
    command = ["redis-cli"] + list(args) + ["--raw", "CONFIG", "GET", "dir"]
    try:
        proc = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        return EXIT_CLI, b"", "redis-cli not found in PATH"
    except subprocess.TimeoutExpired:
        return EXIT_CLI, b"", "redis-cli timed out after %d seconds" % TIMEOUT_SECONDS
    except OSError as error:
        return EXIT_CLI, b"", "could not run redis-cli: %s" % error
    return _decode_cli_reply(proc.stdout, proc.stderr, proc.returncode, for_df)


def main(argv: Sequence[str]) -> int:
    for_df = bool(argv) and argv[0] == "--for-df"
    args, error = _validate_args(argv[1:] if for_df else argv)
    if error:
        sys.stderr.write(error + "\n")
        return EXIT_USAGE
    code, out, err = _run(args, for_df)
    if code != EXIT_OK:
        sys.stderr.write(err + "\n")
        return code

    # PYTHONIOENCODING may silently drop or replace valid filesystem bytes.
    sys.stdout.buffer.write(out + b"\n")
    local, host = _connection_target(args)
    if not local:
        sys.stderr.write(
            "persistence dir is %s on remote host %s; run df -h on that "
            "host (the client's df checks the wrong filesystem)\n"
            % (_decode_diagnostic(out), host)
        )
        return EXIT_REMOTE
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
