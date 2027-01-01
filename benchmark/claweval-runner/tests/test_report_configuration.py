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

"""Characterize report settings in both standalone entry points."""

from __future__ import annotations

import importlib.util
import io
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


@pytest.fixture(params=["analyze", "generate_trial_reports"])
def reporter(request, monkeypatch):
    directory = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(directory))
    sdk = ModuleType("openai")

    def no_client(*args, **kwargs):
        pytest.fail("Configuration resolution must not create a model client")

    sdk.OpenAI = no_client
    monkeypatch.setitem(sys.modules, "openai", sdk)
    spec = importlib.util.spec_from_file_location(
        f"report_settings_{request.param}", directory / f"{request.param}.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return request.param, module


def overrides(**values):
    fields = {
        "trace_dir": None,
        "tasks_dir": None,
        "output_dir": None,
        "judge_model": None,
        "judge_base_url": None,
        "judge_api_key": None,
    }
    fields.update(values)
    return SimpleNamespace(**fields)


def assert_shape(kind, result):
    keys = {
        "trace_dir",
        "tasks_dir",
        "judge_model_id",
        "judge_base_url",
        "judge_api_key",
    }
    if kind == "generate_trial_reports":
        keys.add("output_dir")
    assert set(result) == keys
    ordered = ["trace_dir", "tasks_dir"]
    if kind == "generate_trial_reports":
        ordered.append("output_dir")
    assert list(result) == ordered + [
        "judge_api_key",
        "judge_base_url",
        "judge_model_id",
    ]


def test_repository_defaults_and_empty_judge_are_retained(reporter):
    kind, module = reporter
    result = module.load_config(None, overrides())
    assert_shape(kind, result)
    assert result["trace_dir"] == str(module.REPO_DIR / "claw-eval/traces")
    assert result["tasks_dir"] == str(module.REPO_DIR / "claw-eval/tasks")
    assert all(
        result[key] == ""
        for key in ("judge_model_id", "judge_base_url", "judge_api_key")
    )
    if kind == "generate_trial_reports":
        assert result["output_dir"] == str(module.REPO_DIR / "claw-eval/reports")


def test_yaml_judge_and_config_relative_defaults(reporter, tmp_path):
    kind, module = reporter
    path = tmp_path / "config.yaml"
    path.write_text(
        "judge:\n  api_key: fixture\n  base_url: https://fixture.invalid/v1\n  model_id: fixture-judge\nmodel:\n  api_key: ignored-agent-key\ndefaults:\n  trace_dir: custom-traces\n  tasks_dir: custom-tasks\n",
        encoding="utf-8",
    )
    result = module.load_config(str(path), overrides())
    assert_shape(kind, result)
    assert result["judge_api_key"] == "fixture"
    assert result["judge_model_id"] == "fixture-judge"
    assert result["judge_base_url"] == "https://fixture.invalid/v1"
    assert result["trace_dir"] == str(tmp_path / "custom-traces")
    assert result["tasks_dir"] == str(tmp_path / "custom-tasks")
    if kind == "generate_trial_reports":
        assert result["output_dir"] == str(tmp_path / "reports")


def test_explicit_cli_values_take_precedence_without_reanchoring(reporter, tmp_path):
    kind, module = reporter
    path = tmp_path / "config.yaml"
    path.write_text(
        "judge:\n  api_key: old\n  base_url: old\n  model_id: old\ndefaults:\n  trace_dir: old\n  tasks_dir: old\n",
        encoding="utf-8",
    )
    result = module.load_config(
        str(path),
        overrides(
            trace_dir="relative/trace",
            tasks_dir="relative/tasks",
            output_dir="relative/reports",
            judge_model="new-model",
            judge_base_url="new-url",
            judge_api_key="new-fixture",
        ),
    )
    assert_shape(kind, result)
    assert result["trace_dir"] == "relative/trace"
    assert result["tasks_dir"] == "relative/tasks"
    assert result["judge_model_id"] == "new-model"
    assert result["judge_base_url"] == "new-url"
    assert result["judge_api_key"] == "new-fixture"
    if kind == "generate_trial_reports":
        assert result["output_dir"] == "relative/reports"


def test_empty_cli_overrides_do_not_erase_yaml_settings(reporter, tmp_path):
    _, module = reporter
    path = tmp_path / "config.yaml"
    path.write_text(
        "judge:\n  api_key: fixture\n  base_url: fixture-url\n  model_id: fixture-model\n",
        encoding="utf-8",
    )
    result = module.load_config(
        str(path),
        overrides(
            trace_dir="",
            tasks_dir="",
            output_dir="",
            judge_model="",
            judge_base_url="",
            judge_api_key="",
        ),
    )
    assert result["judge_api_key"] == "fixture"
    assert result["judge_base_url"] == "fixture-url"
    assert result["judge_model_id"] == "fixture-model"
    assert result["trace_dir"] == str(tmp_path / "traces")
    assert result["tasks_dir"] == str(tmp_path / "tasks")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("judge_model", 0),
        ("judge_base_url", False),
        ("judge_api_key", []),
        ("trace_dir", 1),
        ("tasks_dir", {}),
    ],
)
def test_nonstring_overrides_are_rejected(reporter, tmp_path, name, value):
    _, module = reporter
    path = tmp_path / "config.yaml"
    path.write_text("judge:\n  model_id: from-file\n", encoding="utf-8")
    with pytest.raises(TypeError, match=name):
        module.load_config(str(path), overrides(**{name: value}))


def test_invalid_judge_values_fail_before_client_creation(reporter, tmp_path):
    _, module = reporter
    path = tmp_path / "config.yaml"
    path.write_text('judge:\n  api_key: "sample\\nkey"\n', encoding="utf-8")
    with pytest.raises(ValueError, match=r"judge\.api_key") as error:
        module.load_config(str(path), overrides(judge_api_key="valid"))
    assert str(path) in str(error.value)
    assert "sample" not in str(error.value)

    with pytest.raises(ValueError, match="--judge-model") as error:
        module.load_config(None, overrides(judge_model="sample\x00model"))
    assert "sample" not in str(error.value)


def test_judge_whitespace_is_normalized_in_yaml_and_overrides(reporter, tmp_path):
    _, module = reporter
    path = tmp_path / "config.yaml"
    path.write_text(
        "judge:\n  api_key: '   '\n  base_url: '  https://fixture.invalid/v1  '\n  model_id: '   '\n",
        encoding="utf-8",
    )
    result = module.load_config(str(path), overrides())
    assert result["judge_api_key"] == ""
    assert result["judge_base_url"] == "https://fixture.invalid/v1"
    assert result["judge_model_id"] == ""

    result = module.load_config(
        str(path),
        overrides(
            judge_api_key="  padded-key  ",
            judge_base_url="  https://override.invalid/v1  ",
            judge_model="  padded-model  ",
        ),
    )
    assert result["judge_api_key"] == "padded-key"
    assert result["judge_base_url"] == "https://override.invalid/v1"
    assert result["judge_model_id"] == "padded-model"

    result = module.load_config(
        str(path),
        overrides(
            trace_dir="  bench space  ",
            tasks_dir="   ",
            judge_api_key="   ",
        ),
    )
    assert result["trace_dir"] == "  bench space  "
    assert result["judge_api_key"] == ""


def test_absolute_yaml_paths_remain_absolute(reporter, tmp_path):
    _, module = reporter
    path = tmp_path / "config.yaml"
    selected = (tmp_path / "absolute-traces").as_posix()
    path.write_text(f"defaults:\n  trace_dir: '{selected}'\n", encoding="utf-8")
    result = module.load_config(str(path), overrides())
    assert Path(result["trace_dir"]) == tmp_path / "absolute-traces"


def test_relative_config_keeps_its_semantic_location(reporter, tmp_path, monkeypatch):
    _, module = reporter
    directory = tmp_path / "nested"
    directory.mkdir()
    (directory / "config.yaml").write_text(
        "defaults:\n  trace_dir: relative-traces\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    result = module.load_config("nested/config.yaml", overrides())
    assert Path(result["trace_dir"]).resolve() == directory / "relative-traces"
    assert Path(result["tasks_dir"]).resolve() == directory / "tasks"


@pytest.mark.parametrize("content", ["", "null\n", "{}\n"])
def test_empty_yaml_preserves_fallback_shape(reporter, tmp_path, content):
    kind, module = reporter
    path = tmp_path / "config.yaml"
    path.write_text(content, encoding="utf-8")
    result = module.load_config(str(path), overrides())
    assert_shape(kind, result)
    assert result["trace_dir"] == str(tmp_path / "traces")
    assert result["judge_api_key"] == ""


def test_missing_configuration_retains_file_error(reporter, tmp_path):
    _, module = reporter
    with pytest.raises(FileNotFoundError):
        module.load_config(str(tmp_path / "missing.yaml"), overrides())


@pytest.mark.parametrize(
    ("content", "expected_judge_key"),
    [
        ("judge:\n", ""),
        ("judge:\ndefaults:\n", ""),
        ("judge:\n  api_key: x\ndefaults:\n", "x"),
        ("defaults:\n  trace_dir:\n  tasks_dir:\n", ""),
        ("defaults:\n  trace_dir: ''\n  tasks_dir: ''\n", ""),
    ],
    ids=["judge-null", "both-null", "defaults-null", "paths-null", "paths-empty"],
)
def test_null_sections_and_defaults_use_fallbacks(
    reporter, tmp_path, content, expected_judge_key
):
    kind, module = reporter
    path = tmp_path / "config.yaml"
    path.write_text(content, encoding="utf-8")
    result = module.load_config(str(path), overrides())
    assert_shape(kind, result)
    assert result["judge_api_key"] == expected_judge_key
    assert result["judge_base_url"] == ""
    assert result["judge_model_id"] == ""
    assert result["trace_dir"] == str(tmp_path / "traces")
    assert result["tasks_dir"] == str(tmp_path / "tasks")


def test_null_judge_fields_fall_back_to_empty_strings(reporter, tmp_path):
    _, module = reporter
    path = tmp_path / "config.yaml"
    path.write_text("judge:\n  api_key:\n  base_url:\n  model_id:\n", encoding="utf-8")
    result = module.load_config(str(path), overrides())
    assert result["judge_api_key"] == ""
    assert result["judge_base_url"] == ""
    assert result["judge_model_id"] == ""


@pytest.mark.parametrize(
    "content",
    [
        "1: x\n",
        "judge:\n  false: x\n",
        "defaults: {<<: {1: x}}\n",
        "a: !!bool maybe\n",
        "a: !!int abc\n",
        "a: !!int ''\n",
        "a: !!timestamp invalid\n",
        "a: [1\n",
    ],
)
def test_invalid_yaml_is_rejected_with_filename(reporter, tmp_path, content):
    _, module = reporter
    path = tmp_path / "config.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError) as error:
        module.load_config(str(path), overrides())
    assert str(path) in str(error.value)


@pytest.mark.parametrize("content", ["[]", "- item", "false", "0", "a string"])
def test_nonmapping_root_is_rejected_with_filename(reporter, tmp_path, content):
    _, module = reporter
    path = tmp_path / "config.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="mapping") as error:
        module.load_config(str(path), overrides())
    assert str(path) in str(error.value)


@pytest.mark.parametrize(
    "content",
    ["judge: []", "judge: value\n", "defaults: [a]\n", "defaults: value\n"],
    ids=["judge-list", "judge-scalar", "defaults-list", "defaults-scalar"],
)
def test_nonmapping_sections_are_rejected_with_filename(reporter, tmp_path, content):
    _, module = reporter
    path = tmp_path / "config.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(TypeError, match="mapping") as error:
        module.load_config(str(path), overrides())
    assert str(path) in str(error.value)


@pytest.mark.parametrize(
    "content",
    ["defaults:\n  trace_dir: 12\n", "defaults:\n  tasks_dir:\n    - a\n"],
    ids=["trace-dir-number", "tasks-dir-list"],
)
def test_nonstring_default_directories_are_rejected_with_filename(
    reporter, tmp_path, content
):
    _, module = reporter
    path = tmp_path / "config.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(TypeError, match="string or null") as error:
        module.load_config(str(path), overrides())
    assert str(path) in str(error.value)


@pytest.mark.parametrize("bad_config", ["", "   ", "\t\n", "cfg\x00.yaml"])
def test_blank_or_nul_config_path_is_rejected(reporter, bad_config):
    _, module = reporter
    with pytest.raises(ValueError, match="empty|NUL|control characters"):
        module.load_config(bad_config, overrides())


def test_directory_config_path_is_rejected(reporter, tmp_path):
    _, module = reporter
    with pytest.raises(ValueError, match="directory"):
        module.load_config(str(tmp_path), overrides())


def test_tilde_paths_expand_in_config_defaults_and_overrides(
    reporter, tmp_path, monkeypatch
):
    kind, module = reporter
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "config.yaml").write_text(
        "defaults:\n  trace_dir: ~/yaml-traces\n  tasks_dir: ~/yaml-tasks\n",
        encoding="utf-8",
    )
    result = module.load_config("~/cfg/config.yaml", overrides())
    assert Path(result["trace_dir"]) == tmp_path / "yaml-traces"
    assert Path(result["tasks_dir"]) == tmp_path / "yaml-tasks"

    overridden = module.load_config(
        None,
        overrides(
            trace_dir="~/cli-traces",
            tasks_dir="~/cli-tasks",
            output_dir="~/cli-reports",
        ),
    )
    assert Path(overridden["trace_dir"]) == tmp_path / "cli-traces"
    assert Path(overridden["tasks_dir"]) == tmp_path / "cli-tasks"
    if kind == "generate_trial_reports":
        assert Path(overridden["output_dir"]) == tmp_path / "cli-reports"


def test_dot_relative_tilde_paths_do_not_expand_home(
    reporter, tmp_path, monkeypatch
):
    _, module = reporter
    other_home = tmp_path / "other-home"
    other_home.mkdir()
    monkeypatch.setenv("HOME", str(other_home))
    monkeypatch.setenv("USERPROFILE", str(other_home))

    local_cfg_dir = tmp_path / "~" / "cfg"
    local_cfg_dir.mkdir(parents=True)
    (local_cfg_dir / "config.yaml").write_text(
        "judge:\n  api_key: local-key\n"
        "defaults:\n  trace_dir: ./~/yaml-traces\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    result = module.load_config("./~/cfg/config.yaml", overrides())
    assert result["judge_api_key"] == "local-key"
    assert Path(result["trace_dir"]).resolve() == local_cfg_dir / "~" / "yaml-traces"

    overridden = module.load_config(
        None, overrides(trace_dir="./~/cli-traces")
    )
    assert overridden["trace_dir"] == "./~/cli-traces"


def test_config_path_with_leading_space_loads_original_path(
    reporter, tmp_path, monkeypatch
):
    _, module = reporter
    spaced_config = tmp_path / " config.yaml"
    spaced_config.write_text(
        "judge:\n  api_key: leading-space-key\n"
        "defaults:\n  trace_dir: '  spaced-traces  '\n",
        encoding="utf-8",
    )
    assert not (tmp_path / "config.yaml").exists()

    result = module.load_config(str(spaced_config), overrides())
    assert result["judge_api_key"] == "leading-space-key"
    assert result["trace_dir"] == str(tmp_path / "  spaced-traces  ")

    monkeypatch.chdir(tmp_path)
    relative_result = module.load_config(" config.yaml", overrides())
    assert relative_result["judge_api_key"] == "leading-space-key"


def test_config_path_with_trailing_space_preserves_original_path(
    reporter, tmp_path, monkeypatch
):
    _, module = reporter
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    expected_direct = str(tmp_path / "config.yaml ")
    expected_tilde = str(tmp_path / "cfg" / "config.yaml ")
    opened: list[str] = []
    real_open = Path.open

    def spy_open(self: Path, *args, **kwargs):
        text_path = str(self)
        if text_path in {expected_direct, expected_tilde}:
            opened.append(text_path)
            return io.StringIO(
                "judge:\n  api_key: trailing-space-key\n"
                "defaults:\n  trace_dir: 'spaced-traces '\n"
            )
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy_open)

    direct = module.load_config(expected_direct, overrides())
    assert direct["judge_api_key"] == "trailing-space-key"
    assert direct["trace_dir"] == str(tmp_path / "spaced-traces ")

    tilde = module.load_config("~/cfg/config.yaml ", overrides())
    assert tilde["judge_api_key"] == "trailing-space-key"
    assert tilde["trace_dir"] == str(tmp_path / "cfg" / "spaced-traces ")
    assert opened == [expected_direct, expected_tilde]


@pytest.mark.skipif(
    os.name == "nt", reason="Windows strips trailing spaces from filenames"
)
def test_config_path_with_trailing_space_loads_real_file(reporter, tmp_path):
    _, module = reporter
    spaced_config = tmp_path / "config.yaml "
    spaced_config.write_text(
        "judge:\n  api_key: trailing-real-key\n"
        "defaults:\n  trace_dir: 'real-traces '\n",
        encoding="utf-8",
    )
    assert spaced_config.name in os.listdir(tmp_path)
    assert not (tmp_path / "config.yaml").exists()

    result = module.load_config(str(spaced_config), overrides())
    assert result["judge_api_key"] == "trailing-real-key"
    assert result["trace_dir"] == str(tmp_path / "real-traces ")


def test_nul_bytes_in_directory_settings_are_rejected(reporter, tmp_path):
    _, module = reporter
    path = tmp_path / "config.yaml"
    path.write_text('defaults:\n  trace_dir: "bad\\0dir"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="NUL"):
        module.load_config(str(path), overrides())
    with pytest.raises(ValueError, match="NUL"):
        module.load_config(None, overrides(trace_dir="bad\x00dir"))


@pytest.mark.parametrize("blank_home", ["", "   "])
@pytest.mark.parametrize("tilde_suffix", ["", "/sub"])
def test_blank_home_rejects_tilde_config_and_report_dirs(
    reporter, tmp_path, monkeypatch, blank_home, tilde_suffix
):
    kind, module = reporter
    tilde_path = f"~{tilde_suffix}"
    monkeypatch.setenv("HOME", blank_home)
    monkeypatch.setenv("USERPROFILE", blank_home)
    monkeypatch.delenv("HOMEDRIVE", raising=False)
    monkeypatch.delenv("HOMEPATH", raising=False)

    def _assert_rejected() -> None:
        with pytest.raises(ValueError, match="home directory is unavailable"):
            module.load_config(tilde_path, overrides())

        cfg_trace = tmp_path / "yaml_trace.yaml"
        cfg_trace.write_text(
            f"defaults:\n  trace_dir: '{tilde_path}'\n", encoding="utf-8"
        )
        with pytest.raises(ValueError, match="home directory is unavailable"):
            module.load_config(str(cfg_trace), overrides())

        cfg_tasks = tmp_path / "yaml_tasks.yaml"
        cfg_tasks.write_text(
            f"defaults:\n  tasks_dir: '{tilde_path}'\n", encoding="utf-8"
        )
        with pytest.raises(ValueError, match="home directory is unavailable"):
            module.load_config(str(cfg_tasks), overrides())

        with pytest.raises(ValueError, match="home directory is unavailable"):
            module.load_config(None, overrides(trace_dir=tilde_path))
        with pytest.raises(ValueError, match="home directory is unavailable"):
            module.load_config(None, overrides(tasks_dir=tilde_path))
        if kind == "generate_trial_reports":
            with pytest.raises(ValueError, match="home directory is unavailable"):
                module.load_config(None, overrides(output_dir=tilde_path))

    _assert_rejected()

    # Also verify rejection when only HOME is set blank (Windows profile vars absent).
    monkeypatch.delenv("USERPROFILE", raising=False)
    _assert_rejected()


@pytest.mark.parametrize("blank_home", ["", "   "])
def test_dot_relative_tilde_paths_still_work_when_home_is_blank(
    reporter, tmp_path, monkeypatch, blank_home
):
    _, module = reporter
    monkeypatch.setenv("HOME", blank_home)
    monkeypatch.setenv("USERPROFILE", blank_home)
    monkeypatch.delenv("HOMEDRIVE", raising=False)
    monkeypatch.delenv("HOMEPATH", raising=False)

    local_cfg_dir = tmp_path / "~" / "cfg"
    local_cfg_dir.mkdir(parents=True)
    (local_cfg_dir / "config.yaml").write_text(
        "judge:\n  api_key: local-blank-home\n"
        "defaults:\n  trace_dir: ./~/yaml-traces\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    result = module.load_config("./~/cfg/config.yaml", overrides())
    assert result["judge_api_key"] == "local-blank-home"
    assert Path(result["trace_dir"]).resolve() == local_cfg_dir / "~" / "yaml-traces"

    overridden = module.load_config(
        None, overrides(trace_dir="./~/cli-traces", tasks_dir="./~/cli-tasks")
    )
    assert overridden["trace_dir"] == "./~/cli-traces"
    assert overridden["tasks_dir"] == "./~/cli-tasks"
