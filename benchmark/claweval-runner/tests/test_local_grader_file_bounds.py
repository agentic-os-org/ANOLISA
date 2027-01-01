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

"""Regression tests for local_grader_files containment and input validation."""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from ce_runner.sandbox import attach_local_grader_files


def _task_def(files: object) -> SimpleNamespace:
    return SimpleNamespace(local_grader_files=files)


def test_accepts_regular_files_and_preserves_original_keys(tmp_path: Path) -> None:
    task_dir = tmp_path / "task"
    (task_dir / "fixtures").mkdir(parents=True)
    (task_dir / "root.txt").write_bytes(b"root-data")
    (task_dir / "fixtures" / "expected..v1.json").write_bytes(b'{"ok": true}')

    snapshot: dict = {}
    attach_local_grader_files(
        snapshot,
        _task_def([
            "root.txt",
            "fixtures/expected..v1.json",
            "fixtures/./expected..v1.json",
            "optional_missing.txt",
            "fixtures/missing.bin",
        ]),
        str(task_dir),
    )

    assert sorted(snapshot) == [
        "local_file:fixtures/./expected..v1.json",
        "local_file:fixtures/expected..v1.json",
        "local_file:root.txt",
    ]
    assert snapshot["local_file:root.txt"] == {
        "encoding": "base64",
        "content": base64.b64encode(b"root-data").decode(),
    }
    assert (
        base64.b64decode(snapshot["local_file:fixtures/expected..v1.json"]["content"])
        == b'{"ok": true}'
    )


def test_accepts_tuple_and_skips_absent_or_empty_spec(tmp_path: Path) -> None:
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "ref.txt").write_bytes(b"tuple-ref")

    snapshot: dict = {}
    attach_local_grader_files(snapshot, SimpleNamespace(), str(task_dir))
    attach_local_grader_files(snapshot, _task_def(None), str(task_dir))
    attach_local_grader_files(snapshot, _task_def([]), str(task_dir))
    attach_local_grader_files(snapshot, _task_def(()), str(task_dir))
    assert snapshot == {}

    attach_local_grader_files(snapshot, _task_def(("ref.txt",)), str(task_dir))
    assert base64.b64decode(snapshot["local_file:ref.txt"]["content"]) == b"tuple-ref"


def test_rejects_relative_parent_traversal(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"TOP_SECRET")
    sibling = tmp_path / "task-other"
    sibling.mkdir()
    (sibling / "key.txt").write_bytes(b"SIBLING_SECRET")
    task_dir = tmp_path / "task"
    (task_dir / "sub").mkdir(parents=True)

    for rel_path in (
        "../secret.txt",
        "sub/../../secret.txt",
        "../task-other/key.txt",
        r"sub\..\..\secret.txt",
        "sub/..",
        "../missing.txt",
    ):
        snapshot: dict = {}
        with pytest.raises(ValueError):
            attach_local_grader_files(snapshot, _task_def([rel_path]), str(task_dir))
        assert snapshot == {}


def test_rejects_absolute_drive_unc_nul_and_blank_paths(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"TOP_SECRET")
    task_dir = tmp_path / "task"
    task_dir.mkdir()

    for bad_path in (
        str(secret.resolve()),
        "/etc/passwd",
        "//etc/passwd",
        r"C:\secret.txt",
        "C:secret.txt",
        r"\\server\share\secret.txt",
        r"\secret.txt",
        "ref.txt\x00.png",
        "",
        "   ",
        ".",
        "./",
    ):
        snapshot: dict = {}
        with pytest.raises(ValueError):
            attach_local_grader_files(snapshot, _task_def([bad_path]), str(task_dir))
        assert snapshot == {}


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_symlink_containment(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"TOP_SECRET")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "data.txt").write_bytes(b"OUTSIDE_DIR_SECRET")
    sibling_dir = tmp_path / "task_secret"
    sibling_dir.mkdir()
    (sibling_dir / "token.txt").write_bytes(b"PREFIX_BYPASS")

    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "real.txt").write_bytes(b"safe-content")
    (task_dir / "in_bounds_link.txt").symlink_to(task_dir / "real.txt")
    (task_dir / "escape_file.txt").symlink_to(secret)
    (task_dir / "escape_dir").symlink_to(outside_dir)
    (task_dir / "escape_prefix.txt").symlink_to(sibling_dir / "token.txt")
    (task_dir / "dangling_escape.txt").symlink_to(tmp_path / "nope.txt")
    (task_dir / "dangling_inside.txt").symlink_to(task_dir / "missing_target.txt")

    loop_a = task_dir / "loop_a.txt"
    loop_b = task_dir / "loop_b.txt"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)

    # Valid in-bounds symlink and dangling in-bounds symlink
    ok_snap: dict = {}
    attach_local_grader_files(
        ok_snap,
        _task_def(["in_bounds_link.txt", "dangling_inside.txt"]),
        str(task_dir),
    )
    assert list(ok_snap) == ["local_file:in_bounds_link.txt"]
    assert (
        base64.b64decode(ok_snap["local_file:in_bounds_link.txt"]["content"])
        == b"safe-content"
    )

    for bad_link in (
        "escape_file.txt",
        "escape_dir/data.txt",
        "escape_prefix.txt",
        "dangling_escape.txt",
        "loop_a.txt",
    ):
        snapshot: dict = {}
        with pytest.raises(ValueError):
            attach_local_grader_files(snapshot, _task_def([bad_link]), str(task_dir))
        assert snapshot == {}


def test_rejects_directory_entry(tmp_path: Path) -> None:
    task_dir = tmp_path / "task"
    (task_dir / "subdir").mkdir(parents=True)

    snapshot: dict = {}
    with pytest.raises(ValueError):
        attach_local_grader_files(snapshot, _task_def(["subdir"]), str(task_dir))
    assert snapshot == {}


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs unavailable")
def test_rejects_fifo_without_blocking(tmp_path: Path) -> None:
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    fifo_path = task_dir / "pipe.fifo"
    os.mkfifo(fifo_path)

    snapshot: dict = {}
    with pytest.raises(ValueError):
        attach_local_grader_files(snapshot, _task_def(["pipe.fifo"]), str(task_dir))
    assert snapshot == {}


@pytest.mark.parametrize(
    "bad_spec",
    [
        "file.txt",
        "",
        b"file.txt",
        {"path": "file.txt"},
        {"file.txt"},
        123,
        True,
    ],
)
def test_rejects_non_sequence_local_grader_files(
    tmp_path: Path, bad_spec: object
) -> None:
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "file.txt").write_bytes(b"data")

    snapshot: dict = {}
    with pytest.raises(ValueError):
        attach_local_grader_files(snapshot, _task_def(bad_spec), str(task_dir))
    assert snapshot == {}


@pytest.mark.parametrize(
    "bad_entry", [123, None, b"ref.txt", ["ref.txt"], {"p": "ref.txt"}]
)
def test_rejects_non_string_entry(tmp_path: Path, bad_entry: object) -> None:
    task_dir = tmp_path / "task"
    task_dir.mkdir()

    snapshot: dict = {}
    with pytest.raises(ValueError):
        attach_local_grader_files(snapshot, _task_def([bad_entry]), str(task_dir))
    assert snapshot == {}


def test_reference_mismatch_leaves_snapshot_intact(tmp_path: Path) -> None:
    (tmp_path / "first").write_bytes(b"ok")
    (tmp_path / "second").write_bytes(b"new")
    snapshot = {"existing": {"ok": True}}
    expected = {"first": hashlib.sha256(b"ok").hexdigest(), "second": None}
    with pytest.raises(ValueError, match="second"):
        attach_local_grader_files(
            snapshot,
            _task_def(["first", "second"]),
            str(tmp_path),
            expected_sha256=expected,
        )
    assert snapshot == {"existing": {"ok": True}}
    with pytest.raises(ValueError, match="list changed"):
        attach_local_grader_files(
            snapshot, _task_def(["first"]), str(tmp_path), expected_sha256=expected
        )
    assert snapshot == {"existing": {"ok": True}}


def test_failure_does_not_partially_mutate_snapshot(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"TOP_SECRET")
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "valid.txt").write_bytes(b"ok")

    snapshot = {"existing": {"ok": True}}
    with pytest.raises(ValueError):
        attach_local_grader_files(
            snapshot, _task_def(["valid.txt", "../secret.txt"]), str(task_dir)
        )
    assert snapshot == {"existing": {"ok": True}}


def test_allows_dot_slash_relative_file_and_rejects_trailing_slash_or_blank_task_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "root.txt").write_bytes(b"hello")
    (tmp_path / "cwd_secret.txt").write_bytes(b"cwd-secret")
    monkeypatch.chdir(tmp_path)

    snapshot: dict = {}
    attach_local_grader_files(snapshot, _task_def(["./root.txt"]), str(task_dir))
    assert base64.b64decode(snapshot["local_file:./root.txt"]["content"]) == b"hello"

    for trailing in ("root.txt/", "root.txt\\"):
        bad_snap: dict = {}
        with pytest.raises(ValueError):
            attach_local_grader_files(bad_snap, _task_def([trailing]), str(task_dir))
        assert bad_snap == {}

    for bad_dir in ("", "   ", None):
        cwd_snap: dict = {}
        with pytest.raises(ValueError):
            attach_local_grader_files(
                cwd_snap, _task_def(["cwd_secret.txt"]), bad_dir  # type: ignore[arg-type]
            )
        assert cwd_snap == {}
