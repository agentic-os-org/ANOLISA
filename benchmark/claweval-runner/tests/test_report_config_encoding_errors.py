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

"""Encoding and error-context coverage for report configuration loading."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import report_configuration as module  # noqa: E402
from report_configuration import resolve_report_configuration  # noqa: E402


@pytest.mark.parametrize(
    "payload",
    [
        b"defaults:\n  trace_dir: \xff\n",
        b"judge:\n  api_key: \xff\xfe\n",
        b"\xff\xfe\x80",
        b"defaults: {trace_dir: 'ok\xc3'}\n",
    ],
)
def test_invalid_utf8_config_reports_filename_and_encoding(tmp_path: Path, payload: bytes) -> None:
    path = tmp_path / "config.yaml"
    path.write_bytes(payload)
    with pytest.raises(ValueError, match="invalid UTF-8") as error:
        resolve_report_configuration(path, repository_dir=tmp_path)
    message = str(error.value)
    assert str(path) in message
    assert "invalid UTF-8" in message


def test_invalid_utf8_direct_loader_reports_filename(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_bytes(b"defaults:\n  tasks_dir: \x80\n")
    with pytest.raises(ValueError, match="invalid UTF-8") as error:
        module._load_config_mapping(path)
    assert str(path) in str(error.value)


def test_valid_utf8_config_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("judge:\n  api_key: '中文-key'\n", encoding="utf-8")
    resolved = resolve_report_configuration(path, repository_dir=tmp_path)
    assert resolved["judge_api_key"] == "中文-key"
    for key in ("trace_dir", "tasks_dir"):
        assert key in resolved


def test_missing_config_retains_file_not_found_error(tmp_path: Path) -> None:
    path = tmp_path / "missing.yaml"
    with pytest.raises(FileNotFoundError):
        resolve_report_configuration(path, repository_dir=tmp_path)


@pytest.mark.parametrize("content", ["", "null\n", "{}\n"])
def test_empty_config_mapping_still_uses_fallbacks(tmp_path: Path, content: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(content, encoding="utf-8")
    resolved = resolve_report_configuration(path, repository_dir=tmp_path)
    assert resolved["trace_dir"] == str(tmp_path / "traces")
    assert resolved["tasks_dir"] == str(tmp_path / "tasks")
    assert resolved["judge_api_key"] == ""


@pytest.mark.parametrize("content", ["[]", "- item", "false", "0", "a string"])
def test_non_mapping_root_error_names_filename(tmp_path: Path, content: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="must contain a YAML mapping") as error:
        resolve_report_configuration(path, repository_dir=tmp_path)
    assert str(path) in str(error.value)


@pytest.mark.parametrize("content", ["a: [1\n", "a: !!int abc\n", "judge:\n  false: x\n"])
def test_invalid_yaml_error_names_filename(tmp_path: Path, content: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError) as error:
        resolve_report_configuration(path, repository_dir=tmp_path)
    assert str(path) in str(error.value)


def test_invalid_utf8_loop_reports_each_file(tmp_path: Path) -> None:
    for index, payload in enumerate((b"a: \xff\n", b"b: \xfe\n")):
        path = tmp_path / f"bad-{index}.yaml"
        path.write_bytes(payload)
        try:
            resolve_report_configuration(path, repository_dir=tmp_path)
        except ValueError as error:
            if str(path) not in str(error) or "invalid UTF-8" not in str(error):
                raise AssertionError(str(error))
            continue
        raise AssertionError(payload)


def test_load_config_mapping_returns_plain_mapping(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("defaults:\n  trace_dir: custom\n", encoding="utf-8")
    loaded = module._load_config_mapping(path)
    assert isinstance(loaded, dict)
    assert loaded == {"defaults": {"trace_dir": "custom"}}
    for key in ("defaults",):
        assert key in loaded


def test_invalid_utf8_loop_all_payloads(tmp_path: Path) -> None:
    payloads = [b"a: \xff\n", b"b: \xfe\n", b"c: \xc3\x28\n"]
    for index, payload in enumerate(payloads):
        path = tmp_path / f"bad-{index}.yaml"
        path.write_bytes(payload)
        try:
            resolve_report_configuration(path, repository_dir=tmp_path)
        except ValueError as error:
            if "invalid UTF-8" not in str(error):
                raise AssertionError(str(error))
            if str(path) not in str(error):
                raise AssertionError(str(error))
            continue
        raise AssertionError(payload)


def test_valid_utf8_loop_keeps_unicode_values(tmp_path: Path) -> None:
    for index, value in enumerate(("中文", "café", "emoji-\U0001f680")):
        path = tmp_path / f"ok-{index}.yaml"
        path.write_text(f"judge:\n  api_key: '{value}'\n", encoding="utf-8")
        resolved = resolve_report_configuration(path, repository_dir=tmp_path)
        if resolved["judge_api_key"] != value:
            raise AssertionError(resolved["judge_api_key"])
        for key in ("trace_dir", "tasks_dir"):
            assert key in resolved


def test_missing_file_loop_preserves_file_error(tmp_path: Path) -> None:
    for name in ("missing.yaml", "nested/missing.yaml"):
        path = tmp_path / name
        if path.exists():
            continue
        with pytest.raises(FileNotFoundError):
            resolve_report_configuration(path, repository_dir=tmp_path)


def test_empty_config_loop_uses_defaults(tmp_path: Path) -> None:
    for index, content in enumerate(("", "null\n", "{}\n")):
        path = tmp_path / f"empty-{index}.yaml"
        path.write_text(content, encoding="utf-8")
        resolved = resolve_report_configuration(path, repository_dir=tmp_path)
        if resolved["trace_dir"] != str(tmp_path / "traces"):
            raise AssertionError(resolved["trace_dir"])
        assert resolved["judge_api_key"] == ""


def test_non_mapping_root_loop_reports_filename(tmp_path: Path) -> None:
    for index, content in enumerate(("[]", "- item", "false", "0", "text")):
        path = tmp_path / f"root-{index}.yaml"
        path.write_text(content, encoding="utf-8")
        try:
            resolve_report_configuration(path, repository_dir=tmp_path)
        except ValueError as error:
            if str(path) not in str(error):
                raise AssertionError(str(error))
            continue
        raise AssertionError(content)


def test_invalid_yaml_loop_reports_filename(tmp_path: Path) -> None:
    for index, content in enumerate(("a: [1\n", "a: !!int abc\n", "judge:\n  false: x\n")):
        path = tmp_path / f"yaml-{index}.yaml"
        path.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError) as error:
            resolve_report_configuration(path, repository_dir=tmp_path)
        if str(path) not in str(error.value):
            raise AssertionError(str(error.value))


def test_load_config_mapping_loop_returns_plain_dicts(tmp_path: Path) -> None:
    for index in range(3):
        path = tmp_path / f"load-{index}.yaml"
        path.write_text(f"defaults:\n  trace_dir: value-{index}\n", encoding="utf-8")
        loaded = module._load_config_mapping(path)
        if not isinstance(loaded, dict):
            raise AssertionError(type(loaded))
        for key in ("defaults",):
            assert key in loaded
