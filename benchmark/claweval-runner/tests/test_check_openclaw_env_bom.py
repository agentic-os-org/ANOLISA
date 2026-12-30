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

"""BOM-prefixed openclaw.json support in scripts/check_openclaw_env.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "check_openclaw_env.py"
BOM = b"\xef\xbb\xbf"


@pytest.fixture(scope="module")
def script_mod():
    spec = importlib.util.spec_from_file_location(
        "test_check_openclaw_env_bom_script", SCRIPT_PATH
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["test_check_openclaw_env_bom_script"] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_config(path: Path, payload: dict, *, bom: bool) -> Path:
    body = json.dumps(payload).encode("utf-8")
    path.write_bytes((BOM if bom else b"") + body)
    return path


def test_bom_prefixed_config_loads_like_a_plain_one(script_mod, tmp_path: Path) -> None:
    payload = {"agents": {"list": []}, "tools": {"profile": "coding"}}
    plain = _write_config(tmp_path / "plain.json", payload, bom=False)
    prefixed = _write_config(tmp_path / "bom.json", payload, bom=True)

    problems: list[str] = []
    expected, expected_error = script_mod._load_config(plain, problems)
    actual, actual_error = script_mod._load_config(prefixed, problems)

    assert expected_error is None
    assert actual_error is None
    assert actual == expected == payload
    assert problems == []


def test_bom_only_file_is_still_reported_as_invalid_json(
    script_mod, tmp_path: Path
) -> None:
    path = tmp_path / "bom.json"
    path.write_bytes(BOM)

    config, error = script_mod._load_config(path)

    assert config is None
    assert error is not None
    assert "invalid JSON" in error
    assert str(path) in error


def test_invalid_json_and_non_utf8_keep_their_error_kinds(
    script_mod, tmp_path: Path
) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert "invalid JSON" in script_mod._load_config(broken)[1]

    binary = tmp_path / "binary.json"
    binary.write_bytes(b"\xff\xfe\xfa")
    assert "not valid UTF-8" in script_mod._load_config(binary)[1]


def test_bom_prefixed_config_notes_repeated_keys_for_rewrites(
    script_mod, tmp_path: Path
) -> None:
    path = tmp_path / "repeated.json"
    path.write_bytes(BOM + b'{"tools": {"profile": "coding", "profile": "minimal"}}')

    problems: list[str] = []
    config, error = script_mod._load_config(path, problems)

    assert error is None
    assert config == {"tools": {"profile": "minimal"}}
    assert any("repeated key" in problem for problem in problems)


def test_check_config_reads_bom_prefixed_config(script_mod, tmp_path: Path) -> None:
    path = _write_config(
        tmp_path / "openclaw.json",
        {
            "agents": {"list": [{"id": "claweval-abc"}]},
            "tools": {"profile": "minimal"},
        },
        bom=True,
    )

    issues = script_mod.check_config(path)

    assert any("claweval-abc" in issue for issue in issues)
    assert any("tools.profile" in issue for issue in issues)
    assert not any("invalid JSON" in issue for issue in issues)


def test_missing_and_directory_configs_keep_their_current_results(
    script_mod, tmp_path: Path
) -> None:
    assert script_mod._load_config(tmp_path / "absent.json") == (None, None)
    directory = tmp_path / "config-dir"
    directory.mkdir()
    assert "is a directory" in script_mod._load_config(directory)[1]
