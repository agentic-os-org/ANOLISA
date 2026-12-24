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

import os
from pathlib import Path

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


def _is_home_prefixed_path(value: str) -> bool:
    return value == "~" or value.startswith(("~/", "~\\"))


def expand_dataset_subset_home(subset: str) -> str:
    """Expand a leading ``~`` home prefix in *subset* while keeping Hub IDs intact."""
    if _is_home_prefixed_path(subset):
        return str(Path(subset).expanduser())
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
    if not isinstance(subset, str) or not subset.strip() or "\x00" in subset:
        raise ValueError("Dataset subset must be a non-empty string without NUL bytes")
    if subset in DATASET_MAPPING:
        return get_dataset_name(subset)

    is_home_path = _is_home_prefixed_path(subset)
    if not anchor_local:
        return str(Path(subset).expanduser()) if is_home_path else subset

    source = Path(subset).expanduser() if is_home_path else Path(subset)
    # SWE-bench also treats these file suffixes as local when the file is
    # missing. Do not let an unrelated file in output_dir fulfill the request.
    is_local = (
        is_home_path
        or source.is_absolute()
        or source.exists()
        or source.suffix in _LOCAL_DATASET_SUFFIXES
        or subset.startswith(("./", "../", f".{os.sep}", f"..{os.sep}"))
    )
    return str(source.resolve()) if is_local else subset
