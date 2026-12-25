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

"""Path validation regression tests for execution, workspace, and logging APIs."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from swe_runner.agents import AgentAdapter, PreparedAgentRun
from swe_runner.common.logging_config import setup_logging
from swe_runner.common.models import AgentConfig, AgentResult, Settings, SWEInstance
from swe_runner.common.path_validation import resolve_directory_path, resolve_replaceable_directory_path
from swe_runner.run.execution.complete import complete_instance_run
from swe_runner.run.execution.instance_lifecycle import InstanceRunLifecycle
from swe_runner.run.execution.orchestrator import Orchestrator
from swe_runner.run.io.output_store import RunOutputStore
from swe_runner.run.workspace.docker import DockerManager, prepare_workspace_from_image

_INVALID_PATHS: tuple[str, ...] = ("", "   ", "bad\x00p", "bad\np", "bad\x7fp", "bad\u0085p")


def _set_home_env(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    for key in ("USERPROFILE", "HOMEPATH") if os.name == "nt" else ("HOME",):
        monkeypatch.setenv(key, value)


def _sample_instance() -> SWEInstance:
    return SWEInstance(
        instance_id="demo__1", repo="org/repo", version="1.0", base_commit="abc123",
        problem_statement="Fix bug", patch="", test_patch="",
    )


class _NoSideEffectAdapter(AgentAdapter):
    @property
    def name(self) -> str:
        return "stub"

    def prepare_batch(self, instances: list[SWEInstance], settings: Settings) -> None:
        raise AssertionError("prepare_batch must not run on invalid output_dir")

    def prepare(self, instance: SWEInstance, settings: Settings) -> PreparedAgentRun:
        raise AssertionError("prepare must not run on invalid output_dir")

    def run(self, prepared: PreparedAgentRun) -> AgentResult:
        raise AssertionError("run must not run on invalid output_dir")


def test_setup_logging_validates_dir_and_suffix_before_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "   ")
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    dir_collision = tmp_path / "dir-collision"
    (dir_collision / "swe-runner.log").mkdir(parents=True)
    untouched = tmp_path / "never-created"
    root = logging.Logger("isolated-logging-paths")
    sentinel = logging.NullHandler()
    root.addHandler(sentinel)
    bad_dirs: tuple[Path | str, ...] = (*_INVALID_PATHS, "~/logs", blocker, blocker / "nested", dir_collision)

    with patch("swe_runner.common.logging_config.logging.getLogger", return_value=root):
        for bad_dir in bad_dirs:
            with pytest.raises(ValueError):
                setup_logging(bad_dir)
        for bad_suffix in (*_INVALID_PATHS, "../escape", "sub/dir"):
            with pytest.raises(ValueError):
                setup_logging(untouched, suffix=bad_suffix)
        assert not untouched.exists() and root.handlers == [sentinel]
        try:
            setup_logging("./~/logs", suffix=" eval ")
            assert (tmp_path / "~" / "logs" / "swe-runner. eval .log").is_file()
            setup_logging(" spaced logs")
            assert (tmp_path / " spaced logs" / "swe-runner.log").is_file()
            assert str(resolve_directory_path(" spaced logs ", label="output_dir")) == " spaced logs "
            home_dir = tmp_path / "home"
            home_dir.mkdir()
            _set_home_env(monkeypatch, str(home_dir))
            setup_logging("~/expanded-logs", suffix="run")
            assert (home_dir / "expanded-logs" / "swe-runner.run.log").is_file()
            monkeypatch.setattr("swe_runner.common.logging_config.os.sep", "/")
            monkeypatch.setattr("swe_runner.common.logging_config.os.altsep", None)
            if os.name != "nt":
                setup_logging(" trailing logs ")
                assert (tmp_path / " trailing logs " / "swe-runner.log").is_file()
                setup_logging(tmp_path / "posix-bs", suffix="a\\b")
                assert (tmp_path / "posix-bs" / "swe-runner.a\\b.log").is_file()
            with pytest.raises(ValueError, match="path separators"):
                setup_logging(tmp_path / "posix-slash", suffix="a/b")
        finally:
            for handler in root.handlers[:]:
                root.removeHandler(handler)
                handler.close()


def test_docker_workspace_validates_work_dir_before_pull_or_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "")
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    reset_mock = Mock()
    bad_dirs: tuple[Path | str, ...] = (
        *_INVALID_PATHS, "~/ws", blocker / "child", f"{blocker}{os.sep}", Path("."), Path("/"),
    )
    with patch("swe_runner.run.workspace.docker.pull_docker_image") as pull_mock:
        for bad in bad_dirs:
            with pytest.raises(ValueError):
                prepare_workspace_from_image("img:latest", instance_id="i1", work_dir=bad, reset_workspace=reset_mock)
            with pytest.raises(ValueError):
                DockerManager("img:latest", instance_id="i1", work_dir=bad)
        manager = DockerManager("img:latest", instance_id="i1", work_dir=tmp_path / "ok")
        manager.work_dir = blocker / "mutated"
        with pytest.raises(ValueError):
            manager.start()
        pull_mock.assert_not_called()
        reset_mock.assert_not_called()

    assert DockerManager("img:latest", work_dir="./~/ws").work_dir == tmp_path / "~" / "ws"
    assert str(DockerManager("img:latest", work_dir=" ws with spaces ").work_dir) == " ws with spaces "
    assert DockerManager("img:latest", work_dir=blocker).work_dir == blocker
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    _set_home_env(monkeypatch, str(home_dir))
    assert DockerManager("img:latest", work_dir="~/ws").work_dir == home_dir / "ws"

    monkeypatch.setattr("swe_runner.common.path_validation.os.sep", "/")
    monkeypatch.setattr("swe_runner.common.path_validation.os.altsep", None)
    assert resolve_replaceable_directory_path("ws\\", label="work_dir") == Path("ws\\")
    with pytest.raises(ValueError):
        resolve_replaceable_directory_path(f"{blocker}/", label="work_dir")


def test_execution_apis_validate_output_dir_before_cleanup_or_prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "   ")
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    instance = _sample_instance()
    settings = Settings(agent=AgentConfig(name="stub"))
    cleanup = Mock()
    prepared = PreparedAgentRun(
        instance=instance, settings=settings, work_dir=tmp_path, prompt="p",
        timeout=60, max_turns=1, base_revision="abc", cleanup_callbacks=[cleanup],
    )
    agent_result = AgentResult(raw_output="ok", patch=None, success=True, duration_seconds=0.1)
    injected_store = RunOutputStore(tmp_path / "valid-store")
    orchestrator = Orchestrator(_NoSideEffectAdapter(), settings)
    bad_dirs: tuple[Path | str, ...] = (*_INVALID_PATHS, "~/out", blocker, blocker / "nested")

    with patch("swe_runner.run.execution.complete.finalize_instance_result") as finalize_mock:
        for bad in bad_dirs:
            with pytest.raises(ValueError):
                complete_instance_run(agent_name="stub", prepared=prepared, agent_result=agent_result, output_dir=bad)
            with pytest.raises(ValueError):
                InstanceRunLifecycle(_NoSideEffectAdapter(), settings, bad, output_store=injected_store)
            with pytest.raises(ValueError):
                orchestrator.run_single(instance, bad)
            with pytest.raises(ValueError):
                orchestrator.run_batch([], bad)
            with pytest.raises(ValueError):
                orchestrator.run_batch([instance], bad)
        finalize_mock.assert_not_called()
        cleanup.assert_not_called()

    lifecycle = InstanceRunLifecycle(_NoSideEffectAdapter(), settings, "./~/anchored-out")
    assert lifecycle._output_dir == tmp_path / "~" / "anchored-out"
    assert lifecycle._output_store.output_dir == tmp_path / "~" / "anchored-out"
    assert orchestrator.run_batch([], "./~/empty-batch-out") == []


def test_complete_instance_run_injected_store_ignores_unused_output_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "   ")
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    instance = _sample_instance()
    settings = Settings(agent=AgentConfig(name="stub"))
    agent_result = AgentResult(raw_output="ok", patch=None, success=True, duration_seconds=0.1)
    store = RunOutputStore(tmp_path / "injected-store")
    bad_dirs: tuple[Path | str, ...] = (*_INVALID_PATHS, "~/out", blocker, blocker / "nested")

    with patch("swe_runner.run.workspace.patches.extract_patch", return_value="diff --git a/x b/x\n"):
        for bad in bad_dirs:
            cleanup = Mock()
            prepared = PreparedAgentRun(
                instance=instance, settings=settings, work_dir=tmp_path, prompt="p",
                timeout=60, max_turns=1, base_revision="abc", cleanup_callbacks=[cleanup],
            )
            result = complete_instance_run(
                agent_name="stub",
                prepared=prepared,
                agent_result=agent_result,
                output_dir=bad,
                output_store=store,
            )
            assert result.success is True
            cleanup.assert_called_once_with()

    predictions = json.loads(store.predictions_path.read_text(encoding="utf-8"))
    assert predictions["demo__1"]["model_patch"] == "diff --git a/x b/x\n"
    assert (store.results_dir / "demo__1.json").exists()
