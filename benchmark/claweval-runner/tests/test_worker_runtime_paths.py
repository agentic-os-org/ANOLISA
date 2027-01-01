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
"""Regression tests for path validation in ce_runner.parallel and ce_runner.sandbox."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ce_runner import parallel, sandbox  # noqa: E402


def test_parallel_and_sandbox_reject_invalid_paths_before_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_dir, blocker = tmp_path / "task", tmp_path / "blocker.txt"
    task_dir.mkdir()
    blocker.write_text("x", encoding="utf-8")
    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text(
        "task_id: T001\nservices:\n  - name: svc\n    port: 8010\n"
        "    command: echo hi\n    reset_endpoint: http://127.0.0.1:8010/reset\n",
        encoding="utf-8",
    )

    popen, post = MagicMock(), MagicMock()
    monkeypatch.setattr(parallel.subprocess, "Popen", popen)
    monkeypatch.setattr(parallel.httpx, "post", post)
    for bad_dir in ("", "   ", str(blocker), str(blocker / "sub"), "bad\x85dir"):
        with pytest.raises(ValueError):
            parallel.start_mock_services_with_offset(str(task_yaml), bad_dir, 0)
    for bad_yaml in ("", str(tmp_path), f"{task_yaml}{os.sep}", "bad\x85task.yaml"):
        with pytest.raises(ValueError):
            parallel.start_mock_services_with_offset(bad_yaml, str(task_dir), 0)
        with pytest.raises(ValueError):
            parallel.reset_services_with_offset(bad_yaml, 0)
    popen.assert_not_called()
    post.assert_not_called()

    for bad_trace in ("", "   ", str(tmp_path), f"{tmp_path / 't.jsonl'}{os.sep}", str(blocker / "t.jsonl"), "bad\x85.jsonl"):
        with pytest.raises(ValueError):
            sandbox.save_env_snapshot({}, bad_trace, "T001")
    monkeypatch.chdir(tmp_path)
    out = sandbox.save_env_snapshot({"k": "v"}, "./~/trace.jsonl", "T001")
    assert Path(out) == tmp_path / "~" / "trace_snapshot" / "env_snapshot.json" and Path(out).is_file()

    for bad_files, bad_dir in ((["ok.txt"], str(blocker)), (["bad\x85.txt"], str(task_dir))):
        with pytest.raises(ValueError):
            sandbox.attach_local_grader_files({}, SimpleNamespace(local_grader_files=bad_files), bad_dir)

    load_calls: list[str] = []
    def _record_load(path: str) -> dict[str, object]:
        load_calls.append(path)
        return {}
    monkeypatch.setattr(sandbox, "load_task_yaml", _record_load)
    for ty, td, trd, cfg in (
        ("", str(task_dir), str(tmp_path), None),
        (str(task_yaml), str(blocker), str(tmp_path), None),
        (str(task_yaml), str(task_dir), str(blocker / "traces"), None),
        (str(task_yaml), str(task_dir), str(tmp_path), f"{tmp_path / 'oc.json'}{os.sep}"),
        (str(task_yaml), str(task_dir), str(tmp_path), "bad\x85cfg.json"),
    ):
        with pytest.raises(ValueError):
            sandbox.execute_task_sandbox(ty, td, trd, model_config={}, config_path=cfg)
    assert load_calls == []
