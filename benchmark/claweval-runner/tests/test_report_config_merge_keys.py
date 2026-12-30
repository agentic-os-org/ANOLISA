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

"""Duplicate YAML merge-key validation for report configuration."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from report_configuration import resolve_report_configuration  # noqa: E402


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "text",
    [
        "defaults:\n  <<: {trace_dir: a}\n  <<: {trace_dir: b}\n",
        "defaults: {<<: {trace_dir: a}, <<: {trace_dir: b}}\n",
        "judge: {<<: {model_id: a}, <<: {model_id: b}}\n",
        "base: &base {trace_dir: a}\ndefaults:\n  <<: *base\n  <<: {trace_dir: b}\n",
        "outer:\n  inner:\n    <<: {trace_dir: a}\n    <<: {trace_dir: b}\n",
    ],
)
def test_duplicate_merge_keys_are_rejected(tmp_path: Path, text: str) -> None:
    path = _write(tmp_path, text)
    with pytest.raises(ValueError, match="Duplicate merge key") as error:
        resolve_report_configuration(path, repository_dir=tmp_path)
    message = str(error.value)
    assert str(path) in message
    assert "first defined at line" in message
    for fragment in ("Duplicate merge key", "line"):
        assert fragment in message


def test_duplicate_merge_keys_report_first_and_second_lines(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "defaults:\n  <<: {trace_dir: a}\n  <<: {trace_dir: b}\n",
    )
    with pytest.raises(ValueError) as error:
        resolve_report_configuration(path, repository_dir=tmp_path)
    message = str(error.value)
    assert "line 3" in message
    assert "first defined at line 2" in message


def test_duplicate_merge_key_inside_merge_source_is_rejected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "a: &a\n  <<: {trace_dir: x}\n  <<: {trace_dir: y}\ndefaults: *a\n",
    )
    with pytest.raises(ValueError, match="Duplicate merge key"):
        resolve_report_configuration(path, repository_dir=tmp_path)


def test_single_merge_key_in_separate_mappings_is_allowed(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "a: &a {trace_dir: first}\nb: &b {tasks_dir: second}\n"
        "defaults:\n  <<: *a\n",
    )
    resolved = resolve_report_configuration(path, repository_dir=tmp_path)
    assert resolved["trace_dir"].endswith("first")
    assert resolved["tasks_dir"] == str(tmp_path / "tasks")
    for key in ("trace_dir", "tasks_dir"):
        assert key in resolved


def test_merge_sequence_and_explicit_override_still_work(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "a: &a {trace_dir: old}\nb: &b {tasks_dir: tasks-b}\n"
        "defaults:\n  <<: [*a, *b]\n  trace_dir: override\n",
    )
    resolved = resolve_report_configuration(path, repository_dir=tmp_path)
    assert resolved["trace_dir"].endswith("override")
    assert resolved["tasks_dir"].endswith("tasks-b")
    for key in ("trace_dir", "tasks_dir"):
        assert resolved[key]


def test_duplicate_merge_key_loop_checks_all_messages(tmp_path: Path) -> None:
    cases = [
        "defaults:\n  <<: {trace_dir: a}\n  <<: {trace_dir: b}\n",
        "judge:\n  <<: {model_id: a}\n  <<: {model_id: b}\n",
    ]
    for index, text in enumerate(cases):
        path = tmp_path / f"config-{index}.yaml"
        path.write_text(text, encoding="utf-8")
        try:
            resolve_report_configuration(path, repository_dir=tmp_path)
        except ValueError as error:
            if "Duplicate merge key" not in str(error):
                raise AssertionError(str(error))
            continue
        raise AssertionError(text)


def test_duplicate_normal_key_behavior_is_unchanged(tmp_path: Path) -> None:
    path = _write(tmp_path, "defaults:\n  trace_dir: a\n  trace_dir: b\n")
    with pytest.raises(ValueError, match="Duplicate key 'trace_dir'"):
        resolve_report_configuration(path, repository_dir=tmp_path)


def test_duplicate_merge_loop_checks_line_numbers() -> None:
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for index, prefix in enumerate(("defaults", "judge", "base")):
            path = root / f"cfg-{index}.yaml"
            path.write_text(f"{prefix}:\n  <<: {{trace_dir: a}}\n  <<: {{trace_dir: b}}\n", encoding="utf-8")
            try:
                resolve_report_configuration(path, repository_dir=root)
            except ValueError as error:
                if "Duplicate merge key" not in str(error):
                    raise AssertionError(str(error))
                continue
            raise AssertionError(prefix)


def test_single_merge_loop_accepts_each_document(tmp_path: Path) -> None:
    for index in range(3):
        path = tmp_path / f"single-{index}.yaml"
        path.write_text(f"defaults:\n  <<: {{trace_dir: dir-{index}}}\n", encoding="utf-8")
        resolved = resolve_report_configuration(path, repository_dir=tmp_path)
        if not resolved["trace_dir"].endswith(f"dir-{index}"):
            raise AssertionError(resolved["trace_dir"])


def test_duplicate_normal_key_loop_is_unchanged(tmp_path: Path) -> None:
    for key in ("trace_dir", "tasks_dir", "unknown"):
        path = tmp_path / f"dup-{key}.yaml"
        path.write_text(f"defaults:\n  {key}: a\n  {key}: b\n", encoding="utf-8")
        try:
            resolve_report_configuration(path, repository_dir=tmp_path)
        except ValueError as error:
            assert f"Duplicate key '{key}'" in str(error)
            continue
        raise AssertionError(key)
