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
from pathlib import Path

from swe_runner.common.dataset_registry import expand_home_path, resolve_dataset_source


def local_split_path(source: Path, split: str) -> Path | None:
    """Match SWE-bench's explicit split lookup before Datasets discovery."""
    if not source.is_dir() or Path(split).name != split or split == "..":
        return None
    parquet = source / f"{split}.parquet"
    if parquet.is_file():
        return parquet
    saved = source / split
    return saved if (saved / "dataset_info.json").is_file() else None


def require_local_dataset_path(dataset: Path) -> Path:
    """Reject a missing local dataset path before reading rows or opening logs."""
    if not dataset.exists() and not glob.has_magic(str(dataset)):
        raise ValueError(f"Local dataset path not found: {dataset}")
    return dataset


def _is_broken_symlink(path: Path) -> bool:
    return path.is_symlink() and not path.exists()


def local_dataset_files(subset: str, split: str) -> list[Path]:
    """Return explicit local inputs without triggering automatic discovery."""
    dataset = Path(resolve_dataset_source(subset, anchor_local=True))
    if not dataset.is_absolute():
        return []
    if not _is_broken_symlink(expand_home_path(subset)):
        require_local_dataset_path(dataset)
    selected = local_split_path(dataset, split)
    if selected is None:
        return [dataset]
    if selected.is_file():
        return [selected]

    # Follow the saved split's manifest without loading rows or scanning
    # unrelated splits and stale shards in the same directory.
    state = selected / "state.json"
    try:
        manifest = json.loads(state.read_text(encoding="utf-8"))
        shards = [selected / item["filename"] for item in manifest["_data_files"]]
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError(f"Cannot check --subset split files in {state}: {exc}") from exc
    return [state, selected / "dataset_info.json", *shards]
