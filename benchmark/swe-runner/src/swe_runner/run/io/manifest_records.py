# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Reusable input manifest record builders."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import json
import logging
import math
import os
import re
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO, cast

import json5

from swe_runner.common.dataset_json import unique_fields
from swe_runner.common.path_validation import is_link_or_junction, resolve_io_path

logger = logging.getLogger(__name__)

_REDACTED = "<redacted>"
_HASH_CHUNK_SIZE = 128 * 1024
_MAX_REDACTED_JSON_BYTES = 16 * 1024 * 1024
_STDLIB_PATH_OPEN = Path.open
_OPEN_REGULAR_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
# Match these names as whole words even when prefixed (e.g. proxy_auth,
# but not oauth). The prefix can itself contain a separator.
_CREDENTIAL_NAMES = (
    "access_key",
    "access_key_id",
    "app_key",
    "auth",
    "auth_header",
    "bearer",
    "client_key",
    "consumer_key",
    "credential",
    "encryption_key",
    "hmac_key",
    "jwt",
    "master_key",
    "passphrase",
    "passwd",
    "private_key",
    "secret_access_key",
    "secret_key",
    "session_key",
    "signing_key",
    "ssh_key",
    "ssl_key",
    "tls_key",
)
_SENSITIVE_EXACT_KEYS = frozenset(
    {
        *_CREDENTIAL_NAMES,
        "api_key",
        "apikey",
        "authorization",
        "cookie",
        "credentials",
        "password",
        "secret",
        "token",
    }
)
_SENSITIVE_KEY_SUFFIXES = (
    "_api_key",
    "api_keys",
    "apikey",
    "apikeys",
    "password",
    "passwords",
    "secret",
    "secrets",
    "token",
    "_cookie",
    "_cookies",
    "_authorization",
    "_credentials",
    "access_tokens",
    "refresh_tokens",
    "auth_tokens",
    "bearer_tokens",
    *("_" + name for name in _CREDENTIAL_NAMES),
    *("_" + name + "s" for name in _CREDENTIAL_NAMES),
)
# A credential mapping or list is routinely named in the plural ("tokens",
# "secrets"); only whole words are generalised, so a numeric limit such as
# "max_tokens" keeps its value.
_SENSITIVE_KEY_FORMS = _SENSITIVE_EXACT_KEYS | frozenset(key + "s" for key in _SENSITIVE_EXACT_KEYS)
# Split camelCase and acronym runs while keeping acronym plurals (e.g. "JWTs")
# intact so "APIKey", "authToken", and "userJWTs" preserve word boundaries.
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z](?!s(?![a-z]))[a-z])")
_URL_CREDENTIALS_RE = re.compile(
    r"(?<![A-Za-z0-9_+.-])"
    r"([A-Za-z][A-Za-z0-9+.-]*://)"
    r"([^\s/?#\"'<>,;]+)"
    r"@"
    r"((?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._~%-]+)(?::\d+)?)"
)
_AUTH_HEADER_SCHEME_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])"
    r"((?:proxy-)?authorization[ \t]*:[ \t]*(?:bearer|basic)[ \t]+)"
    r"([^\s\"';,<>]+)"
)
_HEADER_LINE_RE = re.compile(r"^([ \t]*)([A-Za-z][A-Za-z0-9-]*)(:[ \t]*)(.+?)[ \t]*$")
_HEADER_SCHEME_PREFIX_RE = re.compile(r"(?i)^(bearer|basic)([ \t]+)(.+)$")
_BEARER_TOKEN_RE = re.compile(r"(?i)(?<![A-Za-z0-9_-])(bearer)([ \t]+)([^\s\"';,<>]+)")
_STANDALONE_BASIC_RE = re.compile(r"(?i)^([ \t]*)(basic)([ \t]+)([^\s\"';,<>]+)([ \t]*)$")
_INLINE_BASIC_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(basic)([ \t]+)([A-Za-z0-9+/=_-]{6,})(?=$|[\s\"';,)])"
)
_WHOLE_KEY_VALUE_RE = re.compile(
    r"^([ \t]*)(--?[A-Za-z][A-Za-z0-9_.-]*|[A-Za-z_][A-Za-z0-9_.-]*)=(.+)$"
)
_OTHER_KEY_VALUE_RE = re.compile(
    r"(?:\s|[&;])(?:--?[A-Za-z][A-Za-z0-9_.-]*|[A-Za-z_][A-Za-z0-9_.-]*)="
)
_OTHER_FLAG_RE = re.compile(r"\s--?[A-Za-z]")
_INLINE_KEY_VALUE_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])"
    r"(--?[A-Za-z][A-Za-z0-9_.-]*|[A-Za-z_][A-Za-z0-9_.-]*)"
    r"="
    r"(?:\"([^\"]*)\"|'([^']*)'|([^\s&;\"'<>]+))"
)
_REDACTED_SCHEME_VALUE_RE = re.compile(r"(?i)^(?:bearer|basic)[ \t]+<redacted>$")


def _encode_utf8_deterministic(text: str) -> bytes:
    """Encode *text* deterministically, preserving lone surrogates without colliding."""
    return text.encode("utf-8", errors="surrogatepass")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(_encode_utf8_deterministic(text))


def canonical_json_bytes(value: Any) -> bytes:
    serialized = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return _encode_utf8_deterministic(serialized)


def text_record(text: str) -> dict[str, int | str]:
    encoded = _encode_utf8_deterministic(text)
    return {
        "sha256": sha256_bytes(encoded),
        "bytes": len(encoded),
        "chars": len(text),
        "lines": len(text.splitlines()),
    }


def _verify_opened_regular_file(
    path: Path,
    expected: os.stat_result,
    opened: os.stat_result,
) -> None:
    """Confirm an opened descriptor still matches the vetted regular-file inode."""
    if (
        not stat.S_ISREG(opened.st_mode)
        or (opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino)
        or not _same_regular_file(path, expected)
    ):
        raise OSError(f"Manifest input is not a regular file: {path}")


@contextlib.contextmanager
def _open_verified_regular_file(path: Path, expected: os.stat_result) -> Iterator[BinaryIO]:
    """Open a regular file without following symlinks or blocking on FIFOs."""
    if Path.open is not _STDLIB_PATH_OPEN:
        with path.open("rb") as handle:
            try:
                opened = os.fstat(handle.fileno())
            except (AttributeError, io.UnsupportedOperation):
                # Test doubles and stream-like adapters may not expose a file
                # descriptor. The regular-entry check still protects normal files.
                opened = None
            if opened is not None:
                _verify_opened_regular_file(path, expected, opened)
            elif not _same_regular_file(path, expected):
                raise OSError(f"Manifest input is not a regular file: {path}")
            yield cast(BinaryIO, handle)
        return

    try:
        fd = os.open(path, _OPEN_REGULAR_FLAGS)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.EISDIR, errno.ENXIO}:
            raise OSError(f"Manifest input is not a regular file: {path}") from exc
        raise
    try:
        opened = os.fstat(fd)
        _verify_opened_regular_file(path, expected, opened)
        # Use unbuffered FileIO so chunked callers stay bounded to _HASH_CHUNK_SIZE
        # even on filesystems whose st_blksize exceeds 1 MiB (e.g. hugepage tmpfs).
        raw_handle = os.fdopen(fd, "rb", buffering=0)
    except BaseException:
        os.close(fd)
        raise
    with raw_handle:
        yield cast(BinaryIO, raw_handle)


def _file_digest_and_size(path: Path) -> tuple[str, int]:
    """Hash raw file bytes with bounded buffers and explicit handle ownership."""
    expected = _regular_file_stat(path)
    if expected is None:
        raise OSError(f"Manifest input is not a regular file: {path}")
    digest = hashlib.sha256()
    size = 0
    with _open_verified_regular_file(path, expected) as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    if not _same_regular_file(path, expected):
        raise OSError(f"Manifest input is not a regular file: {path}")
    return digest.hexdigest(), size


def _read_bounded_regular_bytes(
    path: Path,
    expected: os.stat_result,
    *,
    max_bytes: int,
) -> bytes:
    """Read up to *max_bytes* from an FD-verified regular file."""
    if expected.st_size > max_bytes:
        raise ValueError(f"Manifest input exceeds maximum size of {max_bytes} bytes: {path}")
    chunks: list[bytes] = []
    total = 0
    with _open_verified_regular_file(path, expected) as handle:
        while True:
            remaining = max_bytes - total
            chunk = handle.read(min(_HASH_CHUNK_SIZE, remaining + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"Manifest input exceeds maximum size of {max_bytes} bytes: {path}")
            chunks.append(chunk)
    if not _same_regular_file(path, expected):
        raise OSError(f"Manifest input changed while reading: {path}")
    return b"".join(chunks)


def _regular_file_stat(path: Path) -> os.stat_result | None:
    """Return an entry's regular-file stat without following symbolic links."""
    try:
        entry = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(entry.st_mode) or is_link_or_junction(path):
        return None
    return entry


def _same_regular_file(path: Path, expected: os.stat_result) -> bool:
    """Detect replacement of a regular entry while it is being read."""
    current = _regular_file_stat(path)
    return bool(
        current is not None
        and current.st_dev == expected.st_dev
        and current.st_ino == expected.st_ino
    )


def file_record(path: Path | str | None) -> dict[str, Any]:
    if path is None:
        return {"path": None, "exists": False}

    file_path = resolve_io_path(path, label="file_record path")
    exists = _regular_file_stat(file_path) is not None
    record: dict[str, Any] = {
        "path": str(file_path),
        "exists": exists,
    }
    if not exists:
        return record

    digest, size = _file_digest_and_size(file_path)
    record.update(
        {
            "sha256": digest,
            "bytes": size,
        }
    )
    return record


def _tree_files(root: Path) -> list[Path]:
    """Collect regular files in canonical POSIX relative-path order without following links."""
    if is_link_or_junction(root):
        return []
    pending = [root]
    files: list[Path] = []
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                child = Path(entry.path)
                mode = child.lstat().st_mode
                if stat.S_ISLNK(mode) or is_link_or_junction(child):
                    continue
                if stat.S_ISDIR(mode):
                    pending.append(child)
                elif stat.S_ISREG(mode):
                    files.append(child)
    return sorted(files, key=lambda child: child.relative_to(root).as_posix())


def directory_tree_record(path: Path | str | None) -> dict[str, Any]:
    if path is None:
        return {"path": None, "exists": False}

    root = resolve_io_path(path, label="directory_tree_record path")
    try:
        root_mode = root.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        exists = False
    else:
        exists = stat.S_ISDIR(root_mode) and not is_link_or_junction(root)
    record: dict[str, Any] = {"path": str(root), "exists": exists}
    if not exists:
        return record

    entries: list[dict[str, Any]] = []
    for child in _tree_files(root):
        relative_path = child.relative_to(root).as_posix()
        digest, size = _file_digest_and_size(child)
        entries.append(
            {
                "path": relative_path,
                "sha256": digest,
                "bytes": size,
            }
        )
    entries.sort(key=lambda item: str(item["path"]))

    record.update(
        {
            "file_count": len(entries),
            "sha256": sha256_bytes(canonical_json_bytes(entries)),
            "files": entries,
        }
    )
    return record


def _is_sensitive_key(key: str) -> bool:
    """Return whether *key* names a credential that must never be recorded.

    Separators are folded alike, so ``apiKey``, ``APIKey``, ``X-API-Key`` and
    ``OPENAI_API_KEY`` all normalise to ``api_key``. The previous splitter
    inserted an underscore before *every* capital, so all-caps and hyphenated
    keys reached the matcher as one letter per underscore
    (``o_p_e_n_a_i__a_p_i__k_e_y``) and were recorded verbatim.
    """
    snake = _CAMEL_BOUNDARY_RE.sub("_", key)
    normalized = re.sub(r"[^a-z0-9]+", "_", snake.lower()).strip("_")
    return normalized in _SENSITIVE_KEY_FORMS or normalized.endswith(_SENSITIVE_KEY_SUFFIXES)


def _looks_like_basic_credential(token: str) -> bool:
    """Distinguish base64/encoded Basic auth tokens from plain English prose words."""
    if "=" in token or "+" in token or "/" in token:
        return True
    has_digit = any(ch.isdigit() for ch in token)
    has_alpha = any(ch.isalpha() for ch in token)
    if has_digit and has_alpha:
        return True
    tail = token[1:]
    return any(ch.isupper() for ch in tail) and any(ch.islower() for ch in tail)


def _scrub_auth_headers_and_tokens(text: str) -> str:
    """Scrub HTTP auth headers and Bearer/Basic tokens while preserving scheme prefixes."""
    header_match = _HEADER_LINE_RE.match(text)
    if header_match is not None:
        indent, header_name, sep, header_val = header_match.groups()
        if not header_val.startswith("//") and _is_sensitive_key(header_name):
            scheme_match = _HEADER_SCHEME_PREFIX_RE.match(header_val)
            if scheme_match is not None:
                scheme, ws, _secret = scheme_match.groups()
                return f"{indent}{header_name}{sep}{scheme}{ws}{_REDACTED}"
            return f"{indent}{header_name}{sep}{_REDACTED}"

    scrubbed = _AUTH_HEADER_SCHEME_RE.sub(rf"\1{_REDACTED}", text)
    scrubbed = _BEARER_TOKEN_RE.sub(rf"\1\2{_REDACTED}", scrubbed)
    standalone_basic = _STANDALONE_BASIC_RE.match(scrubbed)
    if standalone_basic is not None:
        lead, scheme, ws, _token, trail = standalone_basic.groups()
        return f"{lead}{scheme}{ws}{_REDACTED}{trail}"

    def _replace_inline_basic(match: re.Match[str]) -> str:
        scheme, ws, token = match.groups()
        if not _looks_like_basic_credential(token):
            return match.group(0)
        return f"{scheme}{ws}{_REDACTED}"

    return _INLINE_BASIC_RE.sub(_replace_inline_basic, scrubbed)


def _scrub_inline_key_values(text: str) -> str:
    """Scrub sensitive inline ``KEY=VALUE`` assignments while keeping safe entries intact."""
    whole_match = _WHOLE_KEY_VALUE_RE.match(text)
    if whole_match is not None:
        prefix, raw_key, raw_val = whole_match.groups()
        lookup_key = raw_key.lstrip("-")
        if (
            _is_sensitive_key(lookup_key)
            and raw_val.strip()
            and not _REDACTED_SCHEME_VALUE_RE.match(raw_val.strip())
            and _OTHER_KEY_VALUE_RE.search(raw_val) is None
            and _OTHER_FLAG_RE.search(raw_val) is None
        ):
            if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in {'"', "'"}:
                quote = raw_val[0]
                return f"{prefix}{raw_key}={quote}{_REDACTED}{quote}"
            return f"{prefix}{raw_key}={_REDACTED}"

    def _scrub_kv_matches(source: str, *, depth: int = 0) -> str:
        def _replace_inline_kv(match: re.Match[str]) -> str:
            raw_key, dq_val, sq_val, bare_val = match.groups()
            val = dq_val if dq_val is not None else (sq_val if sq_val is not None else (bare_val or ""))
            if not _is_sensitive_key(raw_key.lstrip("-")):
                if "=" in val and depth < 8:
                    inner = _scrub_kv_matches(val, depth=depth + 1)
                    if dq_val is not None:
                        return f'{raw_key}="{inner}"'
                    if sq_val is not None:
                        return f"{raw_key}='{inner}'"
                    return f"{raw_key}={inner}"
                return match.group(0)
            stripped = val.strip()
            if not stripped or stripped == _REDACTED or _REDACTED_SCHEME_VALUE_RE.match(stripped):
                return match.group(0)
            if (
                bare_val is not None
                and bare_val.lower() in {"bearer", "basic"}
                and source[match.end() :].lstrip(" \t").startswith(_REDACTED)
            ):
                return match.group(0)
            if dq_val is not None:
                return f'{raw_key}="{_REDACTED}"'
            if sq_val is not None:
                return f"{raw_key}='{_REDACTED}'"
            return f"{raw_key}={_REDACTED}"

        return _INLINE_KEY_VALUE_RE.sub(_replace_inline_kv, source)

    return _scrub_kv_matches(text)


def _scrub_inline_credentials(text: str) -> str:
    """Scrub embedded URL userinfo, HTTP auth tokens, and inline sensitive ``KEY=VALUE``."""
    if not text:
        return text
    scrubbed = _URL_CREDENTIALS_RE.sub(rf"\1{_REDACTED}@\3", text)
    scrubbed = _scrub_auth_headers_and_tokens(scrubbed)
    return _scrub_inline_key_values(scrubbed)


def _redact_sensitive(value: Any, *, key: str = "") -> Any:
    if key and _is_sensitive_key(key):
        return _REDACTED
    if isinstance(value, str):
        return _scrub_inline_credentials(value)
    if isinstance(value, dict):
        return {
            str(child_key): _redact_sensitive(child_value, key=str(child_key))
            for child_key, child_value in value.items()
        }
    if isinstance(value, list):
        return [_redact_sensitive(item) for item in value]
    return value


def _finite_float(raw: str) -> float:
    """Reject both explicit non-finite constants and overflow before redaction."""
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("Non-finite number in manifest input")
    return value


def redacted_json_file(path: Path | str | None) -> dict[str, Any] | None:
    if path is None:
        return None
    file_path = resolve_io_path(path, label="redacted_json_file path")
    expected = _regular_file_stat(file_path)
    if expected is None:
        return None
    try:
        raw = _read_bounded_regular_bytes(
            file_path,
            expected,
            max_bytes=_MAX_REDACTED_JSON_BYTES,
        )
        text = raw.decode("utf-8-sig")

        def duplicate_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            return unique_fields(pairs, "manifest JSON input")

        try:
            parsed = json.loads(
                text,
                parse_float=_finite_float,
                parse_constant=_finite_float,
                object_pairs_hook=duplicate_fields,
            )
        except json.JSONDecodeError:
            # OpenClaw also accepts JSON5 comments, unquoted keys and trailing commas.
            parsed = json5.loads(
                text,
                parse_float=_finite_float,
                parse_constant=_finite_float,
                object_pairs_hook=duplicate_fields,
            )
        redacted = _redact_sensitive(parsed)
    except (OSError, ValueError, RecursionError):
        logger.warning("INPUT_MANIFEST_JSON_REDACTION_FAILED file=%s", file_path)
        return None
    if not isinstance(redacted, dict):
        return {"value": redacted}
    return cast(dict[str, Any], redacted)
