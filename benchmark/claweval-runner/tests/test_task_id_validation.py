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

"""Regression tests for single-segment task_id validation across ce_runner."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ce_runner import _common, batch_resume, batch_runner, run_task, sandbox, skill_generator
from ce_runner.tool_injector import ToolInjector

INVALID_TASK_IDS = [
    None, 42, "", "   ", " T002", "T002 ", "  T002_demo  ", "\u00a0T002",
    ".", "..", ".hidden", "../escape", " ../escape ",
    "..\\escape", "nested/task", "nested\\task", "/tmp/escape", "\\escape",
    "C:escape", "C:\\temp\\escape", "task:stream", "T001\x00", "T001\n",
    "T001\t", "bad\x7fid",
]


@pytest.mark.parametrize(
    "raw_id",
    [
        "T001",
        "T002_demo",
        "M084_v2.1-alpha",
        "C01zh_mortgage",
        "CONSOLE",
        "COM10",
        "nul-file.log",
        "任务 案例-v1",
    ],
)
def test_validate_task_id_accepts_single_segment_ids(raw_id: str) -> None:
    assert _common.validate_task_id(raw_id) == raw_id
    assert _common.task_agent_id(raw_id) == f"claweval-{raw_id.lower()}"


@pytest.mark.parametrize("bad_id", INVALID_TASK_IDS)
def test_validate_task_id_and_agent_id_reject_unsafe_values(bad_id: object) -> None:
    with pytest.raises(ValueError):
        _common.validate_task_id(bad_id)
    with pytest.raises(ValueError):
        _common.task_agent_id(bad_id)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_id",
    [
        "CON", "nul.txt", "CoM1", "lpt9.log", "COM\N{SUPERSCRIPT TWO}",
        "AUX .yaml", "CONIN$", "CONOUT$", "PRN", "T001.",
        "T001*", "a?b", 'a"b', "a<b", "a>b", "a|b", "T001\udcff",
    ],
)
def test_validate_task_id_rejects_nonportable_names(bad_id: str) -> None:
    with pytest.raises(ValueError, match="Invalid task_id"):
        _common.validate_task_id(bad_id)
    with pytest.raises(ValueError, match="Invalid task_id"):
        _common.task_agent_id(bad_id)


@pytest.mark.parametrize(
    "yaml_content",
    [
        "task_name: missing_id\n",
        "task_id: null\n",
        "task_id: '   '\n",
        "task_id: '  T002_demo  '\n",
        "task_id: '../escape'\n",
        "task_id: 'nested/task'\n",
        "task_id: '.hidden'\n",
        "task_id: 'C:escape'\n",
        "task_id: [broken\n",
    ],
)
def test_run_single_rejects_invalid_task_yaml_before_trace_or_gateway(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], yaml_content: str
) -> None:
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    (task_dir / "task.yaml").write_text(yaml_content, encoding="utf-8")
    args = SimpleNamespace(task=str(task_dir), timeout=60, config=None, trace_prefix="openclaw")
    with (
        patch.object(run_task, "require_valid_config", return_value=None),
        patch.object(run_task, "make_trace_dir", side_effect=AssertionError("must fail fast")),
        patch.object(run_task, "check_gateway", side_effect=AssertionError("must fail fast")),
        patch.object(run_task, "execute_task_sandbox", side_effect=AssertionError("must fail fast")),
    ):
        with pytest.raises(SystemExit) as exc_info:
            run_task.run_single(args)
    assert exc_info.value.code == 1
    assert "Invalid task YAML" in capsys.readouterr().out


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    "bad_id",
    ["  T002_demo  ", "../escape", "nested/task", ".hidden", "C:escape", "T001\\n"],
)
def test_batch_rejects_path_escaping_task_id_before_grader_or_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
    bad_id: str,
) -> None:
    tasks_root = tmp_path / "tasks"
    task_dir = tasks_root / "T001"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text(f'task_id: "{bad_id}"\n', encoding="utf-8")
    outside_grader = tmp_path / "escape" / "grader.py"
    outside_grader.parent.mkdir()
    outside_grader.write_text("# must never be read\n", encoding="utf-8")

    args = SimpleNamespace(
        tasks_dir=str(tasks_root), tag=None, parallel=1, config=None,
        timeout=60, trials=1, tasks_string="T001", tasks_file=None, dry_run=dry_run,
    )
    monkeypatch.setattr(batch_runner, "require_valid_config", lambda *a: None)
    monkeypatch.setattr(batch_runner, "check_gateway", Mock(side_effect=AssertionError("must fail fast")))
    monkeypatch.setattr(batch_runner, "make_trace_dir", Mock(side_effect=AssertionError("must fail fast")))
    with pytest.raises(SystemExit) as exc_info:
        batch_runner.run_batch(args, lambda _: {}, lambda _: {}, lambda _: {}, Mock())
    assert exc_info.value.code == 1
    assert "Invalid batch task inputs" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("bad_id", "pattern"),
    [
        ("../escape", "path separators"),
        ("  T002_demo  ", "leading or trailing whitespace"),
    ],
)
def test_tool_injector_rejects_invalid_task_id_before_cli_or_write(
    tmp_path: Path, bad_id: str, pattern: str
) -> None:
    cfg = tmp_path / "state" / "openclaw.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("{}", encoding="utf-8")
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text(f'task_id: "{bad_id}"\nservices: []\ntools: []\n', encoding="utf-8")
    injector = ToolInjector(cfg)
    with (
        patch("ce_runner.tool_injector.subprocess.run", side_effect=AssertionError("must not run CLI")),
        patch("ce_runner.tool_injector.init_config_defaults", side_effect=AssertionError("must not init")),
    ):
        with pytest.raises(ValueError, match=pattern):
            injector.configure(str(task_yaml))
        with pytest.raises(ValueError, match=pattern):
            injector.setup_parallel_workers([str(task_yaml)], parallel=1)
    assert cfg.read_text(encoding="utf-8") == "{}"


@pytest.mark.parametrize(
    ("bad_id", "pattern"),
    [
        ("../escape", "path separators"),
        ("  T002_demo  ", "leading or trailing whitespace"),
    ],
)
def test_sandbox_entrypoints_reject_invalid_task_id_before_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_id: str, pattern: str
) -> None:
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text(f'task_id: "{bad_id}"\n', encoding="utf-8")
    fake_config = ModuleType("claw_eval.config")
    fake_config.SandboxConfig = Mock(side_effect=AssertionError("must not create sandbox config"))
    fake_task = ModuleType("claw_eval.models.task")
    fake_task.TaskDefinition = SimpleNamespace(from_yaml=lambda _: SimpleNamespace(task_id=bad_id))
    fake_runner = ModuleType("claw_eval.runner.sandbox_runner")
    fake_runner.SandboxRunner = Mock(side_effect=AssertionError("must not start container"))
    for name, mod in (
        ("claw_eval", ModuleType("claw_eval")), ("claw_eval.config", fake_config),
        ("claw_eval.models", ModuleType("claw_eval.models")), ("claw_eval.models.task", fake_task),
        ("claw_eval.runner", ModuleType("claw_eval.runner")), ("claw_eval.runner.sandbox_runner", fake_runner),
    ):
        monkeypatch.setitem(sys.modules, name, mod)

    with pytest.raises(ValueError, match=pattern):
        sandbox.execute_task_sandbox(str(task_yaml), str(tmp_path), str(tmp_path), {})

    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()
    with patch("ce_runner.pipeline.phase_convert", side_effect=AssertionError("must not convert")):
        with pytest.raises(ValueError, match=pattern):
            sandbox.convert_and_grade_sandbox(bad_id, "s.jsonl", str(task_yaml), str(trace_dir), {})


@pytest.mark.parametrize("bad_id", ["  T002_demo  ", ".hidden", "C:escape", "T001\n", "foo:bar"])
def test_cleanup_task_skill_safely_skips_additional_unsafe_ids(tmp_path: Path, bad_id: str) -> None:
    state_dir = tmp_path / "state"
    (state_dir / "mcporter").mkdir(parents=True)
    skill_generator.cleanup_task_skill(bad_id, openclaw_dir=state_dir)


def test_task_id_artifact_consistency_across_batch_sandbox_and_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = "T002_demo"
    tasks_root = tmp_path / "tasks"
    task_dir = tasks_root / task_id
    task_dir.mkdir(parents=True)
    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text(f"task_id: {task_id}\ntask_name: Demo\nservices: []\ntools: []\n", encoding="utf-8")

    # 1. Batch input metadata preserves exact validated task_id.
    yamls, _, metadata = batch_runner._collect_task_inputs(
        [str(task_dir)], include_graders=False, tasks_root=tasks_root
    )
    assert yamls == [str(task_yaml)]
    assert list(metadata) == [task_id]

    # 2. ToolInjector uses the exact same task_id and derived agent_id.
    cfg = tmp_path / "state" / "openclaw.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("{}", encoding="utf-8")
    with (
        patch("ce_runner.tool_injector.subprocess.run"),
        patch("ce_runner.tool_injector.init_config_defaults"),
    ):
        ctx = ToolInjector(cfg).configure(str(task_yaml))
    assert ctx.task_id == task_id
    assert ctx.agent_id == _common.task_agent_id(task_id)

    # 3. Sandbox snapshot, trace filename, trace_start event, session archive,
    #    and batch checkpoint/results/session_map all record one exact task_id.
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()
    session_file = tmp_path / "session.jsonl"
    session_file.write_text(
        '{"type":"session","timestamp":"2026-01-01T00:00:00Z"}\n'
        '{"type":"message","timestamp":"2026-01-01T00:00:01Z",'
        '"message":{"role":"assistant","content":[{"type":"text","text":"done"}],"stopReason":"stop"}}\n',
        encoding="utf-8",
    )
    snap_path = sandbox.save_env_snapshot(
        {"cmd:true": {"exit_code": 0}},
        str(trace_dir / f"{task_id}_snap.jsonl"),
        task_id,
    )
    snap_id = Path(snap_path).parent.name
    assert snap_id == f"{task_id}_snap_snapshot"

    monkeypatch.setattr("ce_runner.infra.cleanup_session", Mock())
    monkeypatch.setattr(
        "ce_runner.pipeline.phase_grade",
        lambda *a, **kw: {
            "passed": True, "task_score": 1.0,
            "completion": 1.0, "robustness": 1.0, "communication": 1.0, "safety": 1.0,
        },
    )
    result = sandbox.convert_and_grade_sandbox(
        task_id, str(session_file), str(task_yaml), str(trace_dir), {}, env_snapshot_path=snap_path
    )
    assert result["error"] is None
    assert result["task_id"] == task_id

    trace_path = Path(result["trace_file"])
    archive_path = Path(result["session_archive_file"])
    assert trace_path.parent == trace_dir
    assert trace_path.name.startswith(f"{task_id}_") and trace_path.suffix == ".jsonl"
    assert archive_path.name == f"{trace_path.stem}.session.jsonl"

    trace_start = json.loads(trace_path.read_text(encoding="utf-8").splitlines()[0])
    assert trace_start["type"] == "trace_start"
    assert trace_start["task_id"] == task_id
    assert trace_start["env_snapshot_id"] == snap_id

    batch_resume.write_batch_checkpoint(
        trace_dir,
        [{"task_id": task_id, "trial": {**result, "trial": 1, "wall_time_s": 0.1}}],
        task_meta=metadata,
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
    )
    checkpoint = json.loads((trace_dir / batch_resume.CHECKPOINT_FILENAME).read_text(encoding="utf-8"))
    results_json = json.loads((trace_dir / "batch_results.json").read_text(encoding="utf-8"))
    session_map = json.loads((trace_dir / "session_map.json").read_text(encoding="utf-8"))
    assert checkpoint["selected_tasks"] == [task_id]
    assert checkpoint["entries"][0]["task_id"] == task_id
    assert results_json[0]["task_id"] == task_id
    assert session_map["entries"][0]["task_id"] == task_id
    assert session_map["entries"][0]["trace_file"] == trace_path.name
