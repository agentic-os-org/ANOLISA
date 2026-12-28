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

"""Dataset loading and filtering utilities."""

from __future__ import annotations

import glob
import logging
import os
import re
from pathlib import Path

import datasets as hf_datasets

from swe_runner.common.dataset_registry import DATASET_MAPPING, resolve_dataset_source
from swe_runner.common.models import DatasetConfig, SWEInstance
from swe_runner.common.path_validation import has_control_chars, resolve_directory_path, resolve_filesystem_path

logger = logging.getLogger(__name__)
_LOCAL_DATASET_SUFFIXES = frozenset({".json", ".jsonl", ".parquet"})


def _lexists(path: str) -> bool:
    try:
        os.lstat(path)
    except (OSError, ValueError):
        return False
    return True


def _dot_suffix_base(subset: str, dot_suffixes: tuple[str, ...]) -> str | None:
    for suffix in dot_suffixes:
        if subset.endswith(suffix):
            return subset[: -len(suffix)]
    return None


def check_run_dataset_alias(subset: str) -> None:
    """Built-in aliases always refer to the Hub, even inside a dataset checkout."""
    repo = DATASET_MAPPING.get(subset)
    if repo and Path(repo).is_dir():
        raise ValueError(
            f"Local directory {repo} shadows the Hub dataset for --subset {subset}. "
            f"Run from another directory or select the local copy with --subset ./{repo}."
        )


def _resolve_dataset_load_path(subset: str) -> str:
    if not isinstance(subset, str):
        raise ValueError("Dataset subset must be a non-empty string without control characters")
    if has_control_chars(subset):
        raise ValueError(f"Dataset subset must not contain control characters: {subset!r}")
    if not subset.strip():
        raise ValueError("Dataset subset must be a non-empty string without control characters")
    if subset in DATASET_MAPPING:
        check_run_dataset_alias(subset)
        return resolve_dataset_source(subset)
    seps = tuple(sep for sep in (os.sep, os.altsep) if sep)
    local_prefixes = tuple(f"{dot}{sep}" for dot in (".", "..") for sep in seps)
    dot_suffixes = tuple(f"{sep}{dot}" for dot in (".", "..") for sep in seps)
    dot_base = _dot_suffix_base(subset, dot_suffixes)
    raw_path = Path(subset)
    is_local = (
        subset.startswith("~")
        or subset in {".", ".."}
        or subset.startswith(local_prefixes)
        or raw_path.is_absolute()
        or subset.endswith(seps)
        or dot_base is not None
        or raw_path.suffix in _LOCAL_DATASET_SUFFIXES
        or _lexists(subset)
    )
    if not is_local:
        return resolve_dataset_source(subset)
    if dot_base is not None:
        if dot_base:
            resolve_directory_path(dot_base, label="dataset subset")
        return str(resolve_directory_path(subset, label="dataset subset"))
    return str(resolve_filesystem_path(subset, label="dataset subset"))


def _load_split(path: str, split: str) -> hf_datasets.Dataset:
    source = Path(path)
    # Match SWE-bench before Datasets can infer a different split name
    # (e.g. validation for dev) or prefer an older Arrow copy.
    if source.is_dir() and Path(split).name == split and split != "..":
        parquet = source / f"{split}.parquet"
        if parquet.is_file():
            path = str(parquet)
        elif (source / split / "dataset_info.json").is_file():
            return hf_datasets.load_from_disk(str(source / split))

    if path.endswith((".json", ".jsonl", ".parquet")) and Path(path).is_file():
        # The file supplies the requested split. Datasets expands glob patterns.
        reader = hf_datasets.Dataset.from_parquet if path.endswith(".parquet") else hf_datasets.Dataset.from_json
        return reader(glob.escape(path), split=split)
    return hf_datasets.load_dataset(path, split=split)


def load_dataset(config: DatasetConfig) -> list[SWEInstance]:
    if not isinstance(config.split, str):
        raise ValueError("Dataset split must be a non-empty string without control characters")
    if has_control_chars(config.split):
        raise ValueError(f"Dataset split must not contain control characters: {config.split!r}")
    if not config.split.strip():
        raise ValueError("Dataset split must be a non-empty string without control characters")
    path = _resolve_dataset_load_path(config.subset)
    logger.info(
        "DATASET_LOAD_START instance=global subset=%s resolved_path=%s split=%s",
        config.subset,
        path,
        config.split,
    )
    ds = _load_split(path, config.split)
    instances = [SWEInstance.from_dataset_row(row) for row in ds]
    logger.info("DATASET_LOAD_DONE instance=global raw_instances=%s path=%s", len(instances), path)
    filtered = filter_instances(instances, config)
    logger.info(
        "DATASET_FILTER_DONE instance=global filtered_instances=%s raw_instances=%s",
        len(filtered),
        len(instances),
    )
    return filtered


def filter_instances(instances: list[SWEInstance], config: DatasetConfig) -> list[SWEInstance]:
    """Apply filters to a list of SWEInstance objects.

    Filters are applied in order:
    1. instance_ids — keep only matching IDs
    2. filter_regex — keep only IDs matching the regex
    3. slice_range — slice the result list

    Args:
        instances: Unfiltered list of instances.
        config: Dataset configuration with filter settings.

    Returns:
        Filtered list of instances.
    """
    result = list(instances)
    logger.info(
        "FILTER_START instance=global total=%s instance_ids=%s filter_regex=%s slice_range=%s",
        len(result),
        len(config.instance_ids) if config.instance_ids else 0,
        config.filter_regex,
        config.slice_range,
    )

    if config.instance_ids:
        id_set = set(config.instance_ids)
        result = [i for i in result if i.instance_id in id_set]
        logger.info("FILTER_INSTANCE_IDS instance=global remaining=%s requested=%s", len(result), len(id_set))

    if config.filter_regex:
        pattern = re.compile(config.filter_regex)
        result = [i for i in result if pattern.search(i.instance_id)]
        logger.info("FILTER_REGEX instance=global remaining=%s pattern=%s", len(result), config.filter_regex)

    slice_tuple = config.get_slice()
    if slice_tuple is not None:
        start, end = slice_tuple
        open_ended = (
            end == -1
            and config.slice_range is not None
            and config.slice_range.endswith(":")
        )
        result = result[start:] if open_ended else result[start:end]
        logger.info("FILTER_SLICE instance=global remaining=%s start=%s end=%s", len(result), start, end)

    logger.info("FILTER_END instance=global remaining=%s", len(result))
    return result
