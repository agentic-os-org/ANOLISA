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

"""Output directory validation tests for instance completion fallback."""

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


def _invoke(tmp_path: Path, output_dir: object, store: object = None,
            prepared: PreparedAgentRun | None = None, patch_value: str = "diff") -> InstanceResult:
    prepared = _prepared(tmp_path) if prepared is None else prepared
    result = AgentResult(raw_output="ok", patch=None, success=True, duration_seconds=1.0)
    with patch("swe_runner.run.workspace.patches.extract_patch", return_value=patch_value):
        return complete_instance_run(agent_name="cosh", prepared=prepared, agent_result=result,
                                     output_dir=output_dir, output_store=store)


def _assert_injected_accepts(tmp_path: Path, output_dir: object) -> None:
    store = RunOutputStore(tmp_path / "injected")
    completed = _invoke(tmp_path, output_dir, store)
    assert completed.success and store.load_attempted_instance_ids() == {"inst-1"}


def _assert_fallback_rejects(tmp_path: Path, output_dir: object, match: str | None = None) -> tuple[PreparedAgentRun, Mock]:
    cleanup = Mock()
    prepared = _prepared(tmp_path, cleanup)
    with pytest.raises(ValueError, match=match):
        _invoke(tmp_path, output_dir, prepared=prepared)
    cleanup.assert_not_called()
    assert prepared.cleanup_callbacks == [cleanup]
    return prepared, cleanup


def test_blank_output_dir_rejected_only_without_injected_store(tmp_path: Path) -> None:
    _assert_injected_accepts(tmp_path, "")
    _assert_fallback_rejects(tmp_path, "")


def test_whitespace_output_dir_rejected_only_without_injected_store(tmp_path: Path) -> None:
    _assert_injected_accepts(tmp_path, "   ")
    _assert_fallback_rejects(tmp_path, "   ")


def test_nul_control_output_dir_rejected_only_without_injected_store(tmp_path: Path) -> None:
    _assert_injected_accepts(tmp_path, "bad\x00p")
    _assert_fallback_rejects(tmp_path, "bad\x00p")


def test_newline_control_output_dir_rejected_only_without_injected_store(tmp_path: Path) -> None:
    _assert_injected_accepts(tmp_path, "bad\np")
    _assert_fallback_rejects(tmp_path, "bad\np")


def test_del_control_output_dir_rejected_only_without_injected_store(tmp_path: Path) -> None:
    _assert_injected_accepts(tmp_path, "bad\x7fp")
    _assert_fallback_rejects(tmp_path, "bad\x7fp")


def test_c1_control_output_dir_rejected_only_without_injected_store(tmp_path: Path) -> None:
    _assert_injected_accepts(tmp_path, "bad\u0085p")
    _assert_fallback_rejects(tmp_path, "bad\u0085p")


def test_tilde_with_unavailable_home_rejected_only_without_injected_store(tmp_path: Path) -> None:
    with patch("swe_runner.common.path_validation._has_available_home", return_value=False):
        _assert_injected_accepts(tmp_path, "~/out")
        _assert_fallback_rejects(tmp_path, "~/out", "home directory is unavailable")


def test_file_output_dir_rejected_only_without_injected_store(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    _assert_injected_accepts(tmp_path, blocker)
    _assert_fallback_rejects(tmp_path, blocker)


def test_non_directory_ancestor_rejected_only_without_injected_store(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    _assert_injected_accepts(tmp_path, blocker / "nested")
    _assert_fallback_rejects(tmp_path, blocker / "nested")


def test_fallback_invalid_dir_skips_finalize_and_cleanup(tmp_path: Path) -> None:
    _assert_injected_accepts(tmp_path, "")
    cleanup = Mock()
    prepared = _prepared(tmp_path, cleanup)
    with patch("swe_runner.run.execution.complete.finalize_instance_result") as finalize:
        with pytest.raises(ValueError):
            _invoke(tmp_path, "", prepared=prepared)
    finalize.assert_not_called()
    cleanup.assert_not_called()


def test_fallback_invalid_dir_skips_default_store_construction(tmp_path: Path) -> None:
    _assert_injected_accepts(tmp_path, "")
    cleanup = Mock()
    prepared = _prepared(tmp_path, cleanup)
    with patch("swe_runner.run.execution.complete.RunOutputStore", side_effect=AssertionError("built")):
        with pytest.raises(ValueError):
            _invoke(tmp_path, "", prepared=prepared)
    cleanup.assert_not_called()


def test_fallback_valid_dir_creates_store_and_saves_result(tmp_path: Path) -> None:
    _assert_injected_accepts(tmp_path, "")
    cleanup = Mock()
    output_dir = tmp_path / "fallback"
    completed = _invoke(tmp_path, output_dir, prepared=_prepared(tmp_path, cleanup), patch_value="fallback-patch")
    predictions = json.loads((output_dir / "preds.json").read_bytes())
    assert completed.success and predictions["inst-1"]["model_patch"] == "fallback-patch"
    cleanup.assert_called_once_with()


def test_fallback_cleanup_callback_runs_on_valid_dir(tmp_path: Path) -> None:
    _assert_injected_accepts(tmp_path, "")
    cleanup = Mock()
    completed = _invoke(tmp_path, tmp_path / "fallback", prepared=_prepared(tmp_path, cleanup))
    assert completed.success is True
    cleanup.assert_called_once_with()


def test_fallback_invalid_dir_preserves_cleanup_callbacks(tmp_path: Path) -> None:
    _assert_injected_accepts(tmp_path, "")
    prepared, cleanup = _assert_fallback_rejects(tmp_path, "")
    assert prepared.cleanup_callbacks == [cleanup]


def test_fallback_store_save_failure_propagates_after_cleanup(tmp_path: Path) -> None:
    _assert_injected_accepts(tmp_path, "")
    cleanup = Mock()
    with patch.object(RunOutputStore, "save_instance_result", side_effect=RuntimeError("disk full")):
        with pytest.raises(RuntimeError, match="disk full"):
            _invoke(tmp_path, tmp_path / "fallback", prepared=_prepared(tmp_path, cleanup))
    cleanup.assert_called_once_with()


def test_none_output_dir_rejected_only_without_injected_store(tmp_path: Path) -> None:
    _assert_injected_accepts(tmp_path, None)
    cleanup = Mock()
    prepared = _prepared(tmp_path, cleanup)
    with pytest.raises(TypeError):
        _invoke(tmp_path, None, prepared=prepared)
    cleanup.assert_not_called()


def test_fallback_invalid_file_dir_does_not_modify_blocker(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("keep", encoding="utf-8")
    _assert_injected_accepts(tmp_path, blocker)
    _assert_fallback_rejects(tmp_path, blocker)
    assert blocker.read_text(encoding="utf-8") == "keep"


def test_fallback_relative_output_dir_creates_resolved_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    _assert_injected_accepts(tmp_path, "")
    cleanup = Mock()
    completed = _invoke(tmp_path, "relative-run", prepared=_prepared(tmp_path, cleanup))
    assert completed.success and (tmp_path / "relative-run" / "preds.json").is_file()
    cleanup.assert_called_once_with()


def test_fallback_anchored_tilde_output_dir_is_not_expanded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    _assert_injected_accepts(tmp_path, "")
    cleanup = Mock()
    completed = _invoke(tmp_path, "./~/anchored", prepared=_prepared(tmp_path, cleanup))
    assert completed.success and (tmp_path / "~" / "anchored" / "preds.json").is_file()
    cleanup.assert_called_once_with()
