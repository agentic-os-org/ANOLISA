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

"""Regression tests for complete_instance_run output store selection."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from swe_runner.agents import PreparedAgentRun
from swe_runner.common.models import AgentResult, Settings, SWEInstance
from swe_runner.run.execution.complete import complete_instance_run
from swe_runner.run.io.output_store import RunOutputStore

SAMPLE_DIFF = "diff --git a/foo.py b/foo.py\n@@ -1 +1 @@\n-old\n+new\n"
BAD_KINDS = ["blank", "spaces", "nul", "newline", "tab", "del", "c1", "tilde", "file", "ancestor"]


def _instance() -> SWEInstance:
    return SWEInstance(
        instance_id="inst-1", repo="example/repo", version="1.0", base_commit="abc123",
        problem_statement="Fix it", patch="", test_patch="",
    )


def _prepared(cleanup: Mock) -> PreparedAgentRun:
    return PreparedAgentRun(
        instance=_instance(), settings=Settings(), work_dir=Path("/tmp/work"), prompt="Fix it",
        timeout=1200, max_turns=0, base_revision="base-rev", metadata={"session_id": "sess-1"},
        cleanup_callbacks=[cleanup],
    )


def _agent_result(*, success: bool = True, error: str | None = None) -> AgentResult:
    return AgentResult(
        raw_output="ok" if success else "agent failed", patch=None, success=success,
        duration_seconds=1.0, error=error,
    )


def _set_blank_home(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("USERPROFILE", "HOMEPATH") if os.name == "nt" else ("HOME",):
        monkeypatch.setenv(key, "")


def _bad_output_dir(tmp_path: Path, kind: str) -> Path | str:
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    return {
        "blank": "",
        "spaces": "   ",
        "nul": "bad\x00p",
        "newline": "bad\np",
        "tab": "bad\tp",
        "del": "bad\x7fp",
        "c1": "bad\u0085p",
        "tilde": "~/out",
        "file": blocker,
        "ancestor": blocker / "nested",
    }[kind]


@pytest.mark.parametrize("bad_kind", BAD_KINDS)
def test_injected_store_ignores_unused_invalid_output_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_kind: str
) -> None:
    _set_blank_home(monkeypatch)
    store = RunOutputStore(tmp_path / "store")
    cleanup = Mock()
    prepared = _prepared(cleanup)

    with patch("swe_runner.run.workspace.patches.extract_patch", return_value=SAMPLE_DIFF):
        result = complete_instance_run(
            agent_name="cosh", prepared=prepared, agent_result=_agent_result(),
            output_dir=_bad_output_dir(tmp_path, bad_kind), output_store=store,
        )

    assert result.success is True
    assert result.prediction is not None and result.prediction.model_patch == SAMPLE_DIFF
    cleanup.assert_called_once_with()
    predictions = json.loads(store.predictions_path.read_text(encoding="utf-8"))
    assert predictions["inst-1"]["model_patch"] == SAMPLE_DIFF
    summary = json.loads((store.results_dir / "inst-1.json").read_text(encoding="utf-8"))
    assert summary["success"] is True and summary["patch_produced"] is True


def test_injected_store_saves_failed_result_with_invalid_unused_output_dir(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path / "store")
    cleanup = Mock()
    prepared = _prepared(cleanup)

    with patch("swe_runner.run.workspace.patches.extract_patch", return_value=None):
        result = complete_instance_run(
            agent_name="cosh", prepared=prepared,
            agent_result=_agent_result(success=False, error="agent failed"),
            output_dir="", output_store=store,
        )

    assert result.success is False and result.prediction is None
    cleanup.assert_called_once_with()
    assert not store.predictions_path.exists()
    summary = json.loads((store.results_dir / "inst-1.json").read_text(encoding="utf-8"))
    assert summary["success"] is False and summary["error"] == "agent failed"


def test_default_store_still_validates_output_dir_before_finalize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_blank_home(monkeypatch)
    cleanup = Mock()
    prepared = _prepared(cleanup)

    with patch("swe_runner.run.execution.complete.finalize_instance_result") as finalize_mock:
        for bad_kind in BAD_KINDS:
            with pytest.raises(ValueError):
                complete_instance_run(
                    agent_name="cosh", prepared=prepared, agent_result=_agent_result(),
                    output_dir=_bad_output_dir(tmp_path, bad_kind),
                )

    finalize_mock.assert_not_called()
    cleanup.assert_not_called()


def test_injected_store_does_not_create_unused_output_dir(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path / "store")
    for name in ("unused-a", "unused-b"):
        prepared = _prepared(Mock())
        with patch("swe_runner.run.workspace.patches.extract_patch", return_value=SAMPLE_DIFF):
            result = complete_instance_run(
                agent_name="cosh", prepared=prepared, agent_result=_agent_result(),
                output_dir=tmp_path / name, output_store=store,
            )
        assert result.success is True
        assert not (tmp_path / name).exists()


def test_default_store_creates_output_dir_and_saves(tmp_path: Path) -> None:
    for name in ("out-a", "out-b"):
        output_dir = tmp_path / name
        prepared = _prepared(Mock())
        with patch("swe_runner.run.workspace.patches.extract_patch", return_value=SAMPLE_DIFF):
            result = complete_instance_run(
                agent_name="cosh", prepared=prepared, agent_result=_agent_result(),
                output_dir=output_dir,
            )
        assert result.success is True
        assert (output_dir / "preds.json").exists()


def test_injected_store_preserves_failed_result_on_post_processing_error(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path / "store")
    for error in ("git failed", "diff failed"):
        cleanup = Mock()
        prepared = _prepared(cleanup)
        with patch("swe_runner.run.workspace.patches.extract_patch", side_effect=RuntimeError(error)):
            result = complete_instance_run(
                agent_name="cosh", prepared=prepared, agent_result=_agent_result(),
                output_dir="", output_store=store,
            )
        assert result.success is False
        assert result.agent_result.error == f"Post-processing error: {error}"
        cleanup.assert_called_once_with()


def test_injected_store_skips_output_dir_resolution(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path / "store")
    for output_dir in ("unused", "~/unused"):
        prepared = _prepared(Mock())
        with (
            patch("swe_runner.run.execution.complete.resolve_directory_path") as resolve_mock,
            patch("swe_runner.run.workspace.patches.extract_patch", return_value=SAMPLE_DIFF),
        ):
            result = complete_instance_run(
                agent_name="cosh", prepared=prepared, agent_result=_agent_result(),
                output_dir=output_dir, output_store=store,
            )
        assert result.success is True
        resolve_mock.assert_not_called()
