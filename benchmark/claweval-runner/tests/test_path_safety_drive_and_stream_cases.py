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

"""Additional drive, stream, and padding cases for path_safety."""

from __future__ import annotations

import pytest

from ce_runner import path_safety


def test_drive_prefixed_plain_paths_are_accepted() -> None:
    for value in ("C:notes", "d:file.txt", "E:/work/trace.jsonl", "F:\\work\\plain.json"):
        assert path_safety._invalid_windows_component(value) is False, repr(value)


def test_drive_prefixed_reserved_paths_are_rejected() -> None:
    for value in ("C:CON", "d:nul", "E:aux .txt", "F:COM1"):
        assert path_safety._invalid_windows_component(value) is True, repr(value)


def test_stream_separator_is_rejected_after_any_non_drive_prefix() -> None:
    for value in ("file:stream", "dir/file:stream", "C:/work/file:stream", "notes:stream"):
        assert path_safety._invalid_windows_component(value) is True, repr(value)


def test_stream_separator_is_allowed_after_drive_letter() -> None:
    for value in ("C:notes", "c:secret.txt", "D:folder/file.txt"):
        assert path_safety._invalid_windows_component(value) is False, repr(value)


def test_reserved_device_padding_combinations_are_rejected() -> None:
    for device in ("CON", "NUL", "COM1", "LPT9"):
        for suffix in ("", " ", "  ", ".", " .", " .txt", "  .log"):
            value = f"dir/{device}{suffix}"
            assert path_safety._invalid_windows_component(value) is True, repr(value)


def test_non_reserved_padding_combinations_are_preserved() -> None:
    for name in ("trace", "plain", "nul1", "com10"):
        for suffix in ("", " ", "  ", ".txt", " .txt", "  .log"):
            value = f"dir/{name}{suffix}"
            if value.endswith("."):
                continue
            assert path_safety._invalid_windows_component(value) is False, repr(value)


def test_validate_rejects_padded_device_in_nested_directory() -> None:
    for value in ("dir/CON ", "dir/sub/NUL .log", "C:/work/COM1 .txt"):
        with pytest.raises(ValueError, match="reserved device|trailing dot"):
            path_safety.validate_windows_path_component(value, label="artifact")


def test_validate_error_message_includes_label_and_value() -> None:
    for value in ("dir/CON ", "dir/notes:stream", "dir/trace."):
        with pytest.raises(ValueError) as excinfo:
            path_safety.validate_windows_path_component(value, label="artifact")
        assert "artifact" in str(excinfo.value)
        assert value in str(excinfo.value)


def test_validate_accepts_plain_nested_paths_and_dot_components() -> None:
    for value in ("dir/file.txt", "dir/sub/file.json", ".", ".."):
        assert path_safety.validate_windows_path_component(value, label="artifact") is None, repr(value)


def test_reserved_stem_keeps_case_for_non_device_names() -> None:
    for value in ("Trace", "Console", "Nul1", "Com10"):
        assert path_safety._windows_reserved_stem(value) == value
