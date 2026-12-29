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

"""Regression tests for SWE instance ID validation and result path containment."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from swe_runner.agents.cosh.adapter import CoshAdapter
from swe_runner.agents.openclaw.adapter import OpenClawAdapter
from swe_runner.agents.openclaw.profile import validate_profile_instance_id
from swe_runner.common.models import (
    AgentConfig,
    AgentResult,
    InstanceResult,
    OutputConfig,
    Prediction,
    Settings,
    SWEInstance,
)
from swe_runner.run.execution.instance_lifecycle import InstanceRunLifecycle
from swe_runner.run.execution.orchestrator import Orchestrator
from swe_runner.run.io.output_store import RunOutputStore, RunResumeError
from swe_runner.run.prompting.prompt_resources import resolve_custom_prompt_path, validate_instance_id


def _instance(instance_id: str) -> SWEInstance:
    return SWEInstance(
        instance_id=instance_id,
        repo="django/django",
        version="3.2",
        base_commit="abc123",
        problem_statement="Fix issue",
        patch="",
        test_patch="",
    )


def _result(instance_id: str, *, with_prediction: bool = False) -> InstanceResult:
    prediction = (
        Prediction(instance_id=instance_id, model_name_or_path="cosh", model_patch="diff --git a/a.py b/a.py\n")
        if with_prediction
        else None
    )
    return InstanceResult(
        instance=_instance(instance_id),
        prediction=prediction,
        agent_result=AgentResult(
            raw_output="done",
            patch=prediction.model_patch if prediction else None,
            success=with_prediction,
            duration_seconds=1.0,
        ),
        success=with_prediction,
    )


@pytest.mark.parametrize(
    "bad_id",
    [
        "../preds",
        "../run_metadata",
        "../../escaped",
        "team/../../preds",
        ".",
        "..",
        "./case",
        "team/.",
        "team/..",
        "team/",
        "a//b",
        "team/ /case",
        "/",
        r"a\b",
        r"..\preds",
        r"\tmp\escaped",
        r"\\server\share\case",
        "C:/escaped",
        r"C:\escaped",
        "C:escaped",
        "",
        "   ",
        " inst-1 ",
        "bad\x00id",
        "bad\nid",
        "bad\x85id",
    ],
)
def test_write_instance_result_file_rejects_escaping_and_malformed_ids(tmp_path: Path, bad_id: str) -> None:
    output_dir = tmp_path / "run"
    output_dir.mkdir()
    preds_path = output_dir / "preds.json"
    meta_path = output_dir / "run_metadata.json"
    preds_sentinel = b'{"keep": {"instance_id": "keep"}}\n'
    meta_sentinel = b'{"agent_name": "cosh"}\n'
    preds_path.write_bytes(preds_sentinel)
    meta_path.write_bytes(meta_sentinel)

    store = RunOutputStore(output_dir)
    with pytest.raises(ValueError, match="Invalid instance_id"):
        store.write_instance_result_file(_result(bad_id))

    assert preds_path.read_bytes() == preds_sentinel
    assert meta_path.read_bytes() == meta_sentinel
    assert not (output_dir / "results").exists()
    assert not (tmp_path / "escaped.json").exists()


def test_write_instance_result_file_rejects_absolute_path_escape(tmp_path: Path) -> None:
    output_dir = tmp_path / "run"
    output_dir.mkdir()
    outside = tmp_path / "escaped"
    store = RunOutputStore(output_dir)

    with pytest.raises(ValueError, match="Invalid instance_id"):
        store.write_instance_result_file(_result(str(outside)))

    assert not outside.with_suffix(".json").exists()
    assert not (output_dir / "results").exists()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("redo", [False, True])
def test_existing_result_layout_blocks_batch_before_preparation(tmp_path: Path, reverse: bool, redo: bool) -> None:
    saved, selected = "team/case", "team/case.json/part"
    if reverse:
        saved, selected = selected, saved
    store = RunOutputStore(tmp_path)
    store.save_instance_result(_result(saved, with_prediction=True))
    agent = Mock()
    agent.name = "cosh"
    runner = Orchestrator(agent, redo=redo)
    with patch.object(runner, "_run_prepared_batch") as dispatch, pytest.raises(RunResumeError, match="case.json"):
        runner.run_batch([_instance(selected)], tmp_path)
    agent.prepare_batch.assert_not_called()
    dispatch.assert_not_called()


@pytest.mark.parametrize("saved, selected", [("a", "a.json/b"), ("a.json/b", "a")])
@pytest.mark.parametrize("with_prediction", [False, True])
def test_existing_result_layout_preserves_predictions(
    tmp_path: Path, saved: str, selected: str, with_prediction: bool
) -> None:
    store = RunOutputStore(tmp_path)
    store.save_instance_result(_result(saved, with_prediction=True))
    if not with_prediction:
        prior = _result(selected, with_prediction=True).prediction
        assert prior is not None
        store.write_prediction(prior)
    before = store.predictions_path.read_bytes()
    summary = store.result_path(saved).read_bytes()
    with pytest.raises(RunResumeError, match="a.json"):
        store.save_instance_result(_result(selected, with_prediction=with_prediction))
    assert store.predictions_path.read_bytes() == before
    assert store.result_path(saved).read_bytes() == summary


def test_existing_result_layout_allows_redo_and_shared_parents(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    store.save_instance_result(_result("team/case", with_prediction=True))
    agent = Mock()
    agent.name = "cosh"
    runner = Orchestrator(agent, redo=True)
    with patch.object(runner, "_run_prepared_batch", return_value=[]) as dispatch:
        runner.run_batch([_instance("team/case"), _instance("team/other")], tmp_path)
    dispatch.assert_called_once()


@pytest.mark.parametrize("with_prediction", [True, False])
def test_save_instance_result_rejects_unsafe_id_without_mutating_preds(tmp_path: Path, with_prediction: bool) -> None:
    output_dir = tmp_path / "run"
    output_dir.mkdir()
    outside = tmp_path / "outside_target"
    preds_path = output_dir / "preds.json"
    meta_path = output_dir / "run_metadata.json"
    preds_sentinel = json.dumps(
        {
            "keep": {"instance_id": "keep", "model_name_or_path": "cosh", "model_patch": "diff"},
            "../preds": {"instance_id": "../preds", "model_name_or_path": "cosh", "model_patch": "old"},
        }
    ).encode("utf-8")
    meta_sentinel = b'{"agent_name": "cosh"}\n'
    preds_path.write_bytes(preds_sentinel)
    meta_path.write_bytes(meta_sentinel)

    store = RunOutputStore(output_dir)
    for bad_id in ("../preds", "../run_metadata", str(outside), r"a\b", ".", ".."):
        with pytest.raises(ValueError, match="Invalid instance_id"):
            store.save_instance_result(_result(bad_id, with_prediction=with_prediction))

    assert preds_path.read_bytes() == preds_sentinel
    assert meta_path.read_bytes() == meta_sentinel
    assert not (output_dir / "results").exists()
    assert not outside.with_suffix(".json").exists()


@pytest.mark.parametrize("agent_kind", ["cosh", "openclaw"])
def test_instance_lifecycle_failed_prepare_cannot_clobber_run_artifacts(tmp_path: Path, agent_kind: str) -> None:
    output_dir = tmp_path / "run"
    output_dir.mkdir()
    outside = tmp_path / "escaped_lifecycle"
    preds_path = output_dir / "preds.json"
    meta_path = output_dir / "run_metadata.json"
    preds_sentinel = b'{"existing": {"instance_id": "existing"}}\n'
    meta_sentinel = b'{"agent_name": "cosh"}\n'
    preds_path.write_bytes(preds_sentinel)
    meta_path.write_bytes(meta_sentinel)

    agent = CoshAdapter() if agent_kind == "cosh" else OpenClawAdapter()
    settings = Settings(agent=AgentConfig(name=agent_kind), output=OutputConfig(output_dir=output_dir))
    lifecycle = InstanceRunLifecycle(agent, settings, output_dir)

    with (
        patch("swe_runner.agents.cosh.adapter.DockerManager") as mock_docker,
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image") as mock_ws,
    ):
        for bad_id in ("../preds", "../run_metadata", str(outside), r"a\b"):
            with pytest.raises(ValueError, match="Invalid instance_id"):
                lifecycle.run(_instance(bad_id))

        mock_docker.assert_not_called()
        mock_ws.assert_not_called()

    assert preds_path.read_bytes() == preds_sentinel
    assert meta_path.read_bytes() == meta_sentinel
    assert not (output_dir / "results").exists()
    assert not outside.with_suffix(".json").exists()


def test_write_instance_result_file_rejects_symlinks_and_preserves_symlinked_output_dir(tmp_path: Path) -> None:
    # Defense-in-depth containment check even when symlink creation is unavailable.
    with (
        patch.object(Path, "resolve", side_effect=[tmp_path / "run", tmp_path / "outside" / "case.json"]),
        pytest.raises(ValueError, match="escapes results directory"),
    ):
        RunOutputStore(tmp_path / "run").write_instance_result_file(_result("case"))

    if sys.platform == "win32":
        pytest.skip("symlink creation requires platform privileges")

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    victim = outside_dir / "victim.json"
    victim.write_text('{"secret": true}', encoding="utf-8")

    # Symlinked results/ directory
    out_sym_root = tmp_path / "out-sym-root"
    out_sym_root.mkdir()
    (out_sym_root / "results").symlink_to(outside_dir, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        RunOutputStore(out_sym_root).write_instance_result_file(_result("django__django-11099"))
    assert not (outside_dir / "django__django-11099.json").exists()

    # Symlinked nested parent directory results/team
    out_sym_nested = tmp_path / "out-sym-nested"
    (out_sym_nested / "results").mkdir(parents=True)
    (out_sym_nested / "results" / "team").symlink_to(outside_dir, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        RunOutputStore(out_sym_nested).write_instance_result_file(_result("team/case-1"))
    assert not (outside_dir / "case-1.json").exists()

    # Symlinked leaf target results/case-1.json
    out_sym_leaf = tmp_path / "out-sym-leaf"
    (out_sym_leaf / "results").mkdir(parents=True)
    (out_sym_leaf / "results" / "case-1.json").symlink_to(victim)
    with pytest.raises(ValueError, match="symlink"):
        RunOutputStore(out_sym_leaf).write_instance_result_file(_result("case-1"))
    assert victim.read_text(encoding="utf-8") == '{"secret": true}'

    # Legitimate symlinked output_dir itself must continue to work.
    real_out = tmp_path / "real-out"
    real_out.mkdir()
    link_out = tmp_path / "link-out"
    link_out.symlink_to(real_out, target_is_directory=True)
    RunOutputStore(link_out).write_instance_result_file(_result("team/project/case-1"))
    assert (real_out / "results" / "team" / "project" / "case-1.json").is_file()


def test_validate_instance_id_and_profile_id_rules(tmp_path: Path) -> None:
    for bad_id in (
        "../preds",
        "../run_metadata",
        "/tmp/escaped",
        "/",
        "//server/share",
        r"\tmp\escaped",
        r"\\server\share\x",
        r"a\b",
        r"..\preds",
        "C:/escaped",
        r"C:\escaped",
        "C:escaped",
        "team/",
        "a//b",
        "team/ /case",
        ".",
        "..",
        "./case",
        "team/.",
        "team/..",
        "",
        "   ",
        " django__django-11099 ",
        "bad\x00id",
        "bad\nid",
        "bad\x85id",
    ):
        with pytest.raises(ValueError, match="Invalid instance_id"):
            validate_instance_id(bad_id)

    for bad_profile_id in (
        "/tmp/escaped",
        "/",
        r"\tmp\escaped",
        r"\\server\share\x",
        "C:/escaped",
        r"C:\escaped",
        "team/",
        "team\\",
    ):
        with pytest.raises(ValueError, match="Invalid OpenClaw instance_id"):
            validate_profile_instance_id(bad_profile_id)

    # Legitimate SWE-bench and relative namespaced IDs remain accepted.
    for valid_id in (
        "django__django-11099",
        "owner__repo-123",
        "foo.bar-1_2",
        "pkg@1.2.3",
        ".v1-test",
        "a/b",
        "team/project/case-1",
        "org/repo__1",
        "org:repo__1",
        "a/..b",
        "中文/例",
    ):
        assert validate_instance_id(valid_id) == valid_id
        validate_profile_instance_id(valid_id)

    # Single-component custom prompt lookup continues to reject slash/backslash IDs.
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    for nested_id in ("a/b", "team/project/case-1", r"a\b", "/tmp/escaped", "../preds"):
        with pytest.raises(ValueError):
            resolve_custom_prompt_path(nested_id, prompts_dir)
    assert resolve_custom_prompt_path("django__django-11099", prompts_dir) == prompts_dir / "django__django-11099"
    assert resolve_custom_prompt_path("foo.bar-1_2", prompts_dir) == prompts_dir / "foo.bar-1_2"


def test_resume_ignores_spoofed_nested_result_ids(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    sub = store.results_dir / "sub"
    sub.mkdir(parents=True)
    spoof_abs = sub / "spoof.json"
    spoof_abs.write_text(
        json.dumps({"instance_id": str(spoof_abs.with_suffix("")), "success": True}),
        encoding="utf-8",
    )
    spoof_dup = sub / "dup.json"
    spoof_dup.write_text(
        json.dumps({"instance_id": "sub//dup", "success": True}),
        encoding="utf-8",
    )
    store.write_instance_result_file(_result("django__django-11099", with_prediction=True))
    store.write_instance_result_file(_result("team/project/case-1", with_prediction=True))

    assert store.load_attempted_instance_ids() == {"django__django-11099", "team/project/case-1"}
    assert store.load_attempted_instance_ids(successful_only=True) == {"django__django-11099", "team/project/case-1"}


def test_legitimate_swe_and_namespaced_ids_round_trip_contained(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    valid_ids = [
        "django__django-11099",
        "owner__repo-123",
        "foo.bar-1_2",
        "pkg@1.2.3",
        ".v1-test",
        "a/b",
        "team/project/case-1",
    ]
    instances = [_instance(iid) for iid in valid_ids]
    for iid in valid_ids:
        store.save_instance_result(_result(iid, with_prediction=True))

    results_root = store.results_dir.resolve()
    for iid in valid_ids:
        parts = iid.split("/")
        expected = store.results_dir.joinpath(*parts[:-1], f"{parts[-1]}.json")
        assert expected.is_file()
        assert expected.resolve().is_relative_to(results_root)

    resumed = RunOutputStore(tmp_path)
    assert resumed.load_attempted_instance_ids() == set(valid_ids)
    assert resumed.check_resume("cosh", successful_only=True, candidates=instances) == set(valid_ids)
