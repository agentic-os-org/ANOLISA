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

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from ce_runner import batch_runner


@pytest.mark.parametrize("user_agent_value", [None, "enabled", ["bad"], True, 123])
def test_execute_one_ignores_non_dict_user_agent(
    tmp_path: Path, user_agent_value: object
) -> None:
    tasks_dir = tmp_path / "tasks"
    task_dir = tasks_dir / "t1"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text(
        yaml.safe_dump({"task_id": "t1", "user_agent": user_agent_value}),
        encoding="utf-8",
    )
    (task_dir / "grader.py").write_text("# dummy\n", encoding="utf-8")
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()

    args = SimpleNamespace(
        trace_prefix="openclaw",
        sandbox_image=None,
        resume_from=None,
        retry_failed=False,
        tasks_dir=str(tasks_dir),
        tag=None,
        range=None,
        filter=None,
        prefix=None,
        parallel=1,
        config=None,
        timeout=10,
        trials=1,
        chunk_size=1,
        tasks_file=None,
        tasks_string=None,
        dry_run=False,
        skip_preflight=True,
        grade_parallel=1,
    )

    logged: list[str] = []

    def fake_setup(chunk_tasks, parallel, cfg_path, sandbox_image=None):
        return {
            "task_slots": {
                chunk_tasks[0]: {
                    "task_id": "t1",
                    "agent_id": "agent-t1",
                    "port_offset": 0,
                    "sandbox_host_port": 18080,
                    "sandbox_image": sandbox_image,
                    "sandbox_runner": MagicMock(),
                    "sandbox_url": "http://127.0.0.1:18080",
                    "task_def": SimpleNamespace(),
                }
            }
        }

    with (
        patch.object(batch_runner, "log", side_effect=lambda m: logged.append(str(m))),
        patch.object(batch_runner, "load_config", return_value={}),
        patch.object(batch_runner, "require_valid_config"),
        patch.object(batch_runner, "check_gateway", return_value=19000),
        patch.object(batch_runner, "make_trace_dir", return_value=str(trace_dir)),
        patch.object(batch_runner, "attach_log_file"),
        patch.object(batch_runner, "detach_log_file"),
        patch.object(batch_runner, "ensure_user_session_persistent"),
        patch.object(batch_runner, "setup_parallel_workers", side_effect=fake_setup),
        patch.object(batch_runner, "start_mock_services_with_offset"),
        patch.object(batch_runner, "reset_services_with_offset"),
        patch.object(batch_runner, "restart_gateway", return_value=True),
        patch.object(batch_runner, "stop_gateway"),
        patch.object(batch_runner, "cleanup_mock_services"),
        patch.object(batch_runner, "kill_mcp_bridges"),
        patch.object(batch_runner, "cleanup_parallel_workers"),
        patch.object(batch_runner, "reap_orphan_agent_processes"),
        patch.object(batch_runner, "run_agent", return_value=None),
        patch(
            "ce_runner.sandbox_helpers.start_sandbox_container",
            side_effect=RuntimeError("offline fixture"),
        ),
    ):
        batch_runner.run_batch(
            args,
            get_judge_config=lambda _: {"model": "j", "base_url": "http://j", "api_key": "jk"},
            get_model_config=lambda _: {"model_id": "m", "base_url": "http://m", "api_key": "mk"},
            get_user_agent_config=lambda _: {"model_id": "ua", "base_url": "http://ua", "api_key": "uak"},
            discover_tasks=lambda *a, **kw: [str(task_dir)],
        )

    assert not any("AttributeError" in line for line in logged)
    assert any("sandbox container start failed" in line for line in logged)
