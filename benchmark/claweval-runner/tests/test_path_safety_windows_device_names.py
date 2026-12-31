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

"""Regression tests for Windows path component validation."""

from __future__ import annotations

import os

import pytest

from ce_runner import path_safety


def test_reserved_stem_trims_plain_device_names() -> None:
    for value in ("CON", "PRN", "AUX", "NUL", "COM1", "COM9", "LPT1", "LPT9"):
        assert path_safety._windows_reserved_stem(value) == value


def test_reserved_stem_trims_trailing_spaces_and_dots() -> None:
    cases = {
        "CON ": "CON",
        "CON.": "CON",
        "CON .txt": "CON",
        "nul...": "nul",
        "COM1  .log": "COM1",
        "LPT9. ": "LPT9",
    }
    for component, expected in cases.items():
        assert path_safety._windows_reserved_stem(component) == expected, repr(component)


def test_reserved_stem_splits_stream_suffixes() -> None:
    for component, expected in (("CON:stream", "CON"), ("nul:$DATA", "nul"), ("aux:log.txt", "aux")):
        assert path_safety._windows_reserved_stem(component) == expected, repr(component)


def test_reserved_stem_preserves_non_reserved_names() -> None:
    for component, expected in (("trace. ", "trace"), (" spaced.jsonl ", " spaced"), ("console.log", "console")):
        assert path_safety._windows_reserved_stem(component) == expected, repr(component)


def test_reserved_stem_strips_drive_prefix_before_checking() -> None:
    for component, expected in (("C:CON", "CON"), ("c:nul.txt", "nul"), ("C:notes", "notes")):
        assert path_safety._windows_reserved_stem(component) == expected, repr(component)


def test_has_drive_prefix_requires_single_letter_and_colon() -> None:
    for value in ("C:", "c:secret", "Z:/work", "D:file.txt"):
        assert path_safety._has_drive_prefix(value) is True, repr(value)


def test_has_drive_prefix_rejects_other_shapes() -> None:
    for value in ("", ":", "C", "1:work", "CC:work", "dir/C:", " C:"):
        assert path_safety._has_drive_prefix(value) is False, repr(value)


def test_has_forbidden_windows_chars_rejects_controls() -> None:
    for character in ("\x00", "\n", "\r", "\t", "\x1b", "\x7f"):
        assert path_safety._has_forbidden_windows_chars(f"name{character}.txt") is True, repr(character)


def test_has_forbidden_windows_chars_rejects_special_characters() -> None:
    for character in ("<", ">", '"', "|", "?", "*"):
        assert path_safety._has_forbidden_windows_chars(f"name{character}.txt") is True, repr(character)


def test_has_forbidden_windows_chars_allows_plain_names_and_colons() -> None:
    for value in ("plain.txt", "name with spaces.txt", "CON", "a:b", "trace. "):
        assert path_safety._has_forbidden_windows_chars(value) is False, repr(value)


def test_invalid_component_handles_empty_and_dot_components() -> None:
    for value in ("", ".", ".."):
        assert path_safety._invalid_windows_component(value) is False, repr(value)


def test_invalid_component_accepts_non_reserved_trailing_space_names() -> None:
    names = ("trace. ", " spaced.jsonl ", "C:/work/trace. ", "C:/work/ spaced dir /trace.jsonl")
    for value in names:
        assert path_safety._invalid_windows_component(value) is False, repr(value)


def test_invalid_component_rejects_reserved_names_with_spaces() -> None:
    names = ("CON ", "AUX  ", "COM1 .txt", "COM9. ", "LPT1 .log", "LPT9. ", "dir/CON ")
    for value in names:
        assert path_safety._invalid_windows_component(value) is True, repr(value)


def test_invalid_component_rejects_reserved_names_with_extensions() -> None:
    names = ("CON .txt", "NUL .log", "dir/nul .json", "dir/aux .txt", "C:/work/prn .txt")
    for value in names:
        assert path_safety._invalid_windows_component(value) is True, repr(value)


def test_invalid_component_rejects_colons_outside_drive_prefix() -> None:
    names = ("CON:stream", "nul:$DATA", "notes:stream", "dir/file:stream", "C:/work/file:stream")
    for value in names:
        assert path_safety._invalid_windows_component(value) is True, repr(value)


def test_invalid_component_accepts_drive_prefixed_plain_names() -> None:
    for value in ("C:secret", "c:notes.txt", "dir/plain.txt"):
        assert path_safety._invalid_windows_component(value) is False, repr(value)


def test_invalid_component_rejects_forbidden_characters_and_controls() -> None:
    values = ("bad\x00.txt", "bad\n.txt", "bad\x7f.txt", "bad<.txt", "bad>.txt", 'bad".txt', "bad|.txt", "bad?.txt", "bad*.txt")
    for value in values:
        assert path_safety._invalid_windows_component(value) is True, repr(value)


def test_invalid_component_keeps_existing_trailing_dot_rule() -> None:
    for value in ("trace.", "dir/trace.", "dir/trace..", "nul.", "C:/work/trace."):
        assert path_safety._invalid_windows_component(value) is True, repr(value)


def test_validate_windows_component_rejects_padded_devices() -> None:
    for value in ("CON ", "NUL .txt", "COM1 .log", "LPT9. "):
        with pytest.raises(ValueError, match="reserved device|trailing dot") as excinfo:
            path_safety.validate_windows_path_component(value, label="output")
        assert "output" in str(excinfo.value)


def test_validate_windows_component_rejects_colon_streams() -> None:
    for value in ("notes:stream", "CON:stream", "nul:$DATA"):
        with pytest.raises(ValueError, match="reserved device|trailing dot") as excinfo:
            path_safety.validate_windows_path_component(value, label="output")
        assert "output" in str(excinfo.value)


def test_validate_windows_component_accepts_safe_lookalikes() -> None:
    for value in ("nul1.json", "console.log", "com10.txt", "aux-1.log", "C:notes.txt"):
        assert path_safety.validate_windows_path_component(value, label="output") is None


def test_validate_windows_component_keeps_literal_spaces() -> None:
    for value in ("trace. ", " spaced.jsonl ", "C:/work/trace. ", "C:/work/ spaced dir /trace.jsonl"):
        assert path_safety.validate_windows_path_component(value, label="output") is None


def test_validate_windows_component_rejects_special_characters() -> None:
    for value in ("bad?.txt", "bad*.txt", "bad|.txt", "bad<.txt", "bad>.txt", 'bad".txt'):
        with pytest.raises(ValueError, match="reserved device|trailing dot"):
            path_safety.validate_windows_path_component(value, label="output")


@pytest.mark.skipif(os.name == "nt", reason="POSIX literal backslash basenames")
def test_validate_windows_component_keeps_posix_backslash_names() -> None:
    for value in ("notes\\CON.log", "C:\\work\\nul.json"):
        assert path_safety.validate_windows_path_component(value, label="output") is None


def test_invalid_component_rejects_drive_prefixed_reserved_names() -> None:
    for value in ("C:CON", "c:nul.txt", "D:aux .log", "Z:COM1"):
        assert path_safety._invalid_windows_component(value) is True, repr(value)


def test_invalid_component_rejects_reserved_names_with_mixed_padding() -> None:
    for value in ("CON . ", "NUL  .txt", "COM9 .", "LPT1  .log"):
        assert path_safety._invalid_windows_component(value) is True, repr(value)


def test_invalid_component_accepts_unicode_and_nested_names() -> None:
    for value in ("目录/文件.txt", "dir/sub/file.json", "file name.txt", "C:/work/nested/file.txt"):
        assert path_safety._invalid_windows_component(value) is False, repr(value)


def test_reserved_stem_handles_empty_and_non_device_values() -> None:
    for value, expected in (("", ""), (".", ""), ("..", ""), ("plain", "plain")):
        assert path_safety._windows_reserved_stem(value) == expected, repr(value)


def test_validate_windows_component_error_mentions_raw_value() -> None:
    for value in ("CON ", "trace.", "bad?.txt"):
        with pytest.raises(ValueError) as excinfo:
            path_safety.validate_windows_path_component(f"dir/{value}", label="input")
        assert value in str(excinfo.value)
        assert "input" in str(excinfo.value)


def test_validate_windows_component_accepts_drive_relative_plain_names() -> None:
    for value in ("C:secret", "c:notes.txt", "C:/work/nul1.json", "C:/work/console.log"):
        assert path_safety.validate_windows_path_component(value, label="output") is None


def test_validate_windows_component_rejects_control_characters() -> None:
    for value in ("bad\x00.txt", "bad\n.txt", "bad\r.txt", "bad\t.txt", "bad\x7f.txt"):
        with pytest.raises(ValueError, match="reserved device|trailing dot"):
            path_safety.validate_windows_path_component(value, label="output")


def test_validate_windows_component_accepts_dot_and_empty_components() -> None:
    for value in ("", ".", ".."):
        assert path_safety.validate_windows_path_component(value, label="output") is None


def test_validate_windows_component_preserves_nested_lookalikes() -> None:
    values = (
        "C:/work/ spaced dir /trace.jsonl",
        "C:/work/nul1.json",
        "C:/work/com10.txt",
        "C:/work/aux-1.log",
        "C:/work/COM0.txt",
    )
    for value in values:
        assert path_safety.validate_windows_path_component(value, label="output") is None, repr(value)


def test_invalid_component_rejects_special_characters_in_nested_paths() -> None:
    for value in ("dir/bad?.txt", "dir/bad*.txt", "dir/bad|.txt", "dir/bad<.txt", "dir/bad>.txt", 'dir/bad".txt'):
        assert path_safety._invalid_windows_component(value) is True, repr(value)


def test_invalid_component_rejects_control_characters_in_nested_paths() -> None:
    for value in ("dir/bad\x00.txt", "dir/bad\n.txt", "dir/bad\r.txt", "dir/bad\t.txt", "dir/bad\x7f.txt"):
        assert path_safety._invalid_windows_component(value) is True, repr(value)


def test_validate_windows_component_rejects_every_reserved_device_with_space() -> None:
    devices = ("CON", "PRN", "AUX", "NUL", "COM1", "COM5", "COM9", "LPT1", "LPT5", "LPT9")
    for device in devices:
        with pytest.raises(ValueError, match="reserved device|trailing dot"):
            path_safety.validate_windows_path_component(f"{device} ", label="output")


def test_validate_windows_component_rejects_every_reserved_device_with_dot_extension() -> None:
    devices = ("CON", "PRN", "AUX", "NUL", "COM1", "COM5", "COM9", "LPT1", "LPT5", "LPT9")
    for device in devices:
        with pytest.raises(ValueError, match="reserved device|trailing dot"):
            path_safety.validate_windows_path_component(f"{device} .txt", label="output")


def test_validate_windows_component_accepts_every_lookalike_prefix() -> None:
    names = ("nul1", "console", "com10", "aux-1", "COM0", "prn2", "lpt0")
    for name in names:
        assert path_safety.validate_windows_path_component(f"{name}.log", label="output") is None


def test_invalid_component_rejects_drive_prefixed_devices_with_streams() -> None:
    for value in ("C:CON:stream", "c:nul:$DATA", "D:aux :log"):
        assert path_safety._invalid_windows_component(value) is True, repr(value)


def test_invalid_component_handles_multiple_dots_and_spaces() -> None:
    for value in ("CON...", "NUL . .txt", "COM1 . .log", "LPT9 . ."):
        assert path_safety._invalid_windows_component(value) is True, repr(value)


def test_invalid_component_accepts_plain_names_with_embedded_spaces() -> None:
    for value in ("my file.txt", " spaced.jsonl ", "dir/my file.json", "C:/work/my file.txt"):
        assert path_safety._invalid_windows_component(value) is False, repr(value)


def test_has_forbidden_windows_chars_checks_all_positions() -> None:
    for position in range(4):
        value = "abcd"[:position] + "?" + "abcd"[position:]
        assert path_safety._has_forbidden_windows_chars(value) is True, repr(value)


def test_reserved_stem_handles_colon_and_dot_ordering() -> None:
    cases = {"CON.:stream": "CON", "CON:.txt": "CON", "CON:stream.txt": "CON", "nul .txt:stream": "nul"}
    for component, expected in cases.items():
        assert path_safety._windows_reserved_stem(component) == expected, repr(component)
