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

"""Split-name validation for local SWE dataset lookup."""

from __future__ import annotations

from pathlib import Path

import pytest

from swe_runner.common.dataset_splits import local_dataset_files, local_split_path


INVALID_SPLITS = [
    "",
    " ",
    " test",
    "test ",
    ".",
    "..",
    "../escape",
    "a/b",
    "a\\b",
    "..\\escape",
    "C:test",
    "test\x00name",
    "test\nname",
    "test\rname",
]


def _source_with_parquet(tmp_path: Path, name: str) -> Path:
    source = tmp_path / "dataset"
    source.mkdir()
    if "\x00" in name:
        return source
    parquet = source / f"{name}.parquet"
    parquet.parent.mkdir(parents=True, exist_ok=True)
    parquet.write_bytes(b"parquet")
    return source


def _source_with_saved_split(tmp_path: Path, name: str) -> Path:
    source = tmp_path / "dataset"
    source.mkdir()
    if "\x00" in name:
        return source
    saved = source / name
    saved.mkdir(parents=True, exist_ok=True)
    (saved / "dataset_info.json").write_text("{}", encoding="utf-8")
    return source


@pytest.mark.parametrize("split", INVALID_SPLITS)
def test_invalid_split_names_never_select_parquet_files(tmp_path: Path, split: str) -> None:
    source = _source_with_parquet(tmp_path, split)
    assert local_split_path(source, split) is None
    assert local_dataset_files(str(source), split) == [source]


@pytest.mark.parametrize("split", INVALID_SPLITS)
def test_invalid_split_names_never_select_saved_split_directories(tmp_path: Path, split: str) -> None:
    source = _source_with_saved_split(tmp_path, split)
    assert local_split_path(source, split) is None
    assert local_dataset_files(str(source), split) == [source]


def test_empty_split_does_not_match_hidden_parquet_file(tmp_path: Path) -> None:
    source = tmp_path / "dataset"
    source.mkdir()
    hidden = source / ".parquet"
    hidden.write_bytes(b"parquet")
    assert local_split_path(source, "") is None
    files = local_dataset_files(str(source), "")
    assert files == [source]
    for path in files:
        assert path != hidden


@pytest.mark.parametrize("split", ["test", "dev", "train", "custom_split-1"])
def test_valid_split_names_keep_parquet_lookup(tmp_path: Path, split: str) -> None:
    source = _source_with_parquet(tmp_path, split)
    expected = source / f"{split}.parquet"
    assert local_split_path(source, split) == expected
    files = local_dataset_files(str(source), split)
    assert files == [expected]
    for path in files:
        assert path.is_relative_to(source)


@pytest.mark.parametrize("split", ["test", "dev", "validation"])
def test_valid_split_names_keep_saved_directory_lookup(tmp_path: Path, split: str) -> None:
    source = _source_with_saved_split(tmp_path, split)
    expected = source / split
    assert local_split_path(source, split) == expected
    state = expected / "state.json"
    state.write_text('{"_data_files": []}', encoding="utf-8")
    files = local_dataset_files(str(source), split)
    assert files == [state, expected / "dataset_info.json"]


def test_saved_directory_without_dataset_info_is_not_selected(tmp_path: Path) -> None:
    source = tmp_path / "dataset"
    saved = source / "test"
    saved.mkdir(parents=True)
    assert local_split_path(source, "test") is None
    assert local_dataset_files(str(source), "test") == [source]


def test_non_directory_source_never_matches_split(tmp_path: Path) -> None:
    dataset = tmp_path / "cases.jsonl"
    dataset.write_text("{}\n", encoding="utf-8")
    for split in ("test", "", "..", "a/b"):
        assert local_split_path(dataset, split) is None
    assert local_dataset_files(str(dataset), "test") == [dataset]


def test_repeated_invalid_split_lookups_never_change_source(tmp_path: Path) -> None:
    source = _source_with_parquet(tmp_path, "test")
    before = sorted(path.name for path in source.iterdir())
    for split in INVALID_SPLITS:
        if local_split_path(source, split) is not None:
            raise AssertionError(split)
        if local_dataset_files(str(source), split) != [source]:
            raise AssertionError(split)
    assert sorted(path.name for path in source.iterdir()) == before


def test_valid_split_lookup_ignores_other_split_files(tmp_path: Path) -> None:
    source = tmp_path / "dataset"
    source.mkdir()
    names = ["train", "dev", "test"]
    for name in names:
        target = source / f"{name}.parquet"
        target.write_bytes(name.encode())
    for name in names:
        selected = local_split_path(source, name)
        if selected != source / f"{name}.parquet":
            raise AssertionError(name)
        for path in local_dataset_files(str(source), name):
            assert path.suffix == ".parquet"
