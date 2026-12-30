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

"""Windows device names and trailing dots in worker/runtime path validators."""

from __future__ import annotations

import pytest

from ce_runner.runtime_paths import (
    normalize_runtime_file_path,
    validate_output_file_path,
    validate_runtime_file_path,
)
from ce_runner.worker_paths import validate_dir_path, validate_file_path


@pytest.mark.parametrize(
    "name",
    ["nul.json", "CON", "aux.txt", "com1", "LPT9.log", "trace.", "nul"],
)
def test_worker_file_path_rejects_windows_unsafe_names(tmp_path, name: str) -> None:
    target = tmp_path / name
    with pytest.raises(ValueError):
        validate_file_path(target, label="file", must_exist=False)


@pytest.mark.parametrize("name", ["nul", "CON", "com1.", "PRN.txt"])
def test_worker_dir_path_rejects_windows_unsafe_names(tmp_path, name: str) -> None:
    target = tmp_path / name
    with pytest.raises(ValueError):
        validate_dir_path(target, label="dir", must_exist=False)


@pytest.mark.parametrize("name", ["log.txt", "nul1.json", "console.log", "com10.txt", "aux-1.log"])
def test_worker_paths_keep_safe_lookalike_names(tmp_path, name: str) -> None:
    target = tmp_path / name
    assert validate_file_path(target, label="file", must_exist=False) == target
    assert validate_dir_path(tmp_path / name.split(".", 1)[0], label="dir", must_exist=False)


@pytest.mark.parametrize(
    "name",
    ["nul.json", "CON", "aux.txt", "com1", "LPT9.log", "trace.", "nul"],
)
def test_runtime_path_validators_reject_windows_unsafe_names(tmp_path, name: str) -> None:
    target = tmp_path / name
    with pytest.raises(ValueError):
        validate_runtime_file_path(target, label="output", must_exist=False)
    with pytest.raises(ValueError):
        normalize_runtime_file_path(str(target), label="output")
    with pytest.raises(ValueError):
        validate_output_file_path(target, label="--output")


@pytest.mark.parametrize("name", ["~/nul.json", "~/trace.", "~/com1.log"])
def test_runtime_home_expansion_rejects_windows_unsafe_names(name: str) -> None:
    with pytest.raises(ValueError):
        normalize_runtime_file_path(name, label="output")


@pytest.mark.parametrize("name", ["report.jsonl", "nul1.txt", "console.log", "com10.txt"])
def test_runtime_paths_keep_safe_lookalike_names(tmp_path, name: str) -> None:
    target = tmp_path / name
    assert validate_runtime_file_path(target, label="output", must_exist=False) == target
    assert validate_output_file_path(target, label="--output") == target.resolve()
