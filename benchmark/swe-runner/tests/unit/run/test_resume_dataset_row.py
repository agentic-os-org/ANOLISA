# SPDX-License-Identifier: Apache-2.0
"""Check dataset identity when a saved attempt would suppress a selected task."""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.common.models import AgentResult, InstanceResult, Prediction, Settings, SWEInstance
from swe_runner.run.execution.orchestrator import Orchestrator
from swe_runner.run.io.input_manifest import write_input_manifest
from swe_runner.run.io.output_store import RunOutputStore, RunResumeError


def _save_attempt(output: Path, instance: SWEInstance, *, success: bool) -> None:
    prepared = PreparedAgentRun(instance, Settings(), output, "prompt", 60, 1)
    with patch("swe_runner.run.io.input_manifest._runner_git_info", return_value={}):
        manifest = write_input_manifest(output, agent_name="cosh", prepared=prepared)
    prediction = Prediction(instance_id=instance.instance_id, model_name_or_path="cosh", model_patch="old patch")
    RunOutputStore(output).save_instance_result(
        InstanceResult(
            instance=instance,
            success=success,
            prediction=prediction if success else None,
            agent_result=AgentResult(
                raw_output="",
                patch=prediction.model_patch if success else None,
                success=success,
                duration_seconds=1,
                metadata={"input_manifest_path": str(manifest)},
            ),
        )
    )


@pytest.mark.parametrize("retry_failed", [False, True])
@pytest.mark.parametrize("field", ["base_commit", "problem_statement"])
def test_resume_rejects_changed_task_before_starting_batch(
    tmp_path: Path, sample_instance: SWEInstance, field: str, retry_failed: bool
) -> None:
    _save_attempt(tmp_path, sample_instance, success=True)
    original = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    agent = Mock()
    agent.name = "cosh"
    runner = Orchestrator(agent, retry_failed=retry_failed)
    assert runner.run_batch([sample_instance], tmp_path) == []

    changed = sample_instance.model_copy(update={field: "revised"})
    new = sample_instance.model_copy(update={"instance_id": "new"})
    with patch.object(runner, "_run_prepared_batch", return_value=[]), pytest.raises(RunResumeError) as exc:
        runner.run_batch([new, changed], tmp_path)
    assert sample_instance.instance_id in str(exc.value) and "--redo" in str(exc.value)
    agent.prepare_batch.assert_not_called()
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == original


@pytest.mark.parametrize("redo", [False, True])
def test_changed_row_can_run_when_no_result_is_reused(tmp_path: Path, sample_instance: SWEInstance, redo: bool) -> None:
    _save_attempt(tmp_path, sample_instance, success=redo)
    changed = sample_instance.model_copy(update={"base_commit": "revised"})
    agent = Mock()
    agent.name = "cosh"
    runner = Orchestrator(agent, redo=redo, retry_failed=not redo)
    with patch.object(runner, "_run_prepared_batch", return_value=[]) as run:
        runner.run_batch([changed], tmp_path)
    run.assert_called_once_with([changed], tmp_path)


def test_only_current_manifest_identifies_saved_row(tmp_path: Path, sample_instance: SWEInstance) -> None:
    _save_attempt(tmp_path, sample_instance, success=True)
    manifest = next(tmp_path.glob("input-manifests/*/input_manifest.json"))
    manifest.parent.rename(manifest.parent.with_name("backup"))
    revised = sample_instance.model_copy(update={"base_commit": "revised"})
    _save_attempt(tmp_path, revised, success=True)
    agent = Mock()
    agent.name = "cosh"
    assert Orchestrator(agent).run_batch([revised], tmp_path) == []
    agent.prepare_batch.assert_not_called()


def _make_legacy(result: Path, manifest: Path) -> None:
    # Before result hashes, only the input manifest identified the dataset row.
    summary = json.loads(result.read_bytes())
    summary.pop("row_sha256")
    result.write_text(json.dumps(summary), encoding="utf-8")
    payload = json.loads(manifest.read_bytes())
    payload["dataset"].pop("result_requires_row_sha256", None)
    manifest.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize("retry_failed", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_interrupted_redo_cannot_relabel_saved_result(
    tmp_path: Path, sample_instance: SWEInstance, retry_failed: bool, legacy: bool
) -> None:
    _save_attempt(tmp_path, sample_instance, success=True)
    result = tmp_path / "results" / f"{sample_instance.instance_id}.json"
    prediction = tmp_path / "preds.json"
    manifest = next(tmp_path.glob("input-manifests/*/input_manifest.json"))
    if legacy:
        _make_legacy(result, manifest)
    previous = result.read_bytes(), prediction.read_bytes()
    original_hash = json.loads(manifest.read_bytes())["dataset"]["row_sha256"]

    revised = sample_instance.model_copy(update={"base_commit": "revised"})
    agent = Mock()
    agent.name = "cosh"
    agent.prepare.return_value = PreparedAgentRun(revised, Settings(), tmp_path, "prompt", 60, 1)
    agent.run.side_effect = KeyboardInterrupt
    with patch("swe_runner.run.io.input_manifest._runner_git_info", return_value={}), pytest.raises(KeyboardInterrupt):
        Orchestrator(agent, redo=True).run_batch([revised], tmp_path)
    assert json.loads(manifest.read_bytes())["dataset"]["row_sha256"] != original_hash
    assert (result.read_bytes(), prediction.read_bytes()) == previous

    agent.reset_mock()
    with pytest.raises(RunResumeError, match="--redo"):
        Orchestrator(agent, retry_failed=retry_failed).run_batch([revised], tmp_path)
    agent.prepare_batch.assert_not_called()
    if not legacy:
        assert json.loads(result.read_bytes())["row_sha256"] == original_hash
    assert (result.read_bytes(), prediction.read_bytes()) == previous

    _save_attempt(tmp_path, revised, success=True)
    assert Orchestrator(agent).run_batch([revised], tmp_path) == []
    agent.prepare_batch.assert_not_called()


def test_saved_result_checks_row_even_without_manifest(tmp_path: Path, sample_instance: SWEInstance) -> None:
    _save_attempt(tmp_path, sample_instance, success=True)
    next(tmp_path.glob("input-manifests/*/input_manifest.json")).unlink()
    changed = sample_instance.model_copy(update={"problem_statement": "revised"})
    agent = Mock()
    agent.name = "cosh"
    with pytest.raises(RunResumeError, match="--redo"):
        Orchestrator(agent).run_batch([changed], tmp_path)
    agent.prepare_batch.assert_not_called()


def test_legacy_result_still_checks_existing_manifest(tmp_path: Path, sample_instance: SWEInstance) -> None:
    _save_attempt(tmp_path, sample_instance, success=True)
    result = tmp_path / "results" / f"{sample_instance.instance_id}.json"
    _make_legacy(result, next(tmp_path.glob("input-manifests/*/input_manifest.json")))
    changed = sample_instance.model_copy(update={"base_commit": "revised"})
    agent = Mock()
    agent.name = "cosh"
    assert Orchestrator(agent).run_batch([sample_instance], tmp_path) == []
    with pytest.raises(RunResumeError, match="--redo"):
        Orchestrator(agent).run_batch([changed], tmp_path)
    agent.prepare_batch.assert_not_called()


@pytest.mark.parametrize("retry_failed", [False, True])
@pytest.mark.parametrize("damaged", [b'{"dataset":', b"\xff", b"[]"])
def test_unreadable_manifest_cannot_hide_changed_row(
    tmp_path: Path, sample_instance: SWEInstance, retry_failed: bool, damaged: bytes
) -> None:
    _save_attempt(tmp_path, sample_instance, success=True)
    result = tmp_path / "results" / f"{sample_instance.instance_id}.json"
    manifest = next(tmp_path.glob("input-manifests/*/input_manifest.json"))
    _make_legacy(result, manifest)
    manifest.write_bytes(damaged)
    changed = sample_instance.model_copy(update={"base_commit": "revised"})
    agent = Mock()
    agent.name = "cosh"
    with pytest.raises(RunResumeError, match=r"input_manifest\.json.*--output"):
        Orchestrator(agent, retry_failed=retry_failed).run_batch([changed], tmp_path)
    agent.prepare_batch.assert_not_called()


@pytest.mark.parametrize("retry_failed", [False, True])
@pytest.mark.parametrize(
    "damage",
    [
        {"instance_id": "another-case"},
        {"dataset": []},
        {"dataset": {"row_sha256": None}},
        {"dataset": {"row_sha256": ""}},
        {"dataset": {"result_requires_row_sha256": 1}},
    ],
)
def test_invalid_current_manifest_cannot_hide_a_legacy_result(
    tmp_path: Path, sample_instance: SWEInstance, retry_failed: bool, damage: dict
) -> None:
    _save_attempt(tmp_path, sample_instance, success=True)
    result = tmp_path / "results" / f"{sample_instance.instance_id}.json"
    manifest = next(tmp_path.glob("input-manifests/*/input_manifest.json"))
    _make_legacy(result, manifest)
    manifest.write_text(json.dumps(json.loads(manifest.read_bytes()) | damage), encoding="utf-8")
    changed = sample_instance.model_copy(update={"base_commit": "revised"})
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    agent = Mock()
    agent.name = "cosh"
    with pytest.raises(RunResumeError, match=r"manifest.*--redo"):
        Orchestrator(agent, retry_failed=retry_failed).run_batch([changed], tmp_path)
    agent.prepare_batch.assert_not_called()
    assert {path: path.read_bytes() for path in before} == before


def test_bad_manifest_row_only_blocks_reuse(tmp_path: Path, sample_instance: SWEInstance) -> None:
    _save_attempt(tmp_path, sample_instance, success=False)
    manifest = next(tmp_path.glob("input-manifests/*/input_manifest.json"))
    payload = json.loads(manifest.read_bytes())
    payload["instance_id"] = "another-case"
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    store = RunOutputStore(tmp_path)
    assert store.check_resume("cosh", candidates=[sample_instance], successful_only=True) == set()
    assert store.check_resume("cosh", candidates=[]) == {sample_instance.instance_id}


def test_legacy_result_without_manifest_retains_id_fallback(tmp_path: Path, sample_instance: SWEInstance) -> None:
    _save_attempt(tmp_path, sample_instance, success=True)
    result = tmp_path / "results" / f"{sample_instance.instance_id}.json"
    manifest = next(tmp_path.glob("input-manifests/*/input_manifest.json"))
    _make_legacy(result, manifest)
    manifest.unlink()
    agent = Mock()
    agent.name = "cosh"
    assert Orchestrator(agent).run_batch([sample_instance], tmp_path) == []
    agent.prepare_batch.assert_not_called()
