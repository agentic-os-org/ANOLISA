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

"""Batch progress total and duration validation."""

from __future__ import annotations

import math
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from swe_runner.common.models import AgentResult, InstanceResult, SWEInstance
from swe_runner.run.execution import batch_progress as module
from swe_runner.run.execution.batch_progress import RichBatchProgress


def _result(instance_id: str = "inst-1", *, success: bool = True, duration: float = 1.25) -> InstanceResult:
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
        agent_result=AgentResult(raw_output="", patch=None, success=success, duration_seconds=duration),
        success=success,
    )


@pytest.mark.parametrize("bad", [None, True, False, 1.5, "2", [], {}, (1,)])
def test_total_instances_rejects_non_integers(bad: object) -> None:
    with pytest.raises(TypeError, match="non-negative integer"):
        RichBatchProgress(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [-1, -2, -100])
def test_total_instances_rejects_negative_values(bad: int) -> None:
    with pytest.raises(ValueError, match="non-negative"):
        RichBatchProgress(bad)


@pytest.mark.parametrize("total", [0, 1, 2, 100])
def test_total_instances_accepts_non_negative_integers(total: int) -> None:
    progress = MagicMock()
    progress.__enter__.return_value = progress
    progress.add_task.return_value = 7
    with (
        patch("swe_runner.run.execution.batch_progress.Progress", return_value=progress),
        RichBatchProgress(total) as reporter,
    ):
        assert reporter._total_instances == total
    progress.add_task.assert_called_once_with("Processing instances", total=total)
    for call in progress.add_task.call_args_list:
        assert call.kwargs["total"] == total


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0.0),
        (1, 1.0),
        (1.25, 1.25),
        (2.5, 2.5),
        (-1.0, 0.0),
        (float("nan"), 0.0),
        (float("inf"), 0.0),
        (float("-inf"), 0.0),
        (True, 0.0),
        (False, 0.0),
        (None, 0.0),
        ("1.0", 0.0),
    ],
)
def test_safe_duration_seconds_normalizes_invalid_values(value: object, expected: float) -> None:
    result = module._safe_duration_seconds(value)
    assert result == expected
    assert math.isfinite(result)
    assert result >= 0.0


def test_completion_description_formats_success_and_failure() -> None:
    success = module._completion_description(1, 2, "inst-1", True, 1.25)
    failure = module._completion_description(2, 2, "inst-2", False, 0.0)
    assert success == "[1/2] inst-1 \u2713 (1.2s)"
    assert failure == "[2/2] inst-2 \u2717 (0.0s)"
    for text in (success, failure):
        assert "[" in text and "]" in text


def test_completion_description_escapes_markup() -> None:
    text = module._completion_description(1, 1, "x[/bold]y", True, 1.0)
    assert "x" in text and "y" in text
    assert "[/bold]" in text
    assert text.endswith("(1.0s)")


@pytest.mark.parametrize("duration", [float("nan"), float("inf"), -5.0])
def test_record_completion_uses_safe_duration(duration: float) -> None:
    progress = MagicMock()
    progress.__enter__.return_value = progress
    progress.add_task.return_value = 123
    with (
        patch("swe_runner.run.execution.batch_progress.Progress", return_value=progress),
        RichBatchProgress(1) as reporter,
    ):
        reporter.record_completion(_result("inst-1", duration=duration), workers=1)
    description = progress.update.call_args.kwargs["description"]
    assert description.endswith("(0.0s)")
    assert "nan" not in description
    assert "inf" not in description
    assert "-5" not in description


def test_invalid_totals_are_rejected_in_a_loop() -> None:
    for bad in (None, True, 1.5, "2", []):
        try:
            RichBatchProgress(bad)  # type: ignore[arg-type]
        except TypeError:
            continue
        raise AssertionError(bad)
    for bad in (-1, -5):
        if not isinstance(bad, int):
            raise AssertionError(bad)
        with pytest.raises(ValueError):
            RichBatchProgress(bad)


def test_safe_duration_loop_keeps_only_finite_non_negative_values() -> None:
    cases = [(0, 0.0), (1, 1.0), (2.5, 2.5), (-1.0, 0.0), (float("nan"), 0.0)]
    for value, expected in cases:
        result = module._safe_duration_seconds(value)
        if result != expected:
            raise AssertionError((value, result))
        assert result >= 0.0 and math.isfinite(result)


def test_completion_description_loop_checks_status_and_counts() -> None:
    for index, success in enumerate((True, False), start=1):
        text = module._completion_description(index, 2, f"inst-{index}", success, 1.0)
        marker = "\u2713" if success else "\u2717"
        if marker not in text:
            raise AssertionError(text)
        assert f"[{index}/2]" in text and "(1.0s)" in text


def test_record_completion_safe_duration_loop() -> None:
    for duration in (float("nan"), float("inf"), -2.0):
        progress = MagicMock()
        progress.__enter__.return_value = progress
        progress.add_task.return_value = 11
        with (
            patch("swe_runner.run.execution.batch_progress.Progress", return_value=progress),
            RichBatchProgress(1) as reporter,
        ):
            reporter.record_completion(_result(duration=duration), workers=1)
        description = progress.update.call_args.kwargs["description"]
        if not description.endswith("(0.0s)"):
            raise AssertionError(description)
