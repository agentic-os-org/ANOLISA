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

"""Validate judge settings at the common report configuration boundary."""

from pathlib import Path

import pytest
import yaml


@pytest.fixture
def resolve(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from report_configuration import resolve_report_configuration

    return resolve_report_configuration


@pytest.mark.parametrize(("field", "option"), [
    ("api_key", "judge_api_key"),
    ("base_url", "judge_base_url"),
    ("model_id", "judge_model"),
])
@pytest.mark.parametrize("value", [
    "sample\nvalue", "\tsample", "sample\x00value", "sample value",
    "sample\u200bvalue", "sample\ud800value", "sample\r",
])
def test_invalid_judge_settings_name_the_source_without_echoing_values(
    resolve, tmp_path, field, option, value
):
    path = tmp_path / "judge.yaml"
    path.write_text(yaml.safe_dump({"judge": {field: value}}), encoding="utf-8")
    with pytest.raises(ValueError) as error:
        resolve(path, repository_dir=tmp_path)
    message = str(error.value)
    assert str(path) in message and f"judge.{field}" in message
    assert "sample" not in message

    with pytest.raises(ValueError) as error:
        resolve(None, repository_dir=tmp_path, **{option: value})
    message = str(error.value)
    assert "--" + option.replace("_", "-") in message
    assert "sample" not in message


def test_blank_override_keeps_yaml_judge_and_padded_override_wins(resolve, tmp_path):
    path = tmp_path / "judge.yaml"
    path.write_text("judge:\n  api_key: '  fixture  '\n  model_id: old\n", encoding="utf-8")
    result = resolve(
        path, repository_dir=tmp_path, judge_api_key=" \t\n", judge_model="  new  "
    )
    assert result["judge_api_key"] == "fixture"
    assert result["judge_model_id"] == "new"
    assert result["judge_base_url"] == ""
