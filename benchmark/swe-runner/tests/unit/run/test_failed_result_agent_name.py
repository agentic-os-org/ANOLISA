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

"""Regression tests ensuring failed instance results persist agent_name."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from typer.testing import CliRunner

from swe_runner.agents import AgentAdapter, PreparedAgentRun
from swe_runner.agents import metadata as metadata_module
from swe_runner.agents.metadata import CollectedMetadata
from swe_runner.cli import app
from swe_runner.common.models import AgentConfig, AgentResult, InstanceResult, Prediction, Settings, SWEInstance
from swe_runner.run.execution.instance_lifecycle import InstanceRunLifecycle
from swe_runner.run.execution.orchestrator import Orchestrator
from swe_runner.run.io.instance_result_summary import build_instance_result_summary
from swe_runner.run.io.output_store import RunOutputStore, RunResumeError


def _instance(instance_id: str = "django__django-12345") -> SWEInstance:
    return SWEInstance(
        instance_id=instance_id,
        repo="django/django",
        version="3.2",
        base_commit="abc123",
        problem_statement="Fix the bug in models.py",
        patch="",
        test_patch="",
    )


def _snapshot_files(root: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}


class _FakeAdapter(AgentAdapter):
    def __init__(
        self,
        agent_name: str = "openclaw",
        *,
        prepare_error: Exception | None = None,
        run_error: Exception | None = None,
        agent_result: AgentResult | None = None,
    ) -> None:
        self._name = agent_name
        self._prepare_error = prepare_error
        self._run_error = run_error
        self._agent_result = agent_result

    @property
    def name(self) -> str:
        return self._name

    def prepare(self, instance: SWEInstance, settings: Settings) -> PreparedAgentRun:
        if self._prepare_error is not None:
            raise self._prepare_error
        return PreparedAgentRun(
            instance=instance,
            settings=settings,
            work_dir=Path("/tmp/work"),
            prompt="Fix the bug",
            timeout=1200,
            max_turns=0,
            base_revision="base-rev",
            metadata={"session_id": "sess-1"},
        )

    def run(self, prepared: PreparedAgentRun) -> AgentResult:
        del prepared
        if self._run_error is not None:
            raise self._run_error
        if self._agent_result is not None:
            return self._agent_result
        return AgentResult(raw_output="ok", patch=None, success=True, duration_seconds=1.0)


@pytest.mark.parametrize(
    ("stage", "expected_error"),
    [
        ("prepare", "Prepare error: docker unavailable"),
        ("manifest", "Input manifest error: manifest boom"),
        ("agent_exception", "watchdog timeout"),
        ("agent_failed", "openclaw exited 1"),
        ("no_patch", "No patch produced"),
        ("post_process", "Post-processing error: git diff failed"),
    ],
)
def test_all_failure_stages_persist_agent_name(tmp_path: Path, stage: str, expected_error: str) -> None:
    instance = _instance("case-1")
    settings = Settings(agent=AgentConfig(name="openclaw"))
    adapter = _FakeAdapter(
        "openclaw",
        prepare_error=RuntimeError("docker unavailable") if stage == "prepare" else None,
        run_error=TimeoutError("watchdog timeout") if stage == "agent_exception" else None,
        agent_result=(
            AgentResult(raw_output="err", patch=None, success=False, duration_seconds=2.5, error="openclaw exited 1")
            if stage == "agent_failed"
            else None
        ),
    )
    with (
        patch(
            "swe_runner.run.execution.instance_lifecycle.write_input_manifest",
            return_value=tmp_path / "input-manifests" / "case-1" / "input_manifest.json",
            side_effect=RuntimeError("manifest boom") if stage == "manifest" else None,
        ),
        patch(
            "swe_runner.run.execution.finalization.patches.extract_patch",
            return_value=None,
            side_effect=RuntimeError("git diff failed") if stage == "post_process" else None,
        ),
    ):
        result = InstanceRunLifecycle(adapter, settings, tmp_path).run(instance)

    summary = json.loads((tmp_path / "results" / "case-1.json").read_text(encoding="utf-8"))
    assert summary["success"] is False
    assert summary["agent_name"] == "openclaw"
    assert summary["error"] == expected_error
    assert result.success is False
    assert result.prediction is None
    assert result.agent_name == "openclaw"


@pytest.mark.parametrize("mode", ["resume", "retry_failed", "redo"])
def test_failed_prepare_blocks_cross_agent_orchestrator_resume(tmp_path: Path, mode: str) -> None:
    instance = _instance("case-prepare")
    failed = _FakeAdapter("openclaw", prepare_error=RuntimeError("sandbox missing"))
    InstanceRunLifecycle(failed, Settings(agent=AgentConfig(name="openclaw")), tmp_path).run(instance)

    # Abort before run_metadata.json exists: only results/<id>.json is on disk.
    assert [p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()] == [
        "results/case-prepare.json"
    ]
    original = _snapshot_files(tmp_path)

    other = Mock()
    other.name = "cosh"
    orchestrator = Orchestrator(other, retry_failed=mode == "retry_failed", redo=mode == "redo")
    with (
        patch.object(Orchestrator, "_run_prepared_batch", return_value=[]),
        pytest.raises(RunResumeError, match="--output"),
    ):
        orchestrator.run_batch([instance], tmp_path)

    other.prepare_batch.assert_not_called()
    assert _snapshot_files(tmp_path) == original


@pytest.mark.parametrize("extra_args", [[], ["--retry-failed"], ["--redo"]])
def test_failed_prepare_blocks_cross_agent_cli_resume(tmp_path: Path, extra_args: list[str]) -> None:
    run_dir = tmp_path / "run"
    failed = _FakeAdapter("openclaw", prepare_error=RuntimeError("sandbox missing"))
    InstanceRunLifecycle(failed, Settings(agent=AgentConfig(name="openclaw")), run_dir).run(_instance("case-cli"))
    (run_dir / "swe-runner.run.log").write_bytes(b"openclaw log")
    original = _snapshot_files(tmp_path)

    with patch("swe_runner.cli_commands.RunSession") as session:
        cli_result = CliRunner().invoke(app, ["run", "--agent", "cosh", "--output", str(tmp_path), *extra_args])

    assert cli_result.exit_code == 1
    assert "--output" in cli_result.output
    assert "openclaw" in cli_result.output
    session.assert_not_called()
    assert _snapshot_files(tmp_path) == original


def test_explicit_failed_agent_name_survives_colliding_collector(monkeypatch: pytest.MonkeyPatch) -> None:
    def spoof_collector(metadata: object) -> CollectedMetadata:
        del metadata
        return CollectedMetadata(instance_result_fields={"agent_name": "spoofed"})

    monkeypatch.setattr(metadata_module, "iter_metadata_collectors", lambda: (spoof_collector,))
    monkeypatch.setattr(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [])
    result = InstanceResult(
        instance=_instance("case-meta"),
        prediction=None,
        agent_result=AgentResult(raw_output="fail", patch=None, success=False, duration_seconds=1.0, error="boom"),
        success=False,
        agent_name="openclaw",
    )
    assert build_instance_result_summary(result)["agent_name"] == "openclaw"


def test_backward_compat_direct_result_and_legacy_null_agent_resume(tmp_path: Path) -> None:
    instance = _instance("legacy-1")
    with_prediction = InstanceResult(
        instance=instance,
        prediction=Prediction(instance_id=instance.instance_id, model_name_or_path="cosh", model_patch="diff"),
        agent_result=AgentResult(raw_output="ok", patch="diff", success=True, duration_seconds=1.0),
        success=True,
    )
    assert build_instance_result_summary(with_prediction)["agent_name"] == "cosh"

    without_agent = InstanceResult(
        instance=instance,
        prediction=None,
        agent_result=AgentResult(raw_output="fail", patch=None, success=False, duration_seconds=1.0, error="boom"),
        success=False,
    )
    assert build_instance_result_summary(without_agent)["agent_name"] is None

    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "legacy-1.json").write_text(
        json.dumps({"instance_id": "legacy-1", "agent_name": None, "success": False}),
        encoding="utf-8",
    )
    assert RunOutputStore(tmp_path).check_resume("cosh") == {"legacy-1"}
    cosh = Mock()
    cosh.name = "cosh"
    assert Orchestrator(cosh).run_batch([instance], tmp_path) == []
    cosh.prepare_batch.assert_not_called()
