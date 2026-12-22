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

"""An incomplete sandbox transfer is an execution error, not a model score."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ce_runner import (
    batch_resume,
    batch_runner,
    infra,
    run_task,
    sandbox,
    sandbox_helpers,
)

from .test_batch_resume import _make_batch_args, _make_task_dir, _patch_batch_env
from .test_sandbox_lifecycle_and_snapshot_hardening import _install_fake_claw_eval


@pytest.mark.parametrize(
    "stage", ["sandbox_files", "environment.fixtures", "sandbox_grader_files"]
)
def test_single_trial_stops_at_failed_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    task = _make_task_dir(tmp_path, "M002", "M002")
    task_def = SimpleNamespace(
        task_id="M002",
        sandbox_files=[] if stage == "environment.fixtures" else ["input.json"],
        environment=SimpleNamespace(fixtures=["a", "b"]),
        sandbox_grader_files=["record.py", "verify.py"],
        local_grader_files=[],
    )
    runner = Mock()
    runner.inject_files.return_value = 0 if stage == "sandbox_files" else 1
    runner.inject_grader_files.return_value = 1
    _install_fake_claw_eval(monkeypatch, task_def, Mock(return_value=runner))
    for name in (
        "cleanup_mock_services",
        "kill_mcp_bridges",
        "reset_services",
        "start_mock_services",
        "restart_gateway",
        "_resolve_config_path",
    ):
        monkeypatch.setattr(infra, name, Mock())
    injector = Mock()
    monkeypatch.setattr(
        infra, "configure_tools", Mock(return_value=("agent", injector, "ctx"))
    )
    session = tmp_path / "session.jsonl"
    session.write_bytes(b'{"answer":"done"}\n')
    agent = Mock(return_value=str(session))
    snapshot = Mock(return_value={})
    monkeypatch.setattr(sandbox, "run_agent", agent)
    monkeypatch.setattr(sandbox, "collect_env_snapshot", snapshot)

    result = sandbox.execute_task_sandbox(
        str(task / "task.yaml"), str(task), str(tmp_path), {}
    )

    assert result.get("error"), result
    assert stage in result["error"]
    assert ("0/1" if stage == "sandbox_files" else "1/2") in result["error"]
    assert agent.call_count == (1 if stage == "sandbox_grader_files" else 0)
    if stage == "sandbox_grader_files":
        injector.cleanup.assert_called_once_with("ctx")
        (saved,) = (tmp_path / "sessions").glob("*.session.jsonl")
        assert saved.read_bytes() == session.read_bytes()
    else:
        assert not (tmp_path / "sessions").exists()
    snapshot.assert_not_called()
    runner.stop_container.assert_called_once_with(runner.start_container.return_value)


@pytest.mark.parametrize("stage", ["sandbox_files", "sandbox_grader_files"])
def test_batch_retries_only_the_incomplete_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    tasks = tmp_path / "tasks"
    _make_task_dir(tasks, "M002", "M002")
    trace = tmp_path / "traces"
    trace.mkdir()
    executed: list[tuple[str, int]] = []
    _patch_batch_env(
        monkeypatch,
        executed_calls=executed,
        setup_chunks=[],
        gateway_calls=[],
        score_by_call={},
    )
    runner = Mock()
    runner.inject_files.return_value = 1
    runner.inject_grader_files.return_value = 1
    upload = (
        runner.inject_files if stage == "sandbox_files" else runner.inject_grader_files
    )
    upload.side_effect = [0, 1, 1]
    definition = SimpleNamespace(
        sandbox_files=["input.json"],
        environment=SimpleNamespace(fixtures=["ignored", "fallback"]),
        sandbox_grader_files=["record.py"],
    )
    setup = batch_runner.setup_parallel_workers

    def with_files(*args, **kwargs):
        info = setup(*args, **kwargs)
        for slot in info["task_slots"].values():
            slot.update(task_def=definition, sandbox_runner=runner)
        return info

    grade = Mock(wraps=batch_runner.convert_and_grade_sandbox)
    stop = Mock()
    monkeypatch.setattr(batch_runner, "setup_parallel_workers", with_files)
    monkeypatch.setattr(batch_runner, "convert_and_grade_sandbox", grade)
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(trace))
    monkeypatch.setattr(
        "ce_runner._common._agent_sessions_dir", lambda _: str(tmp_path / "absent")
    )
    monkeypatch.setattr(sandbox_helpers, "stop_sandbox_container", stop)

    def run(retry: bool) -> dict:
        args = _make_batch_args(
            tasks,
            trials=2,
            resume_from=str(trace) if retry else None,
            retry_failed=retry,
        )
        batch_runner.run_batch(
            args,
            lambda _: {"model": "judge", "base_url": "offline"},
            lambda _: {"model_id": "agent", "base_url": "offline"},
            lambda _: {},
            run_task.discover_tasks,
        )
        return json.loads((trace / "batch_results.json").read_text(encoding="utf-8"))[0]

    first = run(False)
    failed, healthy = first["trials"]
    assert failed["error"], failed
    assert stage in failed["error"]
    assert healthy["passed"] and first["avg_score"] == healthy["task_score"]
    assert grade.call_count == 1 and stop.call_count == 2
    assert len(executed) == (1 if stage == "sandbox_files" else 2)
    _, pending = batch_resume.load_resume_state(trace, ["M002"], 2, retry_failed=True)
    assert pending == {"M002": [1]}

    recovered = run(True)
    assert executed[-1] == ("M002", 1)
    assert grade.call_count == 2 and stop.call_count == 3
    assert recovered["trials"][0]["passed"]
    assert recovered["trials"][1] == healthy
