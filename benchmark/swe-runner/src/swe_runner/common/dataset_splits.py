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

"""Identify local SWE split files before reading rows or opening output files."""

from __future__ import annotations

import glob
import json
import unicodedata
from pathlib import Path, PurePosixPath, PureWindowsPath

from swe_runner.common.dataset_json import unique_fields
from swe_runner.common.dataset_registry import expand_home_path, resolve_dataset_source


def _has_control_chars(value: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _valid_split_name(split: str) -> bool:
    if not isinstance(split, str) or not split or split.strip() != split or split in {".", ".."}:
        return False
    if _has_control_chars(split) or "/" in split or "\\" in split:
        return False
    posix = PurePosixPath(split)
    windows = PureWindowsPath(split)
    if posix.name != split or windows.name != split or windows.drive or windows.root:
        return False
    return Path(split).name == split


def _has_unsafe_segments(filename: str) -> bool:
    posix = PurePosixPath(filename)
    if not posix.parts:
        return True
    for part in posix.parts:
        if part in {"", ".", ".."}:
            return True
    return posix.as_posix() != filename


def _path_stays_inside(selected: Path, target: Path) -> bool:
    resolved_selected = selected.resolve(strict=False)
    resolved_target = target.resolve(strict=False)
    if resolved_target == resolved_selected:
        return False
    return resolved_target.is_relative_to(resolved_selected)


def _load_split_manifest(state: Path) -> list[object]:
    manifest = json.loads(
        state.read_text(encoding="utf-8"),
        object_pairs_hook=lambda pairs: unique_fields(pairs, "dataset state.json"),
    )
    if not isinstance(manifest, dict):
        raise ValueError("state.json must be an object")
    data_files = manifest.get("_data_files")
    if not isinstance(data_files, list):
        raise ValueError("state.json _data_files must be a list")
    return data_files


def _validated_shard_path(selected: Path, item: object) -> Path:
    if not isinstance(item, dict):
        raise ValueError("state.json _data_files entries must be objects")
    filename = item.get("filename")
    if not isinstance(filename, str) or not filename or _has_control_chars(filename):
        raise ValueError("state.json _data_files filename must be a non-empty string without control characters")
    posix = PurePosixPath(filename)
    windows = PureWindowsPath(filename)
    if "\\" in filename or posix.is_absolute() or windows.is_absolute() or windows.drive or windows.root:
        raise ValueError(f"state.json _data_files filename must be relative: {filename!r}")
    if _has_unsafe_segments(filename):
        raise ValueError(f"state.json _data_files filename must stay inside the split directory: {filename!r}")
    target = selected / filename
    if not _path_stays_inside(selected, target):
        raise ValueError(f"state.json _data_files filename escapes the split directory: {filename!r}")
    return target


def local_split_path(source: Path, split: str) -> Path | None:
    """Match SWE-bench's explicit split lookup before Datasets discovery."""
    if not source.is_dir() or not _valid_split_name(split):
        return None
    parquet = source / f"{split}.parquet"
    if parquet.is_file():
        return parquet
    saved = source / split
    return saved if (saved / "dataset_info.json").is_file() else None


def require_local_dataset_path(dataset: Path) -> Path:
    """Reject a missing local dataset path before reading rows or opening logs."""
    if dataset.exists():
        return dataset
    # An existing directory such as cases[1] is a literal prefix. Only
    # pattern characters in the unresolved suffix can select missing rows.
    part = dataset
    while True:
        if glob.has_magic(part.name):
            return dataset
        if part.parent == part or part.parent.exists():
            raise ValueError(f"Local dataset path not found: {dataset}")
        part = part.parent


def _is_broken_symlink(path: Path) -> bool:
    return path.is_symlink() and not path.exists()


def discovered_split_files(dataset: Path, split: str) -> list[Path]:
    """Get local source paths before Datasets converts them to cached Arrow files."""
    from datasets import load_dataset_builder
    from datasets.data_files import EmptyDatasetError
    from datasets.exceptions import DatasetsError

    try:
        files = load_dataset_builder(str(dataset)).config.data_files or {}
        # A split expression can draw rows from more than one named split.
        groups = [files[split]] if split in files else files.values()
        return [Path(path) for group in groups for path in group if Path(path).is_absolute()]
    except EmptyDatasetError:
        return []  # No local files to protect. Leave loading errors to the reader.
    except (DatasetsError, OSError, TypeError, ValueError) as exc:
        raise ValueError(f"Cannot check --subset source files in {dataset}: {exc}") from exc


def local_dataset_files(subset: str, split: str) -> list[Path]:
    """Return local inputs without materializing a dataset."""
    dataset = Path(resolve_dataset_source(subset, anchor_local=True))
    if not dataset.is_absolute():
        return []
    if _is_broken_symlink(expand_home_path(subset)):
        raise ValueError(f"Dataset subset is a broken symlink: {subset!r}")
    require_local_dataset_path(dataset)
    selected = local_split_path(dataset, split)
    if selected is None:
        return discovered_split_files(dataset, split) if dataset.is_dir() else [dataset]
    if selected.is_file():
        return [selected]

    # Follow the saved split's manifest without loading rows or scanning
    # unrelated splits and stale shards in the same directory.
    state = selected / "state.json"
    try:
        data_files = _load_split_manifest(state)
        shards = [_validated_shard_path(selected, item) for item in data_files]
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError(f"Cannot check --subset split files in {state}: {exc}") from exc
    return [state, selected / "dataset_info.json", *shards]
