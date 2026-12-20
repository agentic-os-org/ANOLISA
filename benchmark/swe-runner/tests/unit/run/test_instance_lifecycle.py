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
from pathlib import Path
from unittest.mock import Mock, patch

from swe_runner.agents import AgentAdapter, PreparedAgentRun
from swe_runner.common.models import AgentResult, InstanceResult, Settings, SWEInstance
from swe_runner.run.execution.complete import complete_instance_run
from swe_runner.run.execution.instance_lifecycle import InstanceRunLifecycle
from swe_runner.run.io.output_store import RunOutputStore
from swe_runner.run.io.report import RunReport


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


def _prepared(
    instance: SWEInstance,
    *,
    cleanup: Mock | None = None,
    metadata: dict[str, str] | None = None,
) -> PreparedAgentRun:
    return PreparedAgentRun(
        instance=instance,
        settings=Settings(),
        work_dir=Path("/tmp/work"),
        prompt="Fix it",
        timeout=1200,
        max_turns=0,
        metadata={"session_id": "sess-1"} if metadata is None else metadata,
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
    adapter = FakeAdapter(prepared=_prepared(instance, cleanup=cleanup))

    with patch(
        "swe_runner.run.execution.instance_lifecycle.write_input_manifest", side_effect=RuntimeError("manifest boom")
    ):
        result = InstanceRunLifecycle(adapter, Settings(), tmp_path).run(instance)

    assert result.success is False
    assert result.agent_result.error == "Input manifest error: manifest boom"
    assert result.agent_result.metadata == {"session_id": "sess-1"}
    assert adapter.run_calls == 0
    cleanup.assert_called_once_with()
    assert (tmp_path / "results" / "inst-1.json").exists()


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
    passed_store = mock_complete.call_args.kwargs["output_store"]
    assert isinstance(passed_store, RunOutputStore)
    assert passed_store.output_dir == tmp_path


def test_agent_failure_forwards_injected_output_store_through_completion(tmp_path: Path) -> None:
    instance = _instance()
    prepared = _prepared(instance, metadata={"docker_image_name": "swe/img:1.0", "session_id": "sess-1"})
    adapter = FakeAdapter(prepared=prepared, run_error=RuntimeError("agent boom"))
    default_dir = tmp_path / "default-output"
    store_dir = tmp_path / "custom-store"
    injected_store = RunOutputStore(store_dir)

    with (
        patch(
            "swe_runner.run.execution.instance_lifecycle.write_input_manifest",
            return_value=default_dir / "manifest.json",
        ),
        patch("swe_runner.run.execution.finalization.patches.extract_patch", return_value=None),
    ):
        result = InstanceRunLifecycle(adapter, Settings(), default_dir, output_store=injected_store).run(instance)

    assert result.success is False
    assert result.agent_result.error == "agent boom"
    saved_summary = store_dir / "results" / "inst-1.json"
    assert saved_summary.is_file()
    summary = json.loads(saved_summary.read_text(encoding="utf-8"))
    assert summary["error"] == "agent boom"
    assert summary["metadata"]["docker_image_name"] == "swe/img:1.0"
    assert not (default_dir / "results").exists()


def test_complete_instance_run_uses_injected_output_store(tmp_path: Path) -> None:
    instance = _instance()
    prepared = _prepared(instance)
    agent_result = AgentResult(raw_output="ok", patch=None, success=True, duration_seconds=1.0)
    injected_store = Mock(spec=RunOutputStore)
    default_output_dir = tmp_path / "unused-default-output"

    with patch(
        "swe_runner.run.execution.finalization.patches.extract_patch",
        return_value="diff --git a/foo.py b/foo.py\n@@ -1 +1 @@\n-a\n+b\n",
    ):
        result = complete_instance_run(
            agent_name="fake",
            prepared=prepared,
            agent_result=agent_result,
            output_dir=default_output_dir,
            output_store=injected_store,
        )

    assert result.success is True
    injected_store.save_instance_result.assert_called_once_with(result)
    assert not default_output_dir.exists()


def test_complete_instance_run_defaults_to_output_dir_store_when_none(tmp_path: Path) -> None:
    instance = _instance()
    prepared = _prepared(instance)
    agent_result = AgentResult(raw_output="ok", patch=None, success=True, duration_seconds=1.0)

    with patch(
        "swe_runner.run.execution.finalization.patches.extract_patch",
        return_value="diff --git a/foo.py b/foo.py\n@@ -1 +1 @@\n-a\n+b\n",
    ):
        result = complete_instance_run(
            agent_name="fake",
            prepared=prepared,
            agent_result=agent_result,
            output_dir=tmp_path,
        )

    assert result.success is True
    assert (tmp_path / "results" / "inst-1.json").exists()
    assert (tmp_path / "preds.json").exists()


def test_lifecycle_honors_injected_output_store_on_completion(tmp_path: Path) -> None:
    class RecordingOutputStore(RunOutputStore):
        def __init__(self, output_dir: Path) -> None:
            super().__init__(output_dir)
            self.saved: list[InstanceResult] = []

        def __len__(self) -> int:
            return len(self.saved)

        def save_instance_result(self, result: InstanceResult) -> None:
            self.saved.append(result)
            super().save_instance_result(result)

    instance = _instance()
    prepared = _prepared(instance, metadata={"docker_image_name": "swe/img:1.0", "session_id": "sess-1"})
    adapter = FakeAdapter(prepared=prepared)
    default_dir = tmp_path / "default-output"
    store_dir = tmp_path / "custom-store"
    injected_store = RecordingOutputStore(store_dir)
    assert not injected_store

    with (
        patch(
            "swe_runner.run.execution.instance_lifecycle.write_input_manifest",
            return_value=default_dir / "manifest.json",
        ),
        patch(
            "swe_runner.run.execution.finalization.patches.extract_patch",
            return_value="diff --git a/foo.py b/foo.py\n@@ -1 +1 @@\n-a\n+b\n",
        ),
    ):
        result = InstanceRunLifecycle(adapter, Settings(), default_dir, output_store=injected_store).run(instance)

    assert result.success is True
    assert injected_store.saved == [result]
    assert (store_dir / "results" / "inst-1.json").is_file()
    assert (store_dir / "preds.json").is_file()
    assert not (default_dir / "results").exists()
    assert not (default_dir / "preds.json").exists()


def test_manifest_failure_preserves_prepared_metadata_in_result_and_summary(tmp_path: Path) -> None:
    instance = _instance()
    profile_dir = str(tmp_path / "openclaw-profile")
    raw_metadata = {
        "docker_image_name": "swe/repo:1.0",
        "agent_id": "",
        "openclaw_profile": "prof-42",
        "openclaw_profile_dir": profile_dir,
        "session_id": "sess-1",
    }
    expected_metadata = {
        "docker_image_name": "swe/repo:1.0",
        "openclaw_profile": "prof-42",
        "openclaw_profile_dir": profile_dir,
        "session_id": "sess-1",
    }
    prepared = _prepared(instance, metadata=dict(raw_metadata))
    cleanup_called = False

    def mutating_cleanup() -> None:
        nonlocal cleanup_called
        cleanup_called = True
        prepared.metadata.clear()

    prepared.cleanup_callbacks.append(mutating_cleanup)
    adapter = FakeAdapter(prepared=prepared)

    with patch(
        "swe_runner.run.execution.instance_lifecycle.write_input_manifest",
        side_effect=RuntimeError("manifest boom"),
    ):
        result = InstanceRunLifecycle(adapter, Settings(), tmp_path).run(instance)

    assert cleanup_called is True
    assert result.success is False
    assert result.agent_result.error == "Input manifest error: manifest boom"
    assert result.agent_result.metadata == expected_metadata

    summary = json.loads((tmp_path / "results" / "inst-1.json").read_text(encoding="utf-8"))
    assert summary["metadata"] == expected_metadata
    assert summary["session_id"] == "sess-1"

    report = RunReport.from_results([result], started_at_ns=1, ended_at_ns=2)
    assert report.metadata_mappings["session_ids"] == {"inst-1": "sess-1"}
    assert report.metadata_mappings["openclaw_profile_dirs"] == {"inst-1": profile_dir}


def test_manifest_failure_with_empty_prepared_metadata(tmp_path: Path) -> None:
    instance = _instance()
    prepared = _prepared(instance, metadata={})
    adapter = FakeAdapter(prepared=prepared)

    with patch(
        "swe_runner.run.execution.instance_lifecycle.write_input_manifest",
        side_effect=RuntimeError("manifest boom"),
    ):
        result = InstanceRunLifecycle(adapter, Settings(), tmp_path).run(instance)

    assert result.success is False
    assert result.agent_result.error == "Input manifest error: manifest boom"
    assert result.agent_result.metadata == {}
    summary = json.loads((tmp_path / "results" / "inst-1.json").read_text(encoding="utf-8"))
    assert summary["metadata"] == {}


def test_manifest_failure_persists_metadata_through_injected_output_store(tmp_path: Path) -> None:
    instance = _instance()
    expected_metadata = {
        "docker_image_name": "swe/repo:2.0",
        "agent_profile": "openclaw-isolated",
    }
    prepared = _prepared(instance, metadata=dict(expected_metadata))
    adapter = FakeAdapter(prepared=prepared)
    injected_store = Mock(spec=RunOutputStore)

    with patch(
        "swe_runner.run.execution.instance_lifecycle.write_input_manifest",
        side_effect=RuntimeError("manifest write failed"),
    ):
        result = InstanceRunLifecycle(adapter, Settings(), tmp_path, output_store=injected_store).run(instance)

    assert result.success is False
    assert result.agent_result.metadata == expected_metadata
    injected_store.save_instance_result.assert_called_once_with(result)
    assert not (tmp_path / "results").exists()
