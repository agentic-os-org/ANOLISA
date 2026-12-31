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
import hashlib
import logging
import os
import re
from collections.abc import Iterable, Iterator, Sequence
from itertools import islice
from pathlib import Path

import datasets as hf_datasets

from swe_runner.common.dataset_json import iter_dataset_json
from swe_runner.common.dataset_registry import DATASET_MAPPING, resolve_dataset_source
from swe_runner.common.dataset_splits import local_split_path, require_local_dataset_path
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
    selected = local_split_path(source, split)
    if selected is not None:
        if selected.is_dir():
            return hf_datasets.load_from_disk(str(selected))
        path = str(selected)

    if path.endswith((".json", ".jsonl", ".parquet")):
        source_file = Path(path)
        if source_file.is_file():
            # The file supplies the requested split. Datasets expands glob patterns.
            if path.endswith(".parquet"):
                return hf_datasets.Dataset.from_parquet(glob.escape(path), split=split)
            # Hash the input while checking for duplicate keys. Datasets can otherwise
            # reuse an old Arrow table when a replacement preserves the file's mtime.
            digest = hashlib.sha256()
            for _ in iter_dataset_json(source_file, update=digest.update):
                pass
            return hf_datasets.Dataset.from_json(glob.escape(path), split=split, hash=digest.hexdigest())
        if not source_file.exists():
            require_local_dataset_path(source_file)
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
    if _can_project_ids(ds):
        total = len(ds)
        instances = None
    else:
        instances = [SWEInstance.from_dataset_row(row) for row in ds]
        total = len(instances)
    logger.info("DATASET_LOAD_DONE instance=global raw_instances=%s path=%s", total, path)
    if instances is None:
        positions = _filter_positions(_dataset_ids(ds), total, config)
        filtered = list(_selected_instances(ds, positions))
    else:
        filtered = filter_instances(instances, config)
    logger.info("DATASET_FILTER_DONE instance=global filtered_instances=%s raw_instances=%s", len(filtered), total)
    return filtered


def _can_project_ids(ds: hf_datasets.Dataset) -> bool:
    """Only skip rows that already satisfy the instance's string field contract."""
    if not isinstance(ds, hf_datasets.Dataset) or ds.format["type"] is not None:
        return False
    features = ds.features
    if set(ds.format["columns"]) != set(features):
        return False
    for name, field in SWEInstance.model_fields.items():
        if name not in features:
            if field.is_required():
                return False
            continue
        feature = features[name]
        if not isinstance(feature, hf_datasets.Value) or feature.dtype not in {"string", "large_string", "null"}:
            return False
        if field.is_required() and ds.data.column(name).null_count:
            return False
    return True


def _dataset_ids(ds: hf_datasets.Dataset) -> Iterator[str]:
    # Read logical rows, including any existing selection or reordering.
    for batch in ds.select_columns("instance_id").iter(batch_size=1024):
        yield from batch["instance_id"]


def _selected_instances(ds: hf_datasets.Dataset, positions: Sequence[int]) -> Iterator[SWEInstance]:
    # Gather bounded batches of full rows. This also avoids building a
    # second Arrow index for a selection that we only traverse once.
    for start in range(0, len(positions), 128):
        batch = ds[positions[start : start + 128]]
        for i in range(len(batch["instance_id"])):
            yield SWEInstance.from_dataset_row({name: values[i] for name, values in batch.items()})


def filter_instances(instances: list[SWEInstance], config: DatasetConfig) -> list[SWEInstance]:
    """Apply the same selection to an already materialized list."""
    positions = _filter_positions((i.instance_id for i in instances), len(instances), config)
    return [instances[i] for i in positions]


def _filter_positions(ids: Iterable[str], total: int, config: DatasetConfig) -> Sequence[int]:
    """Keep dataset order and duplicate IDs. Slice only after both ID filters."""
    logger.info(
        "FILTER_START instance=global total=%s instance_ids=%s filter_regex=%s slice_range=%s",
        total,
        len(config.instance_ids) if config.instance_ids else 0,
        config.filter_regex,
        config.slice_range,
    )
    positions: Sequence[int] = range(total)
    slice_tuple = config.get_slice()
    if config.instance_ids or config.filter_regex:
        requested = set(config.instance_ids) if config.instance_ids else None
        pattern = re.compile(config.filter_regex) if config.filter_regex else None
        by_id = 0

        def matching_positions() -> Iterator[int]:
            nonlocal by_id
            for index, instance_id in enumerate(ids):
                if requested is not None and instance_id not in requested:
                    continue
                by_id += 1
                if pattern is None or pattern.search(instance_id):
                    yield index

        if slice_tuple is not None and min(slice_tuple) >= 0:
            # Later matches cannot change this window. Cap the stop at the
            # dataset size because islice, unlike list slicing, takes ssize_t.
            start, end = slice_tuple
            stop = min(total, end)
            positions = list(islice(matching_positions(), start, stop)) if start < stop else []
            logger.info("FILTER_SLICE instance=global remaining=%s start=%s end=%s", len(positions), start, end)
            slice_tuple = None
        else:
            # Only a full scan can report totals for the intermediate filters.
            positions = list(matching_positions())
            if requested is not None:
                logger.info("FILTER_INSTANCE_IDS instance=global remaining=%s requested=%s", by_id, len(requested))
            if pattern is not None:
                logger.info("FILTER_REGEX instance=global remaining=%s pattern=%s", len(positions), config.filter_regex)

    if slice_tuple is not None:
        start, end = slice_tuple
        open_ended = end == -1 and config.slice_range is not None and config.slice_range.endswith(":")
        positions = positions[start:] if open_ended else positions[start:end]
        logger.info("FILTER_SLICE instance=global remaining=%s start=%s end=%s", len(positions), start, end)

    logger.info("FILTER_END instance=global remaining=%s", len(positions))
    return positions
