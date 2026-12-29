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

import hashlib
import json
import logging
import math
import os
import re
import stat
from pathlib import Path
from typing import Any, cast

import json5

from swe_runner.common.path_validation import resolve_io_path

logger = logging.getLogger(__name__)

_REDACTED = "<redacted>"
# Match these names as whole words even when prefixed (e.g. proxy_auth,
# but not oauth). The prefix can itself contain a separator.
_CREDENTIAL_NAMES = (
    "access_key",
    "auth",
    "auth_header",
    "bearer",
    "client_key",
    "credential",
    "encryption_key",
    "passphrase",
    "passwd",
    "private_key",
    "secret_key",
    "signing_key",
    "ssh_key",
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
)
# A credential mapping or list is routinely named in the plural ("tokens",
# "secrets"); only whole words are generalised, so a numeric limit such as
# "max_tokens" keeps its value.
_SENSITIVE_KEY_FORMS = _SENSITIVE_EXACT_KEYS | frozenset(key + "s" for key in _SENSITIVE_EXACT_KEYS)
# Split camelCase and acronym runs, so "APIKey" and "authToken" keep their
# word boundaries instead of turning into one letter per underscore.
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def text_record(text: str) -> dict[str, int | str]:
    encoded = text.encode("utf-8")
    return {
        "sha256": sha256_bytes(encoded),
        "bytes": len(encoded),
        "chars": len(text),
        "lines": len(text.splitlines()),
    }


def _file_digest_and_size(path: Path) -> tuple[str, int]:
    """Hash raw file bytes with bounded buffers and explicit handle ownership."""
    expected = _regular_file_stat(path)
    if expected is None:
        raise OSError(f"Manifest input is not a regular file: {path}")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        # Validate the opened object as well as the directory entry checked by
        # the caller. This keeps a replacement entry from turning a file
        # record into a directory or device read while preserving the bounded
        # stream.
        try:
            opened = os.fstat(handle.fileno())
        except AttributeError:
            # Test doubles and stream-like adapters may not expose a file
            # descriptor. The regular-entry check still protects normal files.
            opened = None
        if opened is not None and (
            not stat.S_ISREG(opened.st_mode) or not _same_regular_file(path, expected)
        ):
            raise OSError(f"Manifest input is not a regular file: {path}")
        while True:
            chunk = handle.read(128 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _regular_file_stat(path: Path) -> os.stat_result | None:
    """Return an entry's regular-file stat without following symbolic links."""
    try:
        entry = path.lstat()
    except OSError:
        return None
    return entry if stat.S_ISREG(entry.st_mode) else None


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
    """Collect regular files without suppressing directory or entry errors."""
    pending = [root]
    files: list[Path] = []
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                child = Path(entry.path)
                mode = child.lstat().st_mode
                if stat.S_ISDIR(mode):
                    pending.append(child)
                elif stat.S_ISREG(mode):
                    files.append(child)
    return sorted(files)


def directory_tree_record(path: Path | str | None) -> dict[str, Any]:
    if path is None:
        return {"path": None, "exists": False}

    root = resolve_io_path(path, label="directory_tree_record path")
    try:
        exists = stat.S_ISDIR(root.lstat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        exists = False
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


def _redact_sensitive(value: Any, *, key: str = "") -> Any:
    if key and _is_sensitive_key(key):
        return _REDACTED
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
        text = file_path.read_text(encoding="utf-8-sig")
        try:
            parsed = json.loads(text, parse_float=_finite_float, parse_constant=_finite_float)
        except json.JSONDecodeError:
            # OpenClaw also accepts JSON5 comments, unquoted keys and trailing commas.
            parsed = json5.loads(text, parse_float=_finite_float, parse_constant=_finite_float)
        redacted = _redact_sensitive(parsed)
        if not _same_regular_file(file_path, expected):
            raise OSError(f"Manifest input changed while reading: {file_path}")
    except (OSError, ValueError, RecursionError):
        logger.warning("INPUT_MANIFEST_JSON_REDACTION_FAILED file=%s", file_path)
        return None
    if not isinstance(redacted, dict):
        return {"value": redacted}
    return cast(dict[str, Any], redacted)
