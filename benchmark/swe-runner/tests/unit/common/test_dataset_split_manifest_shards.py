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

"""Manifest shard validation for saved local SWE dataset splits."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from swe_runner.common.dataset_splits import local_dataset_files


INVALID_SHARDS = [
    "../outside.arrow",
    "../../etc/passwd",
    "sub/../../escape.arrow",
    "/etc/passwd",
    "/tmp/shard.arrow",
    "C:escape.arrow",
    "C:/escape.arrow",
    "\\\\server\\share.arrow",
    "..\\escape.arrow",
    "sub//shard.arrow",
    "./shard.arrow",
    "sub/./shard.arrow",
    "sub/",
    ".",
    "..",
    "bad\x00.arrow",
    "bad\n.arrow",
    "bad\r.arrow",
    "bad\t.arrow",
]


def _saved_split(tmp_path: Path, entries: object) -> tuple[Path, Path]:
    source = tmp_path / "dataset"
    selected = source / "test"
    selected.mkdir(parents=True)
    (selected / "dataset_info.json").write_text("{}", encoding="utf-8")
    state = selected / "state.json"
    state.write_text(json.dumps({"_data_files": entries}), encoding="utf-8")
    return selected, state


def _assert_manifest_rejected(tmp_path: Path, entries: object) -> None:
    selected, state = _saved_split(tmp_path, entries)
    with pytest.raises(ValueError, match="Cannot check --subset split files") as error:
        local_dataset_files(str(selected.parent), "test")
    assert str(state) in str(error.value)
    assert "filename" in str(error.value) or "_data_files" in str(error.value)


@pytest.mark.parametrize("filename", INVALID_SHARDS)
def test_manifest_rejects_unsafe_shard_filenames(tmp_path: Path, filename: str) -> None:
    _assert_manifest_rejected(tmp_path, [{"filename": filename}])


@pytest.mark.parametrize(
    "entry",
    [
        None,
        "shard.arrow",
        42,
        ["shard.arrow"],
        {},
        {"filename": None},
        {"filename": ""},
        {"filename": 7},
        {"filename": ["shard.arrow"]},
        {"filename": "bad\x00.arrow"},
    ],
)
def test_manifest_rejects_malformed_shard_entries(tmp_path: Path, entry: object) -> None:
    _assert_manifest_rejected(tmp_path, [entry])


@pytest.mark.parametrize("entries", [None, "shards", 3, {"filename": "shard.arrow"}])
def test_manifest_rejects_non_list_data_files(tmp_path: Path, entries: object) -> None:
    _assert_manifest_rejected(tmp_path, entries)


def test_manifest_keeps_nested_relative_shards_inside_split(tmp_path: Path) -> None:
    names = ["data-00000.arrow", "nested/data-00001.arrow", "nested/deeper/data-2.arrow"]
    selected, state = _saved_split(tmp_path, [{"filename": name} for name in names])
    for name in names:
        target = selected / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"shard")
    files = local_dataset_files(str(selected.parent), "test")
    assert files[0] == state
    assert files[1] == selected / "dataset_info.json"
    assert files[2:] == [selected / name for name in names]
    for path in files:
        assert path.is_relative_to(selected)
        assert path.exists()


def test_manifest_allows_symlink_that_stays_inside_split(tmp_path: Path) -> None:
    selected, _ = _saved_split(tmp_path, [{"filename": "alias.arrow"}])
    target = selected / "data.arrow"
    target.write_bytes(b"shard")
    (selected / "alias.arrow").symlink_to(target)
    files = local_dataset_files(str(selected.parent), "test")
    assert files[-1] == selected / "alias.arrow"
    assert files[-1].resolve() == target.resolve()
    for path in files:
        assert path.resolve().is_relative_to(selected.resolve())


def test_manifest_rejects_duplicate_json_fields(tmp_path: Path) -> None:
    selected, state = _saved_split(tmp_path, [{"filename": "first.arrow"}])
    state.write_text(
        '{"_data_files": [{"filename": "first.arrow"}], '
        '"_data_files": [{"filename": "second.arrow"}]}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Duplicate JSON key '_data_files'"):
        local_dataset_files(str(selected.parent), "test")


def test_manifest_rejects_symlink_escaping_split(tmp_path: Path) -> None:
    selected, _ = _saved_split(tmp_path, [{"filename": "leak.arrow"}])
    outside = tmp_path / "outside.arrow"
    outside.write_bytes(b"secret")
    (selected / "leak.arrow").symlink_to(outside)
    with pytest.raises(ValueError, match="escapes the split directory"):
        local_dataset_files(str(selected.parent), "test")


def test_manifest_rejects_parent_symlink_escaping_split(tmp_path: Path) -> None:
    selected, _ = _saved_split(tmp_path, [{"filename": "nested/shard.arrow"}])
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (outside / "shard.arrow").write_bytes(b"secret")
    (selected / "nested").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes the split directory"):
        local_dataset_files(str(selected.parent), "test")


def test_manifest_invalid_json_and_missing_state_are_reported(tmp_path: Path) -> None:
    selected = tmp_path / "dataset" / "test"
    selected.mkdir(parents=True)
    (selected / "dataset_info.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot check --subset split files"):
        local_dataset_files(str(selected.parent), "test")
    (selected / "state.json").write_text("not json", encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot check --subset split files"):
        local_dataset_files(str(selected.parent), "test")


def test_manifest_rejects_entry_with_extra_non_filename_data_but_keeps_valid(tmp_path: Path) -> None:
    selected, state = _saved_split(
        tmp_path,
        [{"filename": "data-0.arrow", "size": 12, "checksum": "abc"}],
    )
    (selected / "data-0.arrow").write_bytes(b"shard")
    files = local_dataset_files(str(selected.parent), "test")
    assert files == [state, selected / "dataset_info.json", selected / "data-0.arrow"]
    for path in files:
        assert path.name in {"state.json", "dataset_info.json", "data-0.arrow"}


def test_manifest_preserves_shard_order_and_duplicate_names(tmp_path: Path) -> None:
    names = ["b.arrow", "a.arrow", "b.arrow"]
    selected, _ = _saved_split(tmp_path, [{"filename": name} for name in names])
    for name in names:
        (selected / name).write_bytes(b"shard")
    files = local_dataset_files(str(selected.parent), "test")
    assert files[2:] == [selected / name for name in names]
    for path in files[2:]:
        if not path.is_relative_to(selected):
            raise AssertionError(path)


def test_manifest_rejects_mixed_valid_and_invalid_entries(tmp_path: Path) -> None:
    entries = [{"filename": "ok.arrow"}, {"filename": "../escape.arrow"}]
    selected, _ = _saved_split(tmp_path, entries)
    (selected / "ok.arrow").write_bytes(b"shard")
    with pytest.raises(ValueError, match="Cannot check --subset split files"):
        local_dataset_files(str(selected.parent), "test")
    for entry in entries:
        if not isinstance(entry, dict):
            raise AssertionError(entry)


def test_manifest_allows_symlink_chain_inside_split(tmp_path: Path) -> None:
    selected, _ = _saved_split(tmp_path, [{"filename": "final.arrow"}])
    target = selected / "data.arrow"
    target.write_bytes(b"shard")
    middle = selected / "middle.arrow"
    middle.symlink_to(target)
    (selected / "final.arrow").symlink_to(middle)
    files = local_dataset_files(str(selected.parent), "test")
    assert files[-1].resolve() == target.resolve()
    for path in files:
        if not path.resolve().is_relative_to(selected.resolve()):
            raise AssertionError(path)


def test_manifest_rejects_empty_filename_before_path_join(tmp_path: Path) -> None:
    selected, state = _saved_split(tmp_path, [{"filename": ""}])
    try:
        local_dataset_files(str(selected.parent), "test")
    except ValueError as error:
        assert "filename" in str(error)
        assert str(state) in str(error)
    else:
        raise AssertionError("empty filename was accepted")
