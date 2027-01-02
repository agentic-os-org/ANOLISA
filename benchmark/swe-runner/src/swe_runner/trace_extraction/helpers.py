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

"""Small utility functions and the ExtractionError exception."""

import json
import logging
import os
import re
import stat
import time
import unicodedata
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from math import floor, isfinite
from pathlib import Path
from typing import Any

from swe_runner.common.dataset_registry import expand_home_path

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Exception
# ---------------------------------------------------------------------------


class ExtractionError(Exception):
    """Raised when the extraction process encounters a fatal error."""


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# Anchor the fraction to the clock, before any offset. fromisoformat validates
# both calendar and week dates, including their compact forms.
_ISO_SUBMICROSECONDS = re.compile(
    r"\d{4}(?:-?\d{2}-?\d{2}|-?W\d{2}(?:-?\d)?)"
    r".\d{2}(?::?\d{2}){0,2}[.,]\d{6}(\d{1,3})",
    re.ASCII | re.DOTALL,
)


def ns_to_iso(ns: int) -> str:
    """Convert nanosecond timestamp to ISO-8601 UTC string."""
    seconds, remainder = divmod(ns, 1_000_000_000)
    # Integer arithmetic only: ``datetime.fromtimestamp(ns / 1e9)`` rounds the
    # value through a float whose resolution degrades with magnitude (~0.5 us in
    # 2026 but ~10 us at epoch second 1e11) and turns the largest timestamp
    # ``parse_time_value`` accepts into the next year. Building the instant from
    # exact seconds plus a rounded microsecond keeps the existing half-up
    # rounding, and ``timedelta`` carries a rounded-up microsecond forward.
    micros = (remainder + 500) // 1_000
    return (_EPOCH + timedelta(seconds=seconds, microseconds=micros)).isoformat()


def parse_time_value(value: str) -> int:
    """Resolve a CLI time bound, including the live clock shorthand."""
    if value.strip().lower() == "now":
        return time.time_ns()
    return parse_recorded_time(value)


def parse_recorded_time(value: str) -> int:
    """Parse a fixed instant without consulting the clock during replay."""
    normalized = value.strip()
    if not normalized:
        raise ExtractionError("timestamp value cannot be empty")

    if normalized.isascii() and normalized.isdigit():
        try:
            raw = int(normalized)
        except ValueError as exc:
            raise ExtractionError(f"Invalid timestamp value: {value}") from exc
        digits = len(normalized)
        if digits <= 10:
            return raw * 1_000_000_000
        if digits <= 13:
            return raw * 1_000_000
        if digits <= 16:
            return raw * 1_000
        return raw

    try:
        dt = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ExtractionError(f"Invalid timestamp value: {value}") from exc

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    # Integer arithmetic only: converting through a float second value
    # (dt.timestamp() * 1e9) injects binary floating-point error into the
    # nanosecond result and rounds the maximum supported datetime into the
    # next year. timedelta components are exact for every supported date.
    delta = dt - _EPOCH
    fraction = _ISO_SUBMICROSECONDS.match(normalized)
    remainder_ns = int(fraction[1].ljust(3, "0")) if fraction else 0
    return ((delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1_000 + remainder_ns


def _read_unique_json(path: Path, *, kind: str, encoding: str = "utf-8") -> object:
    """Detect repeated fields before the JSON decoder discards earlier values."""

    def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        for key, value in pairs:
            if key in fields:
                raise ExtractionError(f"{path}: duplicate {kind} field {key!r}")
            fields[key] = value
        return fields

    return json.loads(path.read_text(encoding=encoding), object_pairs_hook=unique_fields)


def _decode_json_list(raw: str) -> list[Any] | None:
    """Decode one JSON array, returning None for non-array or malformed text."""
    value = json.loads(raw)
    return value if isinstance(value, list) else None


def parse_json_column(raw: str | None) -> list[Any]:
    """Safely parse a JSON column; return [] on malformed or huge input."""
    if not raw:
        return []
    try:
        decoded = _decode_json_list(raw)
    except (ValueError, RecursionError, TypeError):
        return []
    return decoded if decoded is not None else []


def extract_user_text(messages: list[dict[str, Any]]) -> str | None:
    """Extract the initial user message text from the first user-role message."""
    for msg in messages:
        if msg.get("role") == "user":
            parts = msg.get("parts", [])
            if not isinstance(parts, list):
                continue
            for part in parts:
                if not isinstance(part, dict):
                    continue
                content = part.get("content")
                if part.get("type") == "text" and isinstance(content, str) and content:
                    return content
    return None


def extract_issue_id(text: str | None) -> str | None:
    """Extract SWE-bench issue id from prompt text if present."""
    if not text:
        return None
    match = re.search(r"Issue ID:([^\n\r]*)", text)
    if match:
        return match.group(1).strip() or None
    return None


def _probe_path_is_dir(
    entry: Path,
    *,
    label: str,
    target: Path,
    allow_broken_symlink: bool = False,
) -> bool | None:
    """Return True for a dir/dir-symlink, False for non-dir, None if absent."""
    try:
        info = os.lstat(entry)
    except FileNotFoundError:
        return None
    except NotADirectoryError as exc:
        raise ExtractionError(f"Invalid {label}: ancestor of {target} is not a directory") from exc
    except OSError as exc:
        raise ExtractionError(f"Invalid {label}: cannot access {target}: {exc}") from exc

    if not stat.S_ISLNK(info.st_mode):
        return stat.S_ISDIR(info.st_mode)
    try:
        return stat.S_ISDIR(os.stat(entry).st_mode)
    except FileNotFoundError:
        return None if allow_broken_symlink else False
    except NotADirectoryError as exc:
        raise ExtractionError(f"Invalid {label}: ancestor of {target} is not a directory") from exc
    except OSError as exc:
        raise ExtractionError(f"Invalid {label}: cannot access {target}: {exc}") from exc


def resolve_trace_io_path(
    value: str | Path,
    *,
    label: str,
    expect_dir: bool = False,
    expect_file: bool = False,
) -> Path:
    """Validate and resolve a trace I/O path before disk scans or writes."""
    raw = os.fspath(value)
    if not isinstance(raw, str) or not raw.strip():
        raise ExtractionError(f"Invalid {label}: path must be non-empty")
    if any(unicodedata.category(ch) == "Cc" for ch in raw):
        raise ExtractionError(f"Invalid {label}: path must not contain control characters")
    if not raw.startswith("~"):
        path = Path(raw)
        if str(path).startswith("~"):
            path = Path.cwd() / path
    else:
        try:
            path = expand_home_path(raw)
        except (ValueError, RuntimeError) as exc:
            raise ExtractionError(f"Invalid {label}: {exc}") from exc
        if any(unicodedata.category(ch) == "Cc" for ch in str(path)):
            raise ExtractionError(f"Invalid {label}: path must not contain control characters")

    if not expect_dir and not expect_file:
        return path

    is_dir = _probe_path_is_dir(path, label=label, target=path, allow_broken_symlink=expect_file)
    if is_dir is None:
        for ancestor in path.parents:
            anc_is_dir = _probe_path_is_dir(ancestor, label=label, target=path)
            if anc_is_dir is None:
                continue
            if not anc_is_dir:
                raise ExtractionError(f"Invalid {label}: ancestor {ancestor} is not a directory")
            break
        return path

    if expect_dir and not is_dir:
        raise ExtractionError(f"Invalid {label}: expected a directory, got {path}")
    if expect_file and is_dir:
        raise ExtractionError(f"Invalid {label}: expected a file, got directory {path}")
    return path


def sanitize_path_component(value: str | None) -> str:
    """Make a string safe for use as a directory name."""
    if not value:
        return "__unknown__"
    sanitized = re.sub(r"[^A-Za-z0-9._-]", "_", value)
    # ``.`` and ``..`` are valid directory names, so the substitution keeps
    # them, and joining one under the trace root lands on the trace root or
    # its parent: two instances then share a directory, or an instance id
    # escapes the export tree. Treat every all-dot name as missing.
    if not sanitized.strip("."):
        return "__unknown__"
    return sanitized


def trace_directory_name(instance_id: str) -> str:
    """Bound the ASCII directory name without shortening the ID in the trace."""
    stem = sanitize_path_component(instance_id)
    if len(stem) <= 255:
        return stem
    # The sanitizer never emits "~", keeping short names distinct.
    suffix = "~" + sha256(instance_id.encode("utf-8")).hexdigest()[:16]
    return stem[: 255 - len(suffix)] + suffix


def _safe_int(value: object) -> int | None:
    """Keep missing or blank counts at zero and exclude invalid counts from statistics."""
    if value is None:
        return 0
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        # Check the sign before truncation so a negative fraction cannot become a measured zero.
        return int(value) if isfinite(value) and value >= 0 else None
    if isinstance(value, str):
        if not value.strip():
            return 0
        # Trace JSON 来自手工编辑或第三方目录：非数字字符串是无效测量，
        # 不是测得的 0——返回 None 让调用方排除出统计并保留原始值诊断。
        try:
            count = int(value)
        except ValueError:
            return None
        return count if count >= 0 else None
    # Lists, mappings, and other non-scalar JSON values are invalid
    # measurements, not measured zeros.
    return None


def _mean(values: list[int]) -> Fraction:
    """Keep integer counts exact until the CSV precision is known."""
    return Fraction(sum(values), len(values)) if values else Fraction(0)


def _trimmed_mean(values: list[int], trim_ratio: float) -> Fraction:
    """Return the trimmed mean for a list, falling back to the mean when needed."""
    if not values:
        return Fraction(0)

    ordered = sorted(values)
    trim_count = floor(len(ordered) * Fraction(str(trim_ratio)))
    if trim_count == 0 or (trim_count * 2) >= len(ordered):
        return _mean(ordered)
    return _mean(ordered[trim_count:-trim_count])


def _format_count(value: int) -> str:
    """Keep derived counts exact even when a sum has more digits than its inputs."""
    try:
        return str(value)
    except ValueError:
        # Decimal construction from an int is exact and does not change the JSON input limit.
        return format(Decimal(value), "f")


def _format_metric(value: Fraction) -> str:
    """Round once to hundredths, including exact ties to even."""
    hundredths = round(value * 100)
    whole, remainder = divmod(abs(hundredths), 100)
    sign = "-" if hundredths < 0 else ""
    return f"{sign}{_format_count(whole)}.{remainder:02d}"
