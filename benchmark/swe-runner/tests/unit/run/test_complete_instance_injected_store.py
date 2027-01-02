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

"""Completion tests for callers that inject an output store."""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from swe_runner.agents import PreparedAgentRun
from swe_runner.common.models import AgentResult, InstanceResult, Settings, SWEInstance
from swe_runner.run.execution.complete import complete_instance_run
from swe_runner.run.io.output_store import RunOutputStore


def _prepared(tmp_path: Path, cleanup: Mock | None = None) -> PreparedAgentRun:
    instance = SWEInstance(instance_id="inst-1", repo="example/repo", version="1.0",
                           base_commit="abc123", problem_statement="Fix it", patch="", test_patch="")
    return PreparedAgentRun(instance=instance, settings=Settings(), work_dir=tmp_path / "work",
                            prompt="Fix it", timeout=1200, max_turns=0, base_revision="base-rev",
                            cleanup_callbacks=[] if cleanup is None else [cleanup])


def _invoke(tmp_path: Path, output_dir: object, store: object, prepared: PreparedAgentRun | None = None,
            patch_value: str = "diff") -> InstanceResult:
    prepared = _prepared(tmp_path) if prepared is None else prepared
    result = AgentResult(raw_output="ok", patch=None, success=True, duration_seconds=1.0)
    with patch("swe_runner.run.workspace.patches.extract_patch", return_value=patch_value):
        return complete_instance_run(agent_name="cosh", prepared=prepared, agent_result=result,
                                     output_dir=output_dir, output_store=store)


def _complete(tmp_path: Path, output_dir: object = "", store: object = None,
              prepared: PreparedAgentRun | None = None, patch_value: str = "diff") -> tuple[InstanceResult, object]:
    selected = RunOutputStore(tmp_path / "store") if store is None else store
    return _invoke(tmp_path, output_dir, selected, prepared, patch_value), selected


def test_blank_output_dir_uses_injected_store(tmp_path: Path) -> None:
    completed, store = _complete(tmp_path, "")
    assert completed.success and store.load_attempted_instance_ids() == {"inst-1"}


def test_whitespace_output_dir_uses_injected_store(tmp_path: Path) -> None:
    completed, store = _complete(tmp_path, "   ")
    assert completed.success and store.load_attempted_instance_ids() == {"inst-1"}


def test_nul_control_output_dir_uses_injected_store(tmp_path: Path) -> None:
    completed, store = _complete(tmp_path, "bad\x00path")
    assert completed.success and store.load_attempted_instance_ids() == {"inst-1"}


def test_newline_control_output_dir_uses_injected_store(tmp_path: Path) -> None:
    completed, store = _complete(tmp_path, "bad\npath")
    assert completed.success and store.load_attempted_instance_ids() == {"inst-1"}


def test_del_control_output_dir_uses_injected_store(tmp_path: Path) -> None:
    completed, store = _complete(tmp_path, "bad\x7fpath")
    assert completed.success and store.load_attempted_instance_ids() == {"inst-1"}


def test_c1_control_output_dir_uses_injected_store(tmp_path: Path) -> None:
    completed, store = _complete(tmp_path, "bad\u0085path")
    assert completed.success and store.load_attempted_instance_ids() == {"inst-1"}


def test_tilde_with_unavailable_home_uses_injected_store(tmp_path: Path) -> None:
    with patch("swe_runner.common.path_validation._has_available_home", return_value=False):
        completed, store = _complete(tmp_path, "~/out")
    assert completed.success and store.load_attempted_instance_ids() == {"inst-1"}


def test_file_output_dir_uses_injected_store(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    completed, store = _complete(tmp_path, blocker)
    assert completed.success and store.load_attempted_instance_ids() == {"inst-1"}


def test_non_directory_ancestor_uses_injected_store(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    completed, store = _complete(tmp_path, blocker / "nested")
    assert completed.success and store.load_attempted_instance_ids() == {"inst-1"}


def test_none_output_dir_uses_injected_store(tmp_path: Path) -> None:
    completed, store = _complete(tmp_path, None)
    assert completed.success and store.load_attempted_instance_ids() == {"inst-1"}


def test_injected_store_receives_finalized_result_identity(tmp_path: Path) -> None:
    saved: list[InstanceResult] = []
    store = Mock()
    store.save_instance_result.side_effect = saved.append
    completed, _ = _complete(tmp_path, "", store=store)
    assert saved == [completed] and completed.success is True


def test_injected_store_skips_default_store_construction(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path / "store")
    with patch("swe_runner.run.execution.complete.RunOutputStore", side_effect=AssertionError("built")):
        completed = _invoke(tmp_path, "", store)
    assert completed.success and store.load_attempted_instance_ids() == {"inst-1"}


def test_injected_store_skips_resolve_directory_path(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path / "store")
    with patch("swe_runner.run.execution.complete.resolve_directory_path", side_effect=AssertionError("resolved")):
        completed = _invoke(tmp_path, "", store)
    assert completed.success and store.load_attempted_instance_ids() == {"inst-1"}


def test_empty_patch_saves_failed_result_to_injected_store(tmp_path: Path) -> None:
    completed, store = _complete(tmp_path, "", patch_value="")
    assert completed.success is False and completed.agent_result.error == "No patch produced"
    assert store.load_attempted_instance_ids() == {"inst-1"}


def test_injected_store_still_runs_cleanup_callback(tmp_path: Path) -> None:
    cleanup = Mock()
    prepared = _prepared(tmp_path, cleanup)
    completed, _ = _complete(tmp_path, "", prepared=prepared)
    assert completed.success is True
    cleanup.assert_called_once_with()
    assert prepared.cleanup_callbacks == []


def test_injected_store_writes_prediction_and_result_files(tmp_path: Path) -> None:
    completed, store = _complete(tmp_path, "", patch_value="my-patch")
    predictions = json.loads(store.predictions_path.read_bytes())
    assert predictions["inst-1"]["model_patch"] == "my-patch" and completed.success is True
    assert (store.results_dir / "inst-1.json").is_file()


def test_list_output_dir_uses_injected_store(tmp_path: Path) -> None:
    completed, store = _complete(tmp_path, ["unused"])
    assert completed.success is True
    assert store.load_attempted_instance_ids() == {"inst-1"}
    predictions = json.loads(store.predictions_path.read_bytes())
    assert predictions["inst-1"]["model_patch"] == "diff"


def test_injected_store_accepts_minimal_custom_store(tmp_path: Path) -> None:
    saved: list[InstanceResult] = []

    class Store:
        def save_instance_result(self, result: InstanceResult) -> None:
            saved.append(result)

    completed = _invoke(tmp_path, "", Store())
    assert completed.success is True and saved == [completed]


def test_injected_store_runs_cleanup_callbacks_in_reverse_order(tmp_path: Path) -> None:
    calls: list[str] = []
    prepared = _prepared(tmp_path)
    prepared.cleanup_callbacks = [lambda: calls.append("first"), lambda: calls.append("second")]
    completed, _ = _complete(tmp_path, "", prepared=prepared)
    assert completed.success is True and calls == ["second", "first"]


def test_injected_store_save_failure_propagates_after_cleanup(tmp_path: Path) -> None:
    cleanup = Mock()
    store = Mock()
    store.save_instance_result.side_effect = RuntimeError("disk full")
    prepared = _prepared(tmp_path, cleanup)
    with pytest.raises(RuntimeError, match="disk full"):
        _invoke(tmp_path, "", store, prepared)
    cleanup.assert_called_once_with()
