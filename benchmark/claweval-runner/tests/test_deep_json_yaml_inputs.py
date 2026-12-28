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

"""Deeply nested JSON/YAML inputs must reach each reader's normal error path."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Self
from unittest.mock import MagicMock, patch

import pytest

from ce_runner import batch_resume, grader_paths

RUNNER_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = RUNNER_ROOT / "scripts"
DEEP_DEPTH = max(10000, sys.getrecursionlimit() * 2 + 100)


def _deep_json() -> str:
    return '{"nested":' + "[" * DEEP_DEPTH + "0" + "]" * DEEP_DEPTH + "}"


def _deep_yaml() -> str:
    return "nested: " + "[" * DEEP_DEPTH + "0" + "]" * DEEP_DEPTH + "\n"


def _load_script(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _raise_recursion(*args: object, **kwargs: object) -> object:
    raise RecursionError("maximum recursion depth exceeded")


def test_grader_env_snapshot_deep_json_is_reported(tmp_path: Path) -> None:
    snapshot = tmp_path / "env_snapshot.json"
    snapshot.write_text(_deep_json(), encoding="utf-8")

    try:
        payload = grader_paths.load_env_snapshot_file(snapshot, label="--env-snapshot")
    except ValueError as exc:
        assert "JSON nesting exceeds the decoder limit" in str(exc)
    else:
        assert isinstance(payload, dict)


def test_grader_env_snapshot_recursion_error_becomes_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = tmp_path / "env_snapshot.json"
    snapshot.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(grader_paths.json, "load", _raise_recursion)

    with pytest.raises(ValueError, match="JSON nesting exceeds the decoder limit"):
        grader_paths.load_env_snapshot_file(snapshot, label="--env-snapshot")


def test_batch_resume_recursion_error_becomes_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(batch_resume.json, "load", _raise_recursion)

    with pytest.raises(ValueError, match="JSON nesting exceeds the decoder limit"):
        batch_resume._read_json_file(checkpoint)


def test_list_tasks_deep_yaml_tag_filter_warns_and_skips(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    list_tasks = _load_script("list_tasks_deep_yaml", "list_tasks.py")
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text(_deep_yaml(), encoding="utf-8")

    assert list_tasks._matches_tag(task_yaml, "general") is False
    warning = capsys.readouterr().err
    assert "WARNING: cannot read tags from" in warning
    assert "YAML nesting exceeds the decoder limit" in warning


def test_report_configuration_deep_yaml_raises_value_error(tmp_path: Path) -> None:
    report_configuration = _load_script(
        "report_configuration_deep_yaml", "report_configuration.py"
    )
    config = tmp_path / "config.yaml"
    config.write_text(_deep_yaml(), encoding="utf-8")

    with pytest.raises(ValueError, match="nested too deeply to load"):
        report_configuration.resolve_report_configuration(
            str(config), repository_dir=tmp_path
        )


def _prepare_claw_eval(tmp_path: Path) -> Path:
    claw_eval = tmp_path / "claw-eval"
    task = claw_eval / "tasks" / "T001"
    task.mkdir(parents=True)
    (claw_eval / "pyproject.toml").write_text(
        "[project]\nname = 'fixture'\n", encoding="utf-8"
    )
    (task / "task.yaml").write_text("task_id: T001\n", encoding="utf-8")
    (claw_eval / "config.yaml").write_text(
        "model:\n  api_key: k\n  base_url: u\n  model_id: m\n"
        "judge:\n  api_key: k\n  base_url: u\n  model_id: m\n",
        encoding="utf-8",
    )
    return claw_eval


class _FreeSocket:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def setsockopt(self, *args: object) -> None:
        return None

    def bind(self, *args: object) -> None:
        return None


def test_setup_env_check_mode_reports_deep_config_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    setup_env = _load_script("setup_env_deep_json", "setup_env.py")
    openclaw_dir = tmp_path / "openclaw"
    openclaw_dir.mkdir()
    config = openclaw_dir / "openclaw.json"
    config.write_text(_deep_json(), encoding="utf-8")
    claw_eval = _prepare_claw_eval(tmp_path)
    monkeypatch.setattr(setup_env.json, "load", _raise_recursion)

    with (
        patch.object(setup_env, "CLAW_EVAL_DIR", claw_eval),
        patch.object(setup_env, "CLAW_EVAL_TASKS_DIR", claw_eval / "tasks"),
        patch.object(setup_env, "check_prerequisites", return_value=([], [])),
        patch.object(setup_env, "_scan_missing_fixtures", return_value={}),
        patch("shutil.which", return_value="/usr/bin/fake"),
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        ),
        patch("httpx.get", return_value=SimpleNamespace(status_code=200)),
        patch("socket.socket", return_value=_FreeSocket()),
        patch("importlib.import_module", return_value=MagicMock()),
        pytest.raises(SystemExit) as exc_info,
    ):
        setup_env.run_check_mode(config_path=config)

    assert exc_info.value.code == 1
    output = capsys.readouterr().out
    assert "openclaw config unreadable" in output
    assert "RecursionError" not in output


def test_setup_env_residual_artifacts_ignores_deep_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_env = _load_script("setup_env_deep_residual", "setup_env.py")
    openclaw_dir = tmp_path / "openclaw"
    openclaw_dir.mkdir()
    config = openclaw_dir / "openclaw.json"
    config.write_text(_deep_json(), encoding="utf-8")
    monkeypatch.setattr(setup_env.json, "load", _raise_recursion)

    assert setup_env._residual_artifact_errors(config, "") == []
