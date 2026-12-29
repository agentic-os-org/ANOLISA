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

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import list_tasks  # noqa: E402
import report_evidence  # noqa: E402


def _write_duplicate_task(tasks: Path) -> Path:
    task = tasks / "T001"
    task.mkdir(parents=True)
    manifest = task / "task.yaml"
    manifest.write_text(
        "task_id: T001\ntask_id: T002\nprompt: {text: hi}\n", encoding="utf-8"
    )
    return manifest


def test_report_evidence_allows_chained_merge_overrides(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    task = tasks / "T001"
    task.mkdir(parents=True)
    (task / "task.yaml").write_text(
        "base: &base\n  text: old\n"
        "mid: &mid\n  <<: *base\n  text: new\n"
        "task_id: T001\nprompt:\n  <<: *mid\n",
        encoding="utf-8",
    )
    info = report_evidence.load_task_info("T001", str(tasks))
    assert info["prompt"] == "new"


def test_report_evidence_rejects_duplicate_keys_in_merge_source(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    task = tasks / "T001"
    task.mkdir(parents=True)
    (task / "task.yaml").write_text(
        "task_id: T001\nprompt: {<<: {text: old, text: new}}\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Duplicate key 'text'"):
        report_evidence.load_task_info("T001", str(tasks))


def test_report_evidence_preserves_merge_and_explicit_override(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    task = tasks / "T001"
    task.mkdir(parents=True)
    (task / "task.yaml").write_text(
        "base: &base\n  text: inherited\n"
        "task_id: T001\n"
        "prompt: {<<: *base, text: explicit}\n",
        encoding="utf-8",
    )
    info = report_evidence.load_task_info("T001", str(tasks))
    assert info["prompt"] == "explicit"


def test_report_evidence_rejects_duplicate_task_yaml_keys(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write_duplicate_task(tasks)
    with pytest.raises(ValueError, match="Duplicate key 'task_id'"):
        report_evidence.load_task_info("T001", str(tasks))


def test_list_tasks_rejects_duplicate_task_yaml_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks = tmp_path / "tasks"
    _write_duplicate_task(tasks)
    assert list_tasks.scan_tasks(tasks_dir=tasks) == []
    assert "duplicate key 'task_id'" in capsys.readouterr().err


def test_summarize_results_rejects_duplicate_config_keys(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        "defaults:\n  trace_dir: one\ndefaults:\n  trace_dir: two\n", encoding="utf-8"
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "summarize_results.py"), "--config", str(config)],
        cwd=SCRIPTS.parent,
        env={**os.environ, "PYTHONUTF8": "1"},
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 1
    assert "Duplicate key 'defaults'" in result.stderr
