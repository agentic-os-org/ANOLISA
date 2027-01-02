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

"""Tests for single-instance lifecycle orchestration."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from swe_runner.agents import AgentAdapter, PreparedAgentRun
from swe_runner.common.models import AgentResult, InstanceResult, Settings, SWEInstance
from swe_runner.run.execution.complete import complete_instance_run
from swe_runner.run.execution.instance_lifecycle import InstanceRunLifecycle
from swe_runner.run.execution.instance_runner import run_instance
from swe_runner.run.io.input_manifest import write_input_manifest
from swe_runner.run.io.output_store import RunOutputStore


def _instance(instance_id: str = "inst-1") -> SWEInstance:
    return SWEInstance(
        instance_id=instance_id,
        repo="example/repo",
        version="1.0",
        base_commit="abc123",
        problem_statement="Fix it",
        patch="",
        test_patch="",
    )


def _prepared(instance: SWEInstance, *, cleanup: Mock | None = None) -> PreparedAgentRun:
    return PreparedAgentRun(
        instance=instance,
        settings=Settings(),
        work_dir=Path("/tmp/work"),
        prompt="Fix it",
        timeout=1200,
        max_turns=0,
        metadata={"session_id": "sess-1"},
        cleanup_callbacks=[cleanup] if cleanup is not None else [],
    )


class FakeAdapter(AgentAdapter):
    def __init__(
        self,
        *,
        prepared: PreparedAgentRun | None = None,
        prepare_error: Exception | None = None,
        run_error: Exception | None = None,
    ) -> None:
        self.prepared = prepared
        self.prepare_error = prepare_error
        self.run_error = run_error
        self.run_calls = 0

    @property
    def name(self) -> str:
        return "fake"

    def prepare(self, instance: SWEInstance, settings: Settings) -> PreparedAgentRun:
        del settings
        if self.prepare_error is not None:
            raise self.prepare_error
        if self.prepared is not None:
            return self.prepared
        return _prepared(instance)

    def run(self, prepared: PreparedAgentRun) -> AgentResult:
        del prepared
        self.run_calls += 1
        if self.run_error is not None:
            raise self.run_error
        return AgentResult(raw_output="ok", patch=None, success=True, duration_seconds=1.0)


class UnformattableError(RuntimeError):
    def __str__(self) -> str:
        raise ValueError("cannot format error message")


class InvalidErrorMessage:
    def __str__(self) -> str:
        return b"invalid response"  # type: ignore[return-value]


def test_prepare_failure_is_saved_without_running_agent(tmp_path: Path) -> None:
    adapter = FakeAdapter(prepare_error=RuntimeError("docker unavailable"))

    result = InstanceRunLifecycle(adapter, Settings(), tmp_path).run(_instance())

    assert result.success is False
    assert result.agent_result.error == "Prepare error: docker unavailable"
    assert adapter.run_calls == 0
    assert (tmp_path / "results" / "inst-1.json").exists()


def test_manifest_failure_cleans_prepared_run_and_saves_failure(tmp_path: Path) -> None:
    instance = _instance()
    cleanup = Mock()
    prepared = _prepared(instance, cleanup=cleanup)
    prepared.metadata["docker_image_name"] = "test-image"
    adapter = FakeAdapter(prepared=prepared)

    with patch(
        "swe_runner.run.execution.instance_lifecycle.write_input_manifest", side_effect=RuntimeError("manifest boom")
    ):
        result = InstanceRunLifecycle(adapter, Settings(), tmp_path).run(instance)

    assert result.success is False
    assert result.agent_result.error == "Input manifest error: manifest boom"
    assert adapter.run_calls == 0
    cleanup.assert_called_once_with()
    summary = json.loads((tmp_path / "results" / "inst-1.json").read_bytes())
    assert summary["metadata"] == {"session_id": "sess-1", "docker_image_name": "test-image"}


@pytest.mark.parametrize("blocked", [".", "nested"])
def test_profile_scan_error_keeps_manifest_and_stops_agent(tmp_path: Path, blocked: str) -> None:
    profile = tmp_path / "profile"
    (profile / "nested").mkdir(parents=True)
    (profile / "config").write_bytes(b"root")
    (profile / "nested" / "input").write_bytes(b"nested")
    instance = _instance()
    cleanup = Mock()
    prepared = _prepared(instance, cleanup=cleanup)
    prepared.work_dir = tmp_path / "repo"
    prepared.metadata.update(openclaw_profile_dir=str(profile), docker_image_name="test-image")
    adapter = FakeAdapter(prepared=prepared)
    manifest = write_input_manifest(tmp_path, agent_name=adapter.name, prepared=prepared)
    saved = manifest.read_bytes()
    assert json.loads(saved)["files"]["openclaw_profile_dir"]["file_count"] == 2
    scan = os.scandir

    def fail_listing(directory):
        if directory in (profile / blocked, str(profile / blocked)):
            raise PermissionError("profile listing denied")
        return scan(directory)

    with patch("os.scandir", side_effect=fail_listing):
        result = InstanceRunLifecycle(adapter, Settings(), tmp_path).run(instance)

    assert result.agent_result.error == "Input manifest error: profile listing denied"
    assert not result.success
    assert adapter.run_calls == 0
    cleanup.assert_called_once_with()
    assert manifest.read_bytes() == saved


def test_completed_run_saves_results_and_predictions_in_injected_store(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path / "custom")
    lifecycle = InstanceRunLifecycle(FakeAdapter(), Settings(), tmp_path, output_store=store)
    with (
        patch(
            "swe_runner.run.execution.instance_lifecycle.write_input_manifest", return_value=tmp_path / "manifest.json"
        ),
        patch("swe_runner.run.workspace.patches.extract_patch", return_value="my-patch"),
    ):
        result = lifecycle.run(_instance())

    assert result.success
    assert json.loads(store.predictions_path.read_bytes())["inst-1"]["model_patch"] == "my-patch"
    assert store.load_attempted_instance_ids() == {"inst-1"}
    assert not (tmp_path / "preds.json").exists()
    assert not (tmp_path / "results").exists()


def test_completion_ignores_unused_output_dir_with_injected_store(tmp_path: Path) -> None:
    cleanup = Mock()
    store = RunOutputStore(tmp_path / "custom")

    with patch("swe_runner.run.workspace.patches.extract_patch", return_value="my-patch"):
        result = complete_instance_run(
            agent_name="fake",
            prepared=_prepared(_instance(), cleanup=cleanup),
            agent_result=AgentResult(raw_output="ok", patch=None, success=True, duration_seconds=1.0),
            output_dir="",
            output_store=store,
        )

    assert result.success
    cleanup.assert_called_once_with()
    assert json.loads(store.predictions_path.read_bytes())["inst-1"]["model_patch"] == "my-patch"
    assert store.load_attempted_instance_ids() == {"inst-1"}


def test_agent_failure_is_passed_to_finalizer_with_prepared_metadata(tmp_path: Path) -> None:
    instance = _instance()
    prepared = _prepared(instance)
    adapter = FakeAdapter(prepared=prepared, run_error=RuntimeError("agent boom"))
    finalized_result = InstanceResult(
        instance=instance,
        prediction=None,
        agent_result=AgentResult(raw_output="agent boom", patch=None, success=False, duration_seconds=0.0),
        success=False,
    )

    with (
        patch(
            "swe_runner.run.execution.instance_lifecycle.write_input_manifest", return_value=tmp_path / "manifest.json"
        ),
        patch(
            "swe_runner.run.execution.instance_lifecycle.complete_instance_run", return_value=finalized_result
        ) as mock_complete,
    ):
        result = InstanceRunLifecycle(adapter, Settings(), tmp_path).run(instance)

    assert result is finalized_result
    agent_result = mock_complete.call_args.kwargs["agent_result"]
    assert agent_result.success is False
    assert agent_result.error == "agent boom"
    assert agent_result.metadata == {
        "session_id": "sess-1",
        "input_manifest_path": str(tmp_path / "manifest.json"),
    }


@pytest.mark.parametrize(
    ("exc", "expected_name"),
    [
        (TimeoutError(), "TimeoutError"),
        (RuntimeError("   \n\t "), "RuntimeError"),
    ],
)
def test_prepare_failure_falls_back_to_exception_type_when_message_is_blank(
    tmp_path: Path, exc: Exception, expected_name: str
) -> None:
    adapter = FakeAdapter(prepare_error=exc)

    result = InstanceRunLifecycle(adapter, Settings(), tmp_path).run(_instance())

    expected_error = f"Prepare error: {expected_name}"
    assert result.success is False
    assert result.agent_result.error == expected_error
    summary = json.loads((tmp_path / "results" / "inst-1.json").read_bytes())
    assert summary["error"] == expected_error


def test_prepare_failure_is_saved_when_exception_message_cannot_be_formatted(tmp_path: Path) -> None:
    adapter = FakeAdapter(prepare_error=UnformattableError())

    result = InstanceRunLifecycle(adapter, Settings(), tmp_path).run(_instance())

    assert result.success is False
    assert result.agent_result.error == "Prepare error: UnformattableError"
    assert adapter.run_calls == 0
    summary = json.loads((tmp_path / "results" / "inst-1.json").read_bytes())
    assert summary["error"] == "Prepare error: UnformattableError"


@pytest.mark.parametrize(
    ("exc", "expected_name"),
    [
        (OSError(), "OSError"),
        pytest.param(UnformattableError(), "UnformattableError", id="unformattable-message"),
    ],
)
def test_manifest_failure_falls_back_to_exception_type_when_message_is_unusable(
    tmp_path: Path, exc: Exception, expected_name: str
) -> None:
    instance = _instance()
    cleanup = Mock()
    adapter = FakeAdapter(prepared=_prepared(instance, cleanup=cleanup))

    with patch("swe_runner.run.execution.instance_lifecycle.write_input_manifest", side_effect=exc):
        result = InstanceRunLifecycle(adapter, Settings(), tmp_path).run(instance)

    expected_error = f"Input manifest error: {expected_name}"
    assert result.success is False
    assert result.agent_result.error == expected_error
    assert adapter.run_calls == 0
    cleanup.assert_called_once_with()
    summary = json.loads((tmp_path / "results" / "inst-1.json").read_bytes())
    assert summary["error"] == expected_error


@pytest.mark.parametrize(
    ("exc", "expected_name"),
    [
        (TimeoutError(), "TimeoutError"),
        (RuntimeError("  \t "), "RuntimeError"),
        pytest.param(UnformattableError(), "UnformattableError", id="unformattable-message"),
        pytest.param(RuntimeError(InvalidErrorMessage()), "RuntimeError", id="non-string-message"),
    ],
)
def test_agent_failure_persists_exception_type_when_message_is_unusable(
    tmp_path: Path, exc: Exception, expected_name: str
) -> None:
    instance = _instance()
    adapter = FakeAdapter(prepared=_prepared(instance), run_error=exc)

    with (
        patch(
            "swe_runner.run.execution.instance_lifecycle.write_input_manifest", return_value=tmp_path / "manifest.json"
        ),
        patch("swe_runner.run.workspace.patches.extract_patch", return_value=None),
    ):
        result = run_instance(adapter, Settings(), instance, tmp_path)

    assert result.success is False
    assert result.agent_result.error == expected_name
    assert result.agent_result.raw_output == expected_name
    summary = json.loads((tmp_path / "results" / "inst-1.json").read_bytes())
    assert summary["success"] is False
    assert summary["error"] == expected_name
