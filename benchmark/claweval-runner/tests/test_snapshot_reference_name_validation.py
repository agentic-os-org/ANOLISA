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

"""Unit tests for sandbox reference name validation in snapshot_images."""

from __future__ import annotations

from ce_runner import snapshot_images


def test_reference_name_rejects_control_characters() -> None:
    names = [
        "bad\n.png",
        "bad\t.png",
        "bad\x1b.png",
        "bad\x7f.png",
        "bad\x85.png",
        "dir\x00/file.png",
    ]
    for name in names:
        assert snapshot_images._valid_reference_name(name) is False, repr(name)
        assert snapshot_images.sandbox_reference_paths([name]) == []


def test_reference_name_must_be_utf8_even_in_a_mixed_list() -> None:
    unreadable = ["bad\ud800.png", "folder\udc80/ok.png"]
    for name in unreadable:
        assert not snapshot_images._valid_reference_name(name)
    assert snapshot_images.sandbox_reference_paths([*unreadable, "图/😀.png"]) == ["/workspace/图/😀.png"]



def test_reference_name_rejects_dot_empty_and_traversal_segments() -> None:
    names = [
        "./good.png",
        "a//b.png",
        "a/./b.png",
        "../good.png",
        "a/../b.png",
        "a/b/../../c.png",
        "/workspace/good.png",
        "a/b.png/",
    ]
    for name in names:
        assert snapshot_images._valid_reference_name(name) is False, repr(name)
        assert snapshot_images.sandbox_reference_paths([name]) == []


def test_reference_name_rejects_windows_paths_and_backslashes() -> None:
    names = [
        "..\\secret.png",
        "sub\\ref.png",
        "C:\\secret.png",
        "C:secret.png",
        "C:/secret.png",
        "//server/share.png",
    ]
    for name in names:
        assert snapshot_images._valid_reference_name(name) is False, repr(name)
        assert snapshot_images.sandbox_reference_paths([name]) == []


def test_reference_name_accepts_nested_and_uppercase_png_names() -> None:
    names = ["good.png", "subdir/ref.PNG", "a/b/c.png", "file name.png"]
    for name in names:
        assert snapshot_images._valid_reference_name(name) is True, repr(name)
    assert snapshot_images.sandbox_reference_paths(names) == [f"/workspace/{name}" for name in names]


def test_reference_name_rejects_empty_names_and_bare_separators() -> None:
    for name in ("", "/", "a/", "//", "./", "../"):
        assert snapshot_images._valid_reference_name(name) is False, repr(name)


def test_sandbox_reference_paths_preserves_order_and_skips_invalid_entries() -> None:
    files = [
        "good.png",
        "./good.png",
        "a//b.png",
        "bad\n.png",
        "bad\x7f.png",
        "../escape.png",
        "/etc/passwd.png",
        "C:secret.png",
        "sub\\ref.png",
        "helper.py",
        "subdir/ref.PNG",
        None,
        42,
    ]
    assert snapshot_images.sandbox_reference_paths(files) == [
        "/workspace/good.png",
        "/workspace/subdir/ref.PNG",
    ]


def test_sandbox_reference_paths_handles_non_sequence_inputs() -> None:
    inputs = [None, "good.png", b"good.png", {"good.png": 1}, 42]
    for value in inputs:
        assert snapshot_images.sandbox_reference_paths(value) == []
    assert snapshot_images.sandbox_reference_paths(("one.png", "two.png")) == [
        "/workspace/one.png",
        "/workspace/two.png",
    ]


def test_sandbox_reference_paths_skips_control_characters_in_directories() -> None:
    names = ["dir\x1b/ref.png", "dir\x85/ref.png", "dir/ref\t.png"]
    for name in names:
        assert snapshot_images.sandbox_reference_paths([name]) == []
    assert snapshot_images.sandbox_reference_paths(["dir/ref.png"]) == ["/workspace/dir/ref.png"]
