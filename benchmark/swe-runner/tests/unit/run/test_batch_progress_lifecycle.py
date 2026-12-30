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

"""Batch progress lifecycle behavior around start, stop, and re-entry."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from swe_runner.common.models import AgentResult, InstanceResult, SWEInstance
from swe_runner.run.execution import batch_progress as module
from swe_runner.run.execution.batch_progress import RichBatchProgress


def _result(instance_id: str = "inst-1", *, duration: float = 2.34) -> InstanceResult:
    instance = SWEInstance(
        instance_id=instance_id,
        repo="example/repo",
        version="1.0",
        base_commit="abc123",
        problem_statement="Fix",
        patch="",
        test_patch="",
    )
    return InstanceResult(
        instance=instance,
        prediction=None,
        agent_result=AgentResult(raw_output="", patch=None, success=True, duration_seconds=duration),
        success=True,
    )


def _mock_progress() -> MagicMock:
    progress = MagicMock()
    progress.__enter__.return_value = progress
    progress.add_task.return_value = 123
    return progress


def test_record_completion_before_start_raises() -> None:
    reporter = RichBatchProgress(1)
    with pytest.raises(RuntimeError, match="not been started"):
        reporter.record_completion(_result(), workers=1)


def test_record_completion_after_exit_raises() -> None:
    progress = _mock_progress()
    with (
        patch("swe_runner.run.execution.batch_progress.Progress", return_value=progress),
        RichBatchProgress(1) as reporter,
    ):
        reporter.record_completion(_result(), workers=1)
    with pytest.raises(RuntimeError, match="not been started"):
        reporter.record_completion(_result(), workers=1)


def test_reenter_after_exit_adds_a_new_task() -> None:
    progress = _mock_progress()
    progress.add_task.side_effect = [123, 456]
    with patch("swe_runner.run.execution.batch_progress.Progress", return_value=progress):
        reporter = RichBatchProgress(1)
        with reporter:
            reporter.record_completion(_result(), workers=1)
        with reporter:
            reporter.record_completion(_result(), workers=1)
    assert progress.add_task.call_count == 2
    assert progress.update.call_count == 2
    for call in progress.update.call_args_list:
        assert call.args[0] in {123, 456}


def test_double_enter_while_active_raises() -> None:
    progress = _mock_progress()
    with (
        patch("swe_runner.run.execution.batch_progress.Progress", return_value=progress),
        RichBatchProgress(1) as reporter,
    ):
        with pytest.raises(RuntimeError, match="already been started"):
            reporter.__enter__()
        reporter.record_completion(_result(), workers=1)
    progress.add_task.assert_called_once()
    for call in progress.update.call_args_list:
        assert call.args[0] == 123


def test_add_task_failure_exits_progress_and_allows_retry() -> None:
    progress = _mock_progress()
    progress.add_task.side_effect = [RuntimeError("add failed"), 123]
    with patch("swe_runner.run.execution.batch_progress.Progress", return_value=progress):
        reporter = RichBatchProgress(1)
        with pytest.raises(RuntimeError, match="add failed"):
            reporter.__enter__()
        progress.__exit__.assert_called_once_with(None, None, None)
        assert reporter._task_id is None
        with reporter:
            reporter.record_completion(_result(), workers=1)
    for call in progress.update.call_args_list:
        assert call.args[0] == 123


def test_exit_clears_task_id_even_when_progress_exit_raises() -> None:
    progress = _mock_progress()
    progress.__exit__.side_effect = RuntimeError("stop failed")
    with patch("swe_runner.run.execution.batch_progress.Progress", return_value=progress):
        reporter = RichBatchProgress(1)
        with pytest.raises(RuntimeError, match="stop failed"):
            with reporter:
                reporter.record_completion(_result(), workers=1)
        assert reporter._task_id is None
        with pytest.raises(RuntimeError, match="not been started"):
            reporter.record_completion(_result(), workers=1)


def test_zero_total_can_enter_and_exit_without_recording() -> None:
    progress = _mock_progress()
    with (
        patch("swe_runner.run.execution.batch_progress.Progress", return_value=progress),
        RichBatchProgress(0) as reporter,
    ):
        assert reporter._completed_count == 0
    progress.add_task.assert_called_once_with("Processing instances", total=0)
    progress.update.assert_not_called()
    for call in progress.advance.call_args_list:
        assert call.args[0] == 123


def test_record_completion_formats_ordinary_duration_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    progress = _mock_progress()
    with (
        caplog.at_level(logging.INFO, logger="swe_runner.run.execution.batch_progress"),
        patch("swe_runner.run.execution.batch_progress.Progress", return_value=progress),
        RichBatchProgress(1) as reporter,
    ):
        reporter.record_completion(_result("inst-1", duration=2.34), workers=4)
    assert progress.update.call_args.kwargs["description"] == "[1/1] inst-1 \u2713 (2.3s)"
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1
    assert "duration=2.34s" in messages[0]
    for text in ("index=1/1", "workers=4", "success=True"):
        assert text in messages[0]


def test_lifecycle_repeat_loop_reuses_reporter_after_exit() -> None:
    progress = _mock_progress()
    progress.add_task.side_effect = [1, 2, 3]
    with patch("swe_runner.run.execution.batch_progress.Progress", return_value=progress):
        reporter = RichBatchProgress(1)
        for _ in range(3):
            with reporter:
                reporter.record_completion(_result(), workers=1)
            if reporter._task_id is not None:
                raise AssertionError(reporter._task_id)
    assert progress.add_task.call_count == 3
    for call in progress.update.call_args_list:
        assert call.args[0] in {1, 2, 3}


def test_record_before_start_and_after_exit_loop() -> None:
    progress = _mock_progress()
    with patch("swe_runner.run.execution.batch_progress.Progress", return_value=progress):
        reporter = RichBatchProgress(1)
        for phase in ("before", "after"):
            if phase == "after":
                with reporter:
                    pass
            try:
                reporter.record_completion(_result(), workers=1)
            except RuntimeError:
                continue
            raise AssertionError(phase)


def test_missing_task_id_helper_loop() -> None:
    for value in (None, 0, 123):
        if value is None:
            with pytest.raises(RuntimeError):
                module._require_started_task_id(value)
        else:
            assert module._require_started_task_id(value) == value
