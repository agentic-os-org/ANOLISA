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

"""Regression tests for run metadata bounds, summary precedence, and cleanup isolation."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from swe_runner.agents import AgentAdapter, PreparedAgentRun
from swe_runner.agents import metadata as metadata_module
from swe_runner.agents.metadata import CollectedMetadata
from swe_runner.common.models import (
    AgentConfig,
    AgentResult,
    DatasetConfig,
    InstanceResult,
    OutputConfig,
    Prediction,
    Settings,
    SWEInstance,
)
from swe_runner.run.execution.finalization import finalize_instance_result
from swe_runner.run.execution.instance_lifecycle import InstanceRunLifecycle
from swe_runner.run.io.instance_result_summary import build_instance_result_summary
from swe_runner.run.io.output_store import RunOutputStore
from swe_runner.run.io.run_metadata import _MAX_TIMESTAMP_NS, RunMetadataSnapshot, merge_run_metadata
from swe_runner.run.session import RunSession

STARTED = 1_700_000_000_000_000_000
ENDED = 1_700_000_100_000_000_000
EPOCH_ISO = "1970-01-01T00:00:00+00:00"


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


def _prepared(cleanup_callbacks: list | None = None) -> PreparedAgentRun:
    return PreparedAgentRun(
        instance=_instance(),
        settings=Settings(),
        work_dir=Path("/tmp/work"),
        prompt="Fix it",
        timeout=1200,
        max_turns=0,
        base_revision="base-rev",
        metadata={"session_id": "sess-1"},
        cleanup_callbacks=list(cleanup_callbacks or []),
    )


def _snapshot(started_at_ns: int, ended_at_ns: int) -> RunMetadataSnapshot:
    return RunMetadataSnapshot(
        started_at_ns=started_at_ns,
        ended_at_ns=ended_at_ns,
        agent_name="cosh",
        workers=2,
        instance_ids=["inst-1"],
        succeeded=1,
    )


def _result() -> InstanceResult:
    return InstanceResult(
        instance=_instance(),
        prediction=Prediction(instance_id="inst-1", model_name_or_path="cosh", model_patch="diff"),
        agent_result=AgentResult(
            raw_output="ok",
            patch="diff",
            success=True,
            duration_seconds=1.5,
            metadata={"session_id": "sess-1"},
        ),
        success=True,
    )


def test_snapshot_payload_sanitizes_out_of_range_timestamps() -> None:
    payload = _snapshot(10**25, _MAX_TIMESTAMP_NS + 1).to_payload()

    assert payload["started_at_ns"] == 0
    assert payload["ended_at_ns"] == 0
    assert payload["started_at"] == EPOCH_ISO
    assert payload["ended_at"] == EPOCH_ISO


def test_snapshot_payload_keeps_max_representable_timestamp() -> None:
    payload = _snapshot(_MAX_TIMESTAMP_NS, _MAX_TIMESTAMP_NS).to_payload()

    assert payload["started_at_ns"] == _MAX_TIMESTAMP_NS
    assert payload["ended_at_ns"] == _MAX_TIMESTAMP_NS
    assert payload["started_at"] == "9999-12-31T23:59:59.999999+00:00"
    assert payload["ended_at"] == "9999-12-31T23:59:59.999999+00:00"


def test_snapshot_payload_sanitizes_negative_timestamps() -> None:
    payload = _snapshot(-1, -1_000_000_000).to_payload()

    assert payload["started_at_ns"] == 0
    assert payload["ended_at_ns"] == 0
    assert payload["started_at"] == EPOCH_ISO
    assert payload["ended_at"] == EPOCH_ISO


def test_write_run_metadata_survives_overflowing_snapshot_timestamps(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)

    path = store.write_run_metadata(_snapshot(10**25, 10**25))
    saved = json.loads(path.read_text(encoding="utf-8"))

    assert saved["started_at_ns"] == 0
    assert saved["ended_at_ns"] == 0
    assert saved["started_at"] == EPOCH_ISO
    assert saved["ended_at"] == EPOCH_ISO
    assert saved["run_count"] == 1


def test_merge_run_metadata_sanitizes_overflowing_current_without_existing() -> None:
    merged = merge_run_metadata(
        None,
        {"started_at_ns": 10**25, "ended_at_ns": _MAX_TIMESTAMP_NS + 1, "run_count": 1},
    )

    assert merged["started_at_ns"] == 0
    assert merged["ended_at_ns"] == 0
    assert merged["started_at"] == EPOCH_ISO
    assert merged["ended_at"] == EPOCH_ISO


def test_merge_run_metadata_keeps_valid_current_without_existing() -> None:
    merged = merge_run_metadata(None, {"started_at_ns": STARTED, "ended_at_ns": ENDED, "run_count": 1})

    assert merged["started_at_ns"] == STARTED
    assert merged["ended_at_ns"] == ENDED
    assert merged["started_at"] == "2023-11-14T22:13:20+00:00"
    assert merged["ended_at"] == "2023-11-14T22:15:00+00:00"


def test_collector_fields_do_not_overwrite_core_summary_fields(monkeypatch) -> None:
    def collector(metadata: object) -> CollectedMetadata:
        del metadata
        return CollectedMetadata(
            instance_result_fields={
                "instance_id": "hijacked",
                "success": "false",
                "error": "spoofed",
                "duration_seconds": "999",
                "patch_produced": "false",
                "agent_name": "evil",
                "metadata": "oops",
                "custom_field": "kept",
            }
        )

    monkeypatch.setattr(metadata_module, "iter_metadata_collectors", lambda: (collector,))
    monkeypatch.setattr(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [])

    summary = build_instance_result_summary(_result())

    assert summary["instance_id"] == "inst-1"
    assert summary["success"] is True
    assert summary["error"] is None
    assert summary["duration_seconds"] == 1.5
    assert summary["patch_produced"] is True
    assert summary["agent_name"] == "cosh"
    assert summary["metadata"] == {"session_id": "sess-1"}
    assert summary["session_id"] == "sess-1"
    assert summary["custom_field"] == "kept"


def test_collector_fields_still_extend_summary_without_collisions(monkeypatch) -> None:
    def collector(metadata: object) -> CollectedMetadata:
        del metadata
        return CollectedMetadata(instance_result_fields={"openclaw_returncode": "0"})

    monkeypatch.setattr(metadata_module, "iter_metadata_collectors", lambda: (collector,))
    monkeypatch.setattr(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [])

    summary = build_instance_result_summary(_result())

    assert summary["openclaw_returncode"] == "0"
    assert summary["session_id"] == "sess-1"
    assert summary["success"] is True


def test_finalize_post_processing_error_survives_cleanup_interrupt() -> None:
    calls: list[str] = []

    def release_workspace() -> None:
        calls.append("workspace")

    def interrupt_cleanup() -> None:
        calls.append("container")
        raise KeyboardInterrupt("cleanup interrupted")

    prepared = _prepared([release_workspace, interrupt_cleanup])
    agent_result = AgentResult(
        raw_output="agent output",
        patch=None,
        success=True,
        duration_seconds=1.5,
        metadata={"session_id": "sess-1"},
    )

    try:
        with patch(
            "swe_runner.run.execution.finalization.patches.extract_patch",
            side_effect=RuntimeError("git failed"),
        ):
            result = finalize_instance_result(agent_name="cosh", prepared=prepared, agent_result=agent_result)
    except BaseException as exc:
        raise AssertionError(f"cleanup interrupt replaced result: {exc!r}") from exc

    assert result.success is False
    assert result.prediction is None
    assert result.agent_result.error == "Post-processing error: git failed"
    assert calls == ["container", "workspace"]
    assert prepared.cleanup_callbacks == []


def test_finalize_success_survives_cleanup_exception() -> None:
    prepared = _prepared()
    agent_result = AgentResult(raw_output="ok", patch=None, success=True, duration_seconds=1.0)

    try:
        with (
            patch(
                "swe_runner.run.execution.finalization.patches.extract_patch",
                return_value="diff --git a/f b/f\n+x\n",
            ),
            patch.object(prepared, "cleanup", side_effect=RuntimeError("cleanup failed")) as cleanup,
        ):
            result = finalize_instance_result(agent_name="cosh", prepared=prepared, agent_result=agent_result)
    except BaseException as exc:
        raise AssertionError(f"cleanup exception replaced result: {exc!r}") from exc

    assert result.success is True
    assert result.prediction is not None
    cleanup.assert_called_once_with()


class _FakeAdapter(AgentAdapter):
    def __init__(self, prepared: PreparedAgentRun) -> None:
        self.prepared = prepared

    @property
    def name(self) -> str:
        return "fake"

    def prepare(self, instance: SWEInstance, settings: Settings) -> PreparedAgentRun:
        del instance, settings
        return self.prepared

    def run(self, prepared: PreparedAgentRun) -> AgentResult:
        del prepared
        return AgentResult(raw_output="ok", patch=None, success=True, duration_seconds=1.0)


def test_manifest_failure_survives_cleanup_interrupt(tmp_path: Path) -> None:
    calls: list[str] = []

    def release_workspace() -> None:
        calls.append("workspace")

    def interrupt_cleanup() -> None:
        calls.append("container")
        raise KeyboardInterrupt("cleanup interrupted")

    prepared = _prepared([release_workspace, interrupt_cleanup])
    adapter = _FakeAdapter(prepared)

    try:
        with patch(
            "swe_runner.run.execution.instance_lifecycle.write_input_manifest",
            side_effect=RuntimeError("manifest boom"),
        ):
            result = InstanceRunLifecycle(adapter, Settings(), tmp_path).run(_instance())
    except BaseException as exc:
        raise AssertionError(f"cleanup interrupt replaced manifest failure: {exc!r}") from exc

    assert result.success is False
    assert result.agent_result.error == "Input manifest error: manifest boom"
    assert calls == ["container", "workspace"]
    assert prepared.cleanup_callbacks == []
    summary = json.loads((tmp_path / "results" / "inst-1.json").read_bytes())
    assert summary["error"] == "Input manifest error: manifest boom"


def test_session_partial_metadata_interrupt_does_not_replace_batch_error(tmp_path: Path) -> None:
    settings = Settings(
        agent=AgentConfig(name="cosh"),
        dataset=DatasetConfig(subset="lite", split="test"),
        output=OutputConfig(output_dir=tmp_path),
    )
    first = _result()
    for metadata_error in (KeyboardInterrupt("metadata interrupted"), SystemExit("metadata exit")):
        try:
            with (
                patch("swe_runner.run.session.check_agent_environment"),
                patch("swe_runner.run.session.get_agent"),
                patch("swe_runner.run.session.load_dataset", return_value=[first.instance, _instance("inst-2")]),
                patch(
                    "swe_runner.run.session.Orchestrator.run_single",
                    side_effect=[first, RuntimeError("batch failed")],
                ),
                patch.object(RunOutputStore, "write_run_metadata", side_effect=metadata_error) as write,
            ):
                RunSession(settings).execute()
        except BaseException as exc:
            assert isinstance(exc, RuntimeError)
            assert str(exc) == "batch failed"
        else:
            raise AssertionError("expected the batch error to propagate")
        write.assert_called_once()
