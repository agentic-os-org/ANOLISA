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

"""Partial metadata failures must not replace the original batch error."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.common.models import (
    AgentConfig,
    AgentResult,
    DatasetConfig,
    InstanceResult,
    OutputConfig,
    Settings,
    SWEInstance,
)
from swe_runner.run.io.output_store import RunOutputStore, load_run_metadata
from swe_runner.run.session import RunSession


def _instance(instance_id: str) -> SWEInstance:
    return SWEInstance(
        instance_id=instance_id,
        repo="test/repo",
        version="1.0",
        base_commit="abc123",
        problem_statement="fix bug",
        patch="diff",
        test_patch="test diff",
    )


def _result(instance_id: str) -> InstanceResult:
    return InstanceResult(
        instance=_instance(instance_id),
        prediction=None,
        agent_result=AgentResult(
            raw_output="output",
            patch="diff",
            success=True,
            duration_seconds=1.0,
            metadata={"session_id": f"session-{instance_id}"},
        ),
        success=True,
    )


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        agent=AgentConfig(name="cosh"),
        dataset=DatasetConfig(subset="lite", split="test"),
        output=OutputConfig(output_dir=tmp_path),
    )


def _run_aborted_batch(tmp_path: Path, metadata_error: BaseException, batch_error: BaseException) -> None:
    settings = _settings(tmp_path)
    first = _result("first")
    try:
        with (
            patch("swe_runner.run.session.check_agent_environment"),
            patch("swe_runner.run.session.get_agent"),
            patch("swe_runner.run.session.load_dataset", return_value=[first.instance, _instance("second")]),
            patch("swe_runner.run.session.Orchestrator.run_single", side_effect=[first, batch_error]),
            patch.object(RunOutputStore, "write_run_metadata", side_effect=metadata_error) as write,
        ):
            RunSession(settings).execute()
    except BaseException as exc:
        assert type(exc) is type(batch_error)
        assert str(exc) == str(batch_error)
    else:
        raise AssertionError("expected the batch error to propagate")
    write.assert_called_once()


def test_partial_metadata_interrupts_do_not_replace_batch_error(tmp_path: Path) -> None:
    for metadata_error in (KeyboardInterrupt("metadata interrupted"), SystemExit("metadata exit")):
        _run_aborted_batch(tmp_path, metadata_error, RuntimeError("batch failed"))


def test_partial_metadata_interrupt_preserves_keyboard_interrupt_batch_error(tmp_path: Path) -> None:
    for metadata_error in (SystemExit("metadata exit"), RuntimeError("metadata failed")):
        _run_aborted_batch(tmp_path, metadata_error, KeyboardInterrupt("batch interrupted"))


def test_partial_metadata_interrupt_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _settings(tmp_path)
    first = _result("first")
    for metadata_error in (KeyboardInterrupt("metadata interrupted"), SystemExit("metadata exit")):
        caplog.clear()
        try:
            with (
                patch("swe_runner.run.session.check_agent_environment"),
                patch("swe_runner.run.session.get_agent"),
                patch("swe_runner.run.session.load_dataset", return_value=[first.instance, _instance("second")]),
                patch(
                    "swe_runner.run.session.Orchestrator.run_single",
                    side_effect=[first, RuntimeError("batch failed")],
                ),
                patch.object(RunOutputStore, "write_run_metadata", side_effect=metadata_error),
                caplog.at_level(logging.ERROR, logger="swe_runner.run.session"),
            ):
                RunSession(settings).execute()
        except BaseException as exc:
            assert isinstance(exc, RuntimeError)
            assert str(exc) == "batch failed"
        else:
            raise AssertionError("expected the batch error to propagate")

        messages = [record.getMessage() for record in caplog.records]
        assert any(message.startswith("SESSION_PARTIAL_METADATA_FAILED") for message in messages)


def test_partial_metadata_write_success_still_records_completed_attempt(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    first = _result("first")
    with (
        patch("swe_runner.run.session.check_agent_environment"),
        patch("swe_runner.run.session.get_agent"),
        patch("swe_runner.run.session.load_dataset", return_value=[first.instance, _instance("second")]),
        patch("swe_runner.run.session.Orchestrator.run_single", side_effect=[first, RuntimeError("batch failed")]),
        pytest.raises(RuntimeError, match="batch failed"),
    ):
        RunSession(settings).execute()

    saved = load_run_metadata(tmp_path / "run_metadata.json")
    assert saved["session_ids"] == {"first": "session-first"}
    assert [saved[key] for key in ("attempt_count", "succeeded", "failed")] == [1, 1, 0]


def test_abort_before_any_result_does_not_write_metadata(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    with (
        patch("swe_runner.run.session.check_agent_environment"),
        patch("swe_runner.run.session.get_agent"),
        patch("swe_runner.run.session.load_dataset", return_value=[_instance("first")]),
        patch("swe_runner.run.session.Orchestrator.run_single", side_effect=RuntimeError("batch failed")),
        patch.object(RunOutputStore, "write_run_metadata", side_effect=KeyboardInterrupt("must not be called")) as write,
        pytest.raises(RuntimeError, match="batch failed"),
    ):
        RunSession(settings).execute()
    write.assert_not_called()
    assert not (tmp_path / "run_metadata.json").exists()
