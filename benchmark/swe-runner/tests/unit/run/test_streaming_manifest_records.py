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

"""Keep provenance hashes identical while bounding file-content memory."""

from __future__ import annotations

import hashlib
import json
import os
import tracemalloc
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.run.io import manifest_records
from swe_runner.run.io.manifest_records import directory_tree_record, file_record


@pytest.mark.parametrize("data", [b"", b"fixture", bytes(range(256)) * 513])
def test_file_digest_and_size_match_reference(tmp_path, data):
    path = tmp_path / "input.bin"
    path.write_bytes(data)
    assert file_record(path) == {
        "path": str(path),
        "exists": True,
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }


def test_directory_fingerprint_keeps_canonical_order_and_records(tmp_path):
    root = tmp_path / "profile"
    (root / "nested").mkdir(parents=True)
    (root / "nested/b.bin").write_bytes(b"binary\x00content")
    (root / "a.txt").write_bytes(b"alpha")
    expected = [
        {"path": "a.txt", "sha256": hashlib.sha256(b"alpha").hexdigest(), "bytes": 5},
        {"path": "nested/b.bin", "sha256": hashlib.sha256(b"binary\x00content").hexdigest(), "bytes": 14},
    ]
    canonical = json.dumps(expected, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    assert directory_tree_record(root) == {
        "path": str(root),
        "exists": True,
        "file_count": 2,
        "sha256": hashlib.sha256(canonical).hexdigest(),
        "files": expected,
    }


@pytest.mark.parametrize("tree", [False, True])
def test_manifest_hashing_does_not_bulk_read_contents(tmp_path, monkeypatch, tree):
    path = tmp_path / "input.bin"
    path.write_bytes(b"fixture")

    def forbidden(*args, **kwargs):
        pytest.fail("Manifest hashing must stream file content")

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    record = directory_tree_record(tmp_path) if tree else file_record(path)
    assert record["exists"] is True


@pytest.mark.parametrize("tree", [False, True])
def test_large_file_has_bounded_hashing_memory(tmp_path, tree):
    path = tmp_path / "input.bin"
    path.write_bytes(b"x" * (4 * 1024 * 1024))
    tracemalloc.start()
    try:
        record = directory_tree_record(tmp_path) if tree else file_record(path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1_000_000, f"4MiB source content retained {peak} bytes"
    item = record["files"][0] if tree else record
    assert item["bytes"] == 4 * 1024 * 1024


def test_missing_and_nonfile_inputs_keep_the_existing_shape(tmp_path):
    assert file_record(None) == {"path": None, "exists": False}
    assert directory_tree_record(None) == {"path": None, "exists": False}
    assert file_record(tmp_path) == {"path": str(tmp_path), "exists": False}
    missing = tmp_path / "missing"
    assert file_record(missing) == {"path": str(missing), "exists": False}


def test_read_failure_still_propagates_and_closes_handle(tmp_path, monkeypatch):
    path = tmp_path / "input.bin"
    path.write_bytes(b"fixture")
    original = Path.open
    observed = []

    class Broken:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            observed.append("closed")

        def read(self, *args):
            raise OSError("fixture read failure")

    monkeypatch.setattr(
        Path,
        "open",
        lambda candidate, *args, **kwargs: Broken() if candidate == path else original(candidate, *args, **kwargs),
    )
    with pytest.raises(OSError, match="fixture read failure"):
        file_record(path)
    assert observed == ["closed"]


@pytest.mark.parametrize("target_kind", ["file", "directory", "missing"])
def test_file_record_does_not_follow_linked_entries(tmp_path, target_kind):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "value"
    target.write_text("external", encoding="utf-8")
    link = tmp_path / "linked"
    if target_kind == "file":
        link.symlink_to(target)
    elif target_kind == "directory":
        link.symlink_to(outside, target_is_directory=True)
    else:
        link.symlink_to(tmp_path / "gone")

    record = file_record(link)

    assert record == {"path": str(link), "exists": False}
    assert "sha256" not in record and "bytes" not in record
    for field in ("sha256", "bytes"):
        assert field not in record
    assert link.is_symlink()
    assert target.read_text(encoding="utf-8") == "external"
    assert directory_tree_record(tmp_path)["file_count"] == 1


def test_file_record_hides_lstat_permission_errors(tmp_path, monkeypatch):
    path = tmp_path / "restricted"
    path.write_bytes(b"fixture")
    original = Path.lstat

    def denied(candidate):
        if candidate == path:
            raise PermissionError("fixture permission failure")
        return original(candidate)

    monkeypatch.setattr(Path, "lstat", denied)

    assert file_record(path) == {"path": str(path), "exists": False}
    assert path.exists()
    assert path.read_bytes() == b"fixture"
    for field in ("sha256", "bytes"):
        assert field not in file_record(path)


def test_digest_rejects_entry_replacement_after_open(tmp_path):
    path = tmp_path / "input.bin"
    path.write_bytes(b"fixture")
    expected = path.stat()

    with patch.object(manifest_records, "_same_regular_file", return_value=False):
        with pytest.raises(OSError, match="not a regular file"):
            manifest_records._file_digest_and_size(path)

    assert path.stat().st_ino == expected.st_ino
    assert path.read_bytes() == b"fixture"
    assert file_record(path)["exists"] is True
    assert file_record(path)["bytes"] == len(b"fixture")


def test_digest_still_reports_the_original_content_for_each_regular_file(tmp_path):
    paths = []
    for name, content in (("empty", b""), ("one", b"1"), ("many", b"abc" * 4097)):
        path = tmp_path / name
        path.write_bytes(content)
        paths.append((path, content))

    for path, content in paths:
        record = file_record(path)
        if content:
            assert record["bytes"] == len(content)
            assert record["sha256"] == hashlib.sha256(content).hexdigest()
            digest, size = manifest_records._file_digest_and_size(path)
            assert digest == record["sha256"]
            assert size == record["bytes"]
        else:
            assert record["bytes"] == 0
            assert record["sha256"] == hashlib.sha256(b"").hexdigest()
            assert manifest_records._file_digest_and_size(path) == (record["sha256"], 0)


def _assert_regular_record(path: Path, content: bytes) -> None:
    record = file_record(path)
    expected = hashlib.sha256(content).hexdigest()
    assert record["path"] == str(path)
    assert record["exists"] is True
    assert record["bytes"] == len(content)
    assert record["sha256"] == expected
    assert set(record) == {"path", "exists", "sha256", "bytes"}


def _assert_absent_record(path: Path) -> None:
    record = file_record(path)
    assert record["path"] == str(path)
    assert record["exists"] is False
    assert set(record) == {"path", "exists"}
    for field in ("sha256", "bytes"):
        assert field not in record


def _check_file_record_contract_covers_empty_text_binary_and_unicode(tmp_path):
    cases = {
        "empty": b"",
        "text": b"line one\nline two\n",
        "binary": bytes(range(256)),
        "unicode": "模型\n".encode("utf-8"),
    }
    for name, content in cases.items():
        path = tmp_path / name
        path.write_bytes(content)
        _assert_regular_record(path, content)
        if name == "binary":
            assert path.stat().st_size == 256
        elif name == "unicode":
            assert path.read_text(encoding="utf-8") == "模型\n"
        else:
            assert path.read_bytes() == content


def _check_file_record_contract_omits_every_non_regular_shape(tmp_path):
    directory = tmp_path / "directory"
    directory.mkdir()
    missing = tmp_path / "missing"
    broken = tmp_path / "broken"
    broken.symlink_to(missing)
    linked_directory = tmp_path / "linked-directory"
    linked_directory.symlink_to(directory, target_is_directory=True)
    linked_file = tmp_path / "linked-file"
    source = tmp_path / "source"
    source.write_bytes(b"source")
    linked_file.symlink_to(source)

    for candidate in (directory, missing, broken, linked_directory, linked_file):
        _assert_absent_record(candidate)
        if candidate.is_symlink():
            assert candidate.lstat().st_mode != source.stat().st_mode


def test_file_record_contract_helpers_cover_regular_and_linked_inputs(tmp_path):
    regular_root = tmp_path / "regular"
    links_root = tmp_path / "links"
    regular_root.mkdir()
    links_root.mkdir()
    _check_file_record_contract_covers_empty_text_binary_and_unicode(regular_root)
    _check_file_record_contract_omits_every_non_regular_shape(links_root)
    regular_files = sorted(path.name for path in regular_root.iterdir())
    assert regular_files == ["binary", "empty", "text", "unicode"]
    link_entries = sorted(path.name for path in links_root.iterdir())
    assert link_entries == ["broken", "directory", "linked-directory", "linked-file", "source"]
    for name in regular_files:
        assert (regular_root / name).is_file()
    assert not (links_root / "broken").is_file()
    assert not (links_root / "linked-directory").is_file()
    assert (links_root / "source").read_bytes() == b"source"
    assert (links_root / "linked-file").is_symlink()
    assert (links_root / "directory").is_dir()
    assert not (links_root / "missing").exists()
    assert len(regular_files) == 4
    assert len(link_entries) == 5
    assert all(name for name in regular_files + link_entries)

def test_digest_helper_rejects_linked_and_non_regular_entries(tmp_path):
    target = tmp_path / "target.bin"
    target.write_bytes(b"fixture")
    link = tmp_path / "link.bin"
    link.symlink_to(target)
    directory = tmp_path / "directory"
    directory.mkdir()
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    for candidate in (link, directory, fifo):
        with pytest.raises(OSError, match="not a regular file"):
            manifest_records._file_digest_and_size(candidate)
        assert candidate.exists() or candidate.is_symlink()
    assert target.read_bytes() == b"fixture"


def test_file_record_accepts_regular_file_inside_linked_directory(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)
    for name in ("config.json", "nested.json"):
        content = ('{"name": "%s"}' % name).encode()
        (real / name).write_bytes(content)
        record = file_record(linked / name)
        assert record["exists"] is True
        assert record["bytes"] == len(content)
        assert record["sha256"] == hashlib.sha256(content).hexdigest()
        assert record["path"] == str(linked / name)


def test_file_record_omits_fifo_and_directory_entries(tmp_path):
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    directory = tmp_path / "directory"
    directory.mkdir()
    for candidate in (fifo, directory):
        record = file_record(candidate)
        assert record == {"path": str(candidate), "exists": False}
        assert candidate.exists()


def test_redacted_json_file_returns_none_for_non_regular_entries(tmp_path):
    directory = tmp_path / "directory.json"
    directory.mkdir()
    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)
    for candidate in (directory, fifo):
        assert manifest_records.redacted_json_file(candidate) is None
        assert candidate.exists()
