#!/usr/bin/env python3
"""Resolve the Redis persistence directory from a live server.

Runs the read-only ``CONFIG GET dir`` command through ``redis-cli`` and
separates a usable absolute path from authentication, ACL, connection,
and remote-host failures. Put ``--for-df`` before connection options when
capturing the directory with shell command substitution.

Exit codes: 0 absolute local dir; 1 stdout write failed; 2 relative dir; 3 auth
required/failed; 4 CONFIG denied/unavailable; 5 redis-cli missing/connection
failed/unexpected reply; 6 remote host (run df on the server); 64 usage error
(password flag, URI password, invalid percent-encoding, unsupported URI scheme,
or unexpected argument).
"""

import errno
import ipaddress
import os
import re
import socket
import subprocess
import sys
from typing import Optional, Sequence, Tuple, Union

TIMEOUT_SECONDS = 10
_IS_WINDOWS = os.name == "nt"
EXIT_OK = 0
EXIT_STDOUT = 1
EXIT_RELATIVE = 2
EXIT_AUTH = 3
EXIT_CONFIG = 4
EXIT_CLI = 5
EXIT_REMOTE = 6
EXIT_USAGE = 64

VALUE_OPTIONS = set("-h -p -t -s -u -n --user --name --sni --cacert --cacertdir --cert --key --tls-expected-peer-name --tls-ciphers --tls-ciphersuites --tls-groups".split())
FLAG_OPTIONS = set("-e -2 -3 -4 -6 --tls --insecure --no-verify-hostname --no-auth-warning".split())
URI_SCHEMES = frozenset(("redis", "rediss"))


def _is_numeric_ipv4_candidate(host: str) -> bool:
    # Leave radix and range checks to the platform, but exclude names,
    # empty components and trailing dots before calling the resolver.
    parts = host.split(".", 4)
    return len(parts) <= 4 and all(
        re.fullmatch(r"[0-9]+|0[xX][0-9a-fA-F]+", part) for part in parts
    )


def _numeric_ipv4_alias(host: str) -> Optional[ipaddress.IPv4Address]:
    """Accept only a single unambiguous IPv4 address without querying DNS."""
    if not _is_numeric_ipv4_candidate(host):
        return None
    numeric_only = getattr(socket, "AI_NUMERICHOST", None)
    if numeric_only is None:
        return None
    try:
        records = socket.getaddrinfo(
            host,
            None,
            family=socket.AF_INET,
            type=socket.SOCK_STREAM,
            flags=numeric_only,
        )
        addresses = set()
        for family, _, _, _, sockaddr in records:
            if family != socket.AF_INET or not sockaddr:
                return None
            addresses.add(ipaddress.IPv4Address(sockaddr[0]))
    except (OSError, ValueError):
        return None
    # Even two different loopback results leave the target ambiguous.
    return addresses.pop() if len(addresses) == 1 else None


def _local_address(
    address: Union[ipaddress.IPv4Address, ipaddress.IPv6Address]
) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        address = address.ipv4_mapped or address
    return address.is_loopback or address.is_unspecified


def _is_local_host(host: str) -> bool:
    normalized = host.strip().strip("[]").lower()
    if not normalized or normalized in ("localhost", "localhost."):
        return True
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        # Check the actual spelling passed to redis-cli, including any whitespace.
        alias = _numeric_ipv4_alias(host)
        if alias is None:
            return False
        address = alias
    return _local_address(address)


def _percent_decode(value):
    """Decode strict %XX escapes in URI userinfo; reject malformed escapes."""
    result = bytearray()
    index = 0
    while index < len(value):
        char = value[index]
        if char == "%":
            if index + 2 >= len(value):
                return None
            digits = value[index + 1:index + 3]
            if any(digit not in "0123456789abcdefABCDEF" for digit in digits):
                return None
            result.append(int(digits, 16))
            index += 3
            continue
        result.extend(char.encode("utf-8", "surrogateescape"))
        index += 1
    return bytes(result)


def _uri_has_password(userinfo):
    """Reject URI userinfo that redis-cli treats as a password.

    A literal colon separates user and password; an empty password is
    accepted. Non-empty userinfo without a literal colon is sent by
    redis-cli as an AUTH password, so it is rejected as well.
    """
    decoded = _percent_decode(userinfo)
    if decoded is None:
        return None
    if ":" in userinfo:
        return bool(userinfo.split(":", 1)[1])
    return bool(userinfo)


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
                if _supported_uri_scheme(value) is None:
                    return None, (
                        "unsupported URI scheme; use redis:// or rediss://, "
                        "or -s for a Unix socket"
                    )
                userinfo, _authority = _split_uri(value)
                has_password = _uri_has_password(userinfo)
                if has_password is None:
                    return None, "invalid percent-encoding in URI userinfo"
                if has_password:
                    return None, "URI contains a password; set REDISCLI_AUTH instead"
            parsed.extend((arg, value))
            index += 2
            continue
        return None, "unexpected argument; only connection options are allowed"
    return parsed, None


def _uri_scheme(uri):
    prefix, separator, _rest = uri.partition("://")
    if not separator or not prefix:
        return ""
    return prefix.lower()


def _supported_uri_scheme(uri):
    scheme = _uri_scheme(uri)
    return scheme if scheme in URI_SCHEMES else None


def _uri_rest(uri):
    _prefix, separator, rest = uri.partition("://")
    return rest if separator else ""


def _split_uri(uri: str) -> Tuple[str, str]:
    """Return raw userinfo and the host/port field, which may be absent."""
    rest = _uri_rest(uri)
    # Match redis-cli's first @ before looking for the database separator.
    # A slash in userinfo must still reach password validation.
    userinfo = ""
    if "@" in rest:
        userinfo, rest = rest.split("@", 1)
    return userinfo, rest.split("/", 1)[0]


def _uri_host(uri: str) -> Optional[str]:
    """Return the host override from a validated URI, if present."""
    _, authority = _split_uri(uri)
    # For redis:// and redis:///db the client keeps its current host.
    # Test the whole field before splitting off a port.
    if not authority:
        return None
    authority = authority.split("?", 1)[0].split("#", 1)[0]
    if authority.startswith("["):
        host = authority[1:].split("]", 1)[0]
    else:
        host = authority.split(":", 1)[0]
    return host or None


def _connection_target(args: Sequence[str]) -> Tuple[bool, str]:
    """Apply validated connection options in order, then classify the host."""
    host = "127.0.0.1"
    options = iter(args)
    for arg in options:
        if arg not in VALUE_OPTIONS:
            continue
        # Consume even unrelated values: a client name can look like -s.
        value = next(options)
        if arg == "-s":
            return True, ""
        if arg == "-h":
            host = value
        elif arg == "-u":
            override = _uri_host(value)
            if override is not None:
                host = override
    return _is_local_host(host), host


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


def _strip_display_framing(value: bytes, key_cr_count: int) -> bytes:
    """Drop trailing blank rows and the value's line ending for display."""
    lines = value.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    while lines and not lines[-1].strip(b"\r"):
        lines.pop()
    if key_cr_count and lines:
        trailing = len(lines[-1]) - len(lines[-1].rstrip(b"\r"))
        strip = min(key_cr_count, trailing)
        if strip:
            lines[-1] = lines[-1][:-strip]
    return b"\n".join(lines)


def _decode_cli_reply(
    stdout: bytes, stderr: bytes, returncode: int, for_df: bool
) -> Tuple[int, bytes, str]:
    """Validate the raw path without translating any of its bytes."""
    key, _, value = stdout.partition(b"\n")
    key_lower = key.lower()
    if for_df:
        if key_lower not in (b"dir", b"dir\r"):
            return _query_error(stdout, stderr, returncode)
    elif key_lower.rstrip(b"\r") != b"dir":
        return _query_error(stdout, stderr, returncode)
    if returncode != 0:
        # A failed wrapper can leave a partial path that looks like an error.
        return _query_error(b"", stderr, returncode)

    # A client can report an error and still print a directory with status 0.
    # Only inspect stderr here. The path itself may contain diagnostic text.
    classified = _classify_error(_decode_diagnostic(stderr))
    if classified:
        return classified[0], b"", classified[1]

    # Only the key establishes the line ending. A CR before LF in a path
    # from an LF client belongs to the filename.
    eol = b"\r\n" if key.endswith(b"\r") else b"\n"
    if for_df:
        if not value.endswith(eol):
            return EXIT_CLI, b"", "incomplete CONFIG GET dir reply"
        value = value[: -len(eol)]
    else:
        key_cr_count = len(key) - len(key.rstrip(b"\r"))
        value = _strip_display_framing(value, key_cr_count)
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
    if b"\n" in value:
        return EXIT_CLI, b"", "unexpected reply from CONFIG GET dir: embedded newline"
    if not value.startswith(b"/"):
        return EXIT_RELATIVE, b"", (
            "persistence dir is relative to the server working directory: "
            "%s; resolve it on the server host before checking disk space" % path
        )
    return EXIT_OK, value, ""


def _uses_resp3(args: Sequence[str]) -> bool:
    """Read protocol switches, skipping option values such as --name -3."""
    options = iter(args)
    resp3 = False
    for arg in options:
        if arg in VALUE_OPTIONS:
            next(options, None)
        elif arg in ("-2", "-3"):
            resp3 = arg == "-3"
    return resp3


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
    stdout = proc.stdout
    # redis-cli --raw separates a RESP3 map key from its value with one
    # space. Normalize only that separator: on Windows a CR before the LF
    # is that client's line terminator, elsewhere it belongs to the path
    # just like a CR before LF in an LF-key RESP2 reply.
    if stdout[:4].lower() == b"dir " and _uses_resp3(args):
        line = stdout[4:].split(b"\n", 1)[0]
        if _IS_WINDOWS and line.endswith(b"\r"):
            stdout = b"dir\r\n" + stdout[4:]
        else:
            stdout = b"dir\n" + stdout[4:]
    return _decode_cli_reply(stdout, proc.stderr, proc.returncode, for_df)


def _report_stdout_failure(error: OSError) -> int:
    """Report a failed stdout write and keep shutdown from raising again."""
    sys.stderr.write("error: cannot write persistence directory: %s\n" % error)
    # Python flushes sys.stdout at shutdown; point it at devnull so a closed
    # pipe cannot raise again and change the exit status.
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
    return EXIT_STDOUT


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
    try:
        if sys.stdout is None:
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))
        sys.stdout.buffer.write(out + b"\n")
        sys.stdout.buffer.flush()
    except OSError as error:
        return _report_stdout_failure(error)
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
