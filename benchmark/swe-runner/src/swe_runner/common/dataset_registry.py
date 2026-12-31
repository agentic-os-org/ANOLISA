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

"""Dataset name registry and resolution."""

from __future__ import annotations

import importlib
import os
import unicodedata
from pathlib import Path, PurePosixPath, PureWindowsPath

# The `SWE-bench/*` org is the current home of these datasets and the only variant
# swebench >=5 can evaluate: its harness reads per-instance `image` and
# `eval_script` columns that the legacy `princeton-nlp/*` copies do not carry, and
# it fails with KeyError('image') on them. The two are otherwise the same data --
# verified over this benchmark's 48-instance shard: identical instance ids,
# base_commit, gold patch and problem_statement, and identical FAIL_TO_PASS /
# PASS_TO_PASS contents (the legacy copy stores them as JSON strings where the
# current one stores real lists).
DATASET_MAPPING: dict[str, str] = {
    "lite": "SWE-bench/SWE-bench_Lite",
    "verified": "SWE-bench/SWE-bench_Verified",
    "full": "SWE-bench/SWE-bench",
    "multilingual": "SWE-bench/SWE-bench_Multilingual",
}
_LOCAL_DATASET_SUFFIXES = frozenset({".json", ".jsonl", ".parquet"})


def _has_control_chars(value: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _is_home_prefixed_path(value: str) -> bool:
    return value == "~" or value.startswith(("~/", "~\\"))


def _is_valid_home_text(value: str) -> bool:
    if not value.strip() or _has_control_chars(value):
        return False
    if os.name == "nt":
        path = PureWindowsPath(value)
        # A UNC prefix without a server and share, or a drive-relative value,
        # would resolve against a remote host or the current drive.
        if path.drive.startswith("\\\\") and (not path.root or "" in path.drive[2:].split("\\")):
            return False
    else:
        path = PurePosixPath(value)
    return path.is_absolute()


def _has_available_home(raw: str) -> bool:
    """Return whether the home directory referenced by a leading ``~`` is available."""
    seps = ("/", "\\") if os.name == "nt" else ("/",)
    is_current_user = raw == "~" or any(raw.startswith(f"~{sep}") for sep in seps)
    if os.name == "nt":
        if not is_current_user:
            return False
        if "USERPROFILE" in os.environ:
            return _is_valid_home_text(os.environ["USERPROFILE"])
        if "HOMEPATH" in os.environ:
            drive = os.environ.get("HOMEDRIVE", "")
            return not _has_control_chars(drive) and _is_valid_home_text(
                os.path.join(drive, os.environ["HOMEPATH"])
            )
        return False
    if is_current_user:
        if "HOME" in os.environ:
            return _is_valid_home_text(os.environ["HOME"])
        try:
            pwd = importlib.import_module("pwd")
            getuid = getattr(os, "getuid", None)
            if getuid is None:
                return False
            return _is_valid_home_text(pwd.getpwuid(getuid()).pw_dir)
        except (ImportError, KeyError, AttributeError):
            return False
    sep_index = raw.find("/")
    username = raw[1:] if sep_index < 0 else raw[1:sep_index]
    try:
        pwd = importlib.import_module("pwd")
        return _is_valid_home_text(pwd.getpwnam(username).pw_dir)
    except (ImportError, KeyError, AttributeError):
        return False


def expand_home_path(value: str | Path) -> Path:
    """Validate *value* and expand a leading ``~`` only when home is available."""
    raw = os.fspath(value)
    if not isinstance(raw, str) or "\x00" in raw:
        raise ValueError("must be a non-empty path without NUL bytes")
    if _has_control_chars(raw):
        raise ValueError(f"must not contain control characters: {raw!r}")
    if not raw.strip():
        raise ValueError("must be a non-empty path without NUL bytes")
    if not raw.startswith("~"):
        path = Path(raw)
        # Path("./~/out") drops "./", leaving a leading "~" that downstream
        # .expanduser() calls would misinterpret as HOME; anchor it to cwd.
        if str(path).startswith("~"):
            return Path.cwd() / path
        return path
    if not _has_available_home(raw):
        raise ValueError(f"cannot expand home directory in {raw!r}: home directory is unavailable")
    try:
        expanded = Path(raw).expanduser()
    except RuntimeError as exc:
        raise ValueError(f"cannot expand home directory in {raw!r}: {exc}") from exc
    if str(expanded).startswith("~") or _has_control_chars(str(expanded)):
        raise ValueError(f"cannot expand home directory in {raw!r}: home directory is unavailable")
    return expanded


def expand_dataset_subset_home(subset: str) -> str:
    """Expand a leading ``~`` home prefix in *subset* while keeping Hub IDs intact."""
    if _is_home_prefixed_path(subset):
        return str(expand_home_path(subset))
    return subset


def get_dataset_name(subset: str) -> str:
    """Resolve a subset shorthand to its full HuggingFace dataset name.

    Args:
        subset: One of the known subset keys (lite, verified, full, multilingual).

    Returns:
        The full dataset path (e.g. ``SWE-bench/SWE-bench_Lite``).

    Raises:
        ValueError: If *subset* is not a known key.
    """
    if subset not in DATASET_MAPPING:
        raise ValueError(
            f"Unknown subset: {subset}. Must be one of: {', '.join(DATASET_MAPPING)}"
        )
    return DATASET_MAPPING[subset]


def resolve_dataset_source(subset: str, *, anchor_local: bool = False) -> str:
    """Resolve a dataset alias, HuggingFace repo ID, or local dataset path.

    Built-in aliases map to canonical ``SWE-bench/*`` dataset IDs, and leading
    home prefixes (``~`` / ``~/...``) are expanded while literal tildes inside
    names and HuggingFace repo IDs remain unchanged. When *anchor_local* is
    True, local files, directories, absolute paths, and relative/home paths are
    resolved to absolute paths before the caller changes working directory.
    """
    if not isinstance(subset, str) or "\x00" in subset:
        raise ValueError("Dataset subset must be a non-empty string without NUL bytes")
    if _has_control_chars(subset):
        raise ValueError("Dataset subset must not contain control characters")
    if not subset.strip():
        raise ValueError("Dataset subset must be a non-empty string without NUL bytes")
    if subset in DATASET_MAPPING:
        return get_dataset_name(subset)

    is_home_path = _is_home_prefixed_path(subset)
    if not anchor_local:
        return str(expand_home_path(subset)) if is_home_path else subset

    source = expand_home_path(subset) if is_home_path else Path(subset)
    # SWE-bench also treats these file suffixes as local when the file is
    # missing. Do not let an unrelated file in output_dir fulfill the request.
    is_local = (
        is_home_path
        or source.is_absolute()
        or source.exists()
        or source.is_symlink()
        or source.suffix in _LOCAL_DATASET_SUFFIXES
        or subset.startswith(("./", "../", f".{os.sep}", f"..{os.sep}"))
    )
    if not is_local:
        return subset
    resolved = source.resolve()
    # SWE-bench chooses a reader by suffix. Cache links can point at
    # extensionless objects. Keep existing run identities when the format
    # survives resolution, and anchor the link itself otherwise.
    if source.suffix in _LOCAL_DATASET_SUFFIXES and source.suffix != resolved.suffix and source.is_file():
        return str(source.parent.resolve() / source.name)
    return str(resolved)
