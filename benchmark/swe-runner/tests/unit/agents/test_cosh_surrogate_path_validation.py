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

"""Cosh adapter executable validation and real argv launch tests."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from swe_runner.agents.cosh import adapter as cosh_adapter
from swe_runner.agents.cosh.adapter import CoshAdapter
from swe_runner.agents import PreparedAgentRun
from swe_runner.common.models import Settings, SWEInstance


def _instance() -> SWEInstance:
    return SWEInstance(
        instance_id="fixture-cosh-launch",
        repo="example/repo",
        version="1",
        base_commit="fixture-revision",
        problem_statement="Fixture task",
        patch="",
        test_patch="",
    )


def _prepared(tmp_path: Path, prompt: str) -> PreparedAgentRun:
    return PreparedAgentRun(
        instance=_instance(),
        settings=Settings(),
        work_dir=tmp_path,
        prompt=prompt,
        timeout=60,
        max_turns=2,
    )


def _write_recording_cosh(tmp_path: Path, output: Path) -> Path:
    script = tmp_path / "recording-cosh"
    script.write_text(
        "#!" + sys.executable + "\n"
        "import json, pathlib, sys\n"
        "pathlib.Path(" + repr(str(output)) + ").write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


@pytest.mark.parametrize(
    "path",
    [
        "cosh\ud800",
        "cosh\udfff",
        "\ud800",
        "dir/\ud83d/cosh",
        Path("cosh\ud800"),
    ],
)
def test_cosh_path_rejects_surrogate_code_points(path: object) -> None:
    with pytest.raises(ValueError, match="surrogate code points"):
        CoshAdapter(cosh_path=path)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["plain", "cosh", "unicode-\U0001f680", "dir/cosh"])
def test_surrogate_helper_accepts_normal_paths(value: str) -> None:
    assert cosh_adapter._has_surrogate_chars(value) is False
    for char in value:
        assert not 0xD800 <= ord(char) <= 0xDFFF


@pytest.mark.parametrize("value", ["\ud800", "a\udfffb", "\ud83d\ude00"])
def test_surrogate_helper_detects_surrogate_code_units(value: str) -> None:
    assert cosh_adapter._has_surrogate_chars(value) is True
    assert any(0xD800 <= ord(char) <= 0xDFFF for char in value)


def test_real_launch_escapes_nul_and_surrogate_in_prompt(tmp_path: Path) -> None:
    output = tmp_path / "argv.json"
    script = _write_recording_cosh(tmp_path, output)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    prompt = "hello\x00world\ud800end"
    result = CoshAdapter(cosh_path=str(script)).run(_prepared(work_dir, prompt))
    assert result.success is True
    recorded = json.loads(output.read_text(encoding="utf-8"))
    assert recorded == ["--yolo", "--max-session-turns", "2", "hello\\x00world\\ud800end"]
    for arg in recorded:
        assert "\x00" not in arg
        for char in arg:
            assert not 0xD800 <= ord(char) <= 0xDFFF


def test_real_launch_preserves_ordinary_prompt_text(tmp_path: Path) -> None:
    output = tmp_path / "argv.json"
    script = _write_recording_cosh(tmp_path, output)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    prompt = "line one\nline two\tindented \U0001f680"
    result = CoshAdapter(cosh_path=str(script)).run(_prepared(work_dir, prompt))
    assert result.success is True
    recorded = json.loads(output.read_text(encoding="utf-8"))
    assert recorded[-1] == prompt
    for expected in ("line one", "line two", "\U0001f680"):
        assert expected in recorded[-1]
    assert os.path.isfile(script)
