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

"""Deterministic unit tests for hardened SWE Docker workspace lifecycle."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.common.commands import CommandResult
from swe_runner.run.workspace.docker import (
    DockerManager,
    _force_remove_container,
    prepare_workspace_from_image,
)


def _ok(stdout: str = "cid-123\n", returncode: int = 0) -> CommandResult:
    return CommandResult(args=("docker",), returncode=returncode, stdout=stdout, stderr="")


def _manager(tmp_path: Path, instance_id: str = "repo__issue-42") -> DockerManager:
    return DockerManager(
        image_name="test-image:latest",
        instance_id=instance_id,
        work_dir=tmp_path / "workdir",
        container_timeout="2h",
        pull_timeout=30,
    )


class TestForceRemoveContainer:
    def test_force_remove_container_returns_none_and_logs_success_event(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with (
            caplog.at_level(logging.INFO, logger="swe_runner.run.workspace.docker"),
            patch("swe_runner.run.workspace.docker.run_command", return_value=_ok()) as run,
        ):
            result = _force_remove_container(
                "swe-sample",
                instance_id="sample",
                success_event="DOCKER_REMOVE_DONE",
            )

        assert result is None
        run.assert_called_once_with(["docker", "rm", "-f", "swe-sample"], timeout=30)
        assert "DOCKER_REMOVE_DONE instance=sample container=swe-sample" in caplog.text

    def test_force_remove_container_skips_success_event_on_nonzero_returncode(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with (
            caplog.at_level(logging.INFO, logger="swe_runner.run.workspace.docker"),
            patch("swe_runner.run.workspace.docker.run_command", return_value=_ok(returncode=1)),
        ):
            result = _force_remove_container(
                "swe-sample",
                instance_id="sample",
                success_event="DOCKER_REMOVE_DONE",
            )

        assert result is None
        assert "DOCKER_REMOVE_DONE" not in caplog.text

    def test_force_remove_container_swallows_exception_and_logs(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        timeout_err = subprocess.TimeoutExpired(["docker", "rm", "-f", "swe-sample"], 30)
        with (
            caplog.at_level(logging.DEBUG, logger="swe_runner.run.workspace.docker"),
            patch("swe_runner.run.workspace.docker.run_command", side_effect=timeout_err),
        ):
            assert _force_remove_container("swe-sample", instance_id="sample") is None
            assert (
                _force_remove_container(
                    "swe-sample",
                    instance_id="sample",
                    log_event="DOCKER_REMOVE_STALE_SKIP",
                    success_event="DOCKER_REMOVE_DONE",
                )
                is None
            )

        assert "DOCKER_CLEANUP_FAILED instance=sample container=swe-sample" in caplog.text
        assert "DOCKER_REMOVE_STALE_SKIP instance=sample container=swe-sample" in caplog.text
        assert "DOCKER_REMOVE_DONE" not in caplog.text

    @pytest.mark.parametrize("interrupt_cls", [KeyboardInterrupt, SystemExit])
    def test_force_remove_container_captures_base_exception_even_if_logging_fails(
        self, interrupt_cls: type[BaseException]
    ) -> None:
        interrupt = interrupt_cls("interrupted during rm -f")
        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=interrupt),
            patch("swe_runner.run.workspace.docker.logger.warning", side_effect=KeyboardInterrupt("log fail")),
        ):
            captured = _force_remove_container("swe-sample", instance_id="sample")

        assert captured is interrupt


class TestPrepareWorkspaceFromImageHardening:
    def test_prepare_workspace_command_order_and_repo_excludes_after_removal(self, tmp_path: Path) -> None:
        work_dir = tmp_path / "repo"
        events: list[str] = []

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            events.append(f"cmd:{cmd[1]}")
            return _ok()

        def _exclude_side_effect(target: Path, *, instance_id: str) -> None:
            assert target == work_dir
            assert instance_id == "sample"
            events.append("install_repo_exclude_rules")

        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            patch("swe_runner.run.workspace.docker.install_repo_exclude_rules", side_effect=_exclude_side_effect),
        ):
            result = prepare_workspace_from_image(
                "img:latest",
                instance_id="sample",
                work_dir=work_dir,
            )

        assert result == work_dir
        assert work_dir.exists()
        assert events == [
            "cmd:pull",
            "cmd:rm",
            "cmd:create",
            "cmd:cp",
            "cmd:rm",
            "install_repo_exclude_rules",
        ]

    def test_prepare_workspace_tolerates_pre_create_rm_exception(self, tmp_path: Path) -> None:
        work_dir = tmp_path / "repo"
        rm_calls = 0

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            nonlocal rm_calls
            if cmd[:3] == ["docker", "rm", "-f"]:
                rm_calls += 1
                if rm_calls == 1:
                    raise subprocess.TimeoutExpired(cmd, 30)
            return _ok()

        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            patch("swe_runner.run.workspace.docker.install_repo_exclude_rules") as excludes,
        ):
            result = prepare_workspace_from_image("img:latest", instance_id="sample", work_dir=work_dir)

        assert result == work_dir
        assert rm_calls == 2
        excludes.assert_called_once_with(work_dir, instance_id="sample")

    def test_prepare_workspace_cleans_target_dir_on_pre_create_rm_interrupt(self, tmp_path: Path) -> None:
        work_dir = tmp_path / "repo"
        interrupt = KeyboardInterrupt("ctrl-c during stale rm")
        commands: list[list[str]] = []

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            commands.append(cmd)
            if cmd[:3] == ["docker", "rm", "-f"]:
                raise interrupt
            return _ok()

        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            patch("swe_runner.run.workspace.docker.install_repo_exclude_rules") as excludes,
            pytest.raises(KeyboardInterrupt) as caught,
        ):
            prepare_workspace_from_image("img:latest", instance_id="sample", work_dir=work_dir)

        assert caught.value is interrupt
        assert not work_dir.exists()
        assert [c[1] for c in commands] == ["pull", "rm"]
        excludes.assert_not_called()

    @pytest.mark.parametrize("stage", ["create", "cp"])
    @pytest.mark.parametrize("error_type", [subprocess.CalledProcessError, KeyboardInterrupt])
    def test_prepare_workspace_cleans_container_before_removing_partial_dir(
        self,
        tmp_path: Path,
        stage: str,
        error_type: type[BaseException],
    ) -> None:
        work_dir = tmp_path / "repo"
        order: list[str] = []
        rm_count = 0
        error = (
            subprocess.CalledProcessError(1, ["docker", stage])
            if error_type is subprocess.CalledProcessError
            else error_type(f"interrupted in {stage}")
        )

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            nonlocal rm_count
            if cmd[:2] == ["docker", "rm"]:
                rm_count += 1
                if rm_count == 2:
                    # Target directory must still exist while container removal runs first.
                    assert work_dir.exists()
                    order.append("post_rm")
                return _ok()
            if cmd[:2] == ["docker", "create"]:
                order.append("create")
                if stage == "create":
                    raise error
                return _ok()
            if cmd[:2] == ["docker", "cp"]:
                order.append("cp")
                (work_dir / "partial.py").write_text("half-written", encoding="utf-8")
                if stage == "cp":
                    raise error
                return _ok()
            return _ok()

        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            patch("swe_runner.run.workspace.docker.install_repo_exclude_rules") as excludes,
            pytest.raises(error_type) as caught,
        ):
            prepare_workspace_from_image("img:latest", instance_id="sample", work_dir=work_dir)

        assert caught.value is error
        assert not work_dir.exists()
        assert order[-1] == "post_rm"
        assert rm_count == 2
        excludes.assert_not_called()

    @pytest.mark.parametrize(
        "cleanup_error",
        [
            subprocess.TimeoutExpired(["docker", "rm", "-f", "swe-prep-sample"], 30),
            KeyboardInterrupt("second interrupt in rm"),
            SystemExit(2),
        ],
    )
    def test_prepare_workspace_cleanup_failure_never_masks_primary_error(
        self,
        tmp_path: Path,
        cleanup_error: BaseException,
    ) -> None:
        work_dir = tmp_path / "repo"
        primary = RuntimeError("docker cp stream aborted")
        rm_calls = 0

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            nonlocal rm_calls
            if cmd[:2] == ["docker", "rm"]:
                rm_calls += 1
                if rm_calls == 2:
                    raise cleanup_error
                return _ok()
            if cmd[:2] == ["docker", "cp"]:
                (work_dir / "partial.txt").write_text("partial", encoding="utf-8")
                raise primary
            return _ok()

        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            pytest.raises(RuntimeError) as caught,
        ):
            prepare_workspace_from_image("img:latest", instance_id="sample", work_dir=work_dir)

        assert caught.value is primary
        assert rm_calls == 2
        assert not work_dir.exists()

    def test_prepare_workspace_post_copy_rm_exception_logs_and_succeeds(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        work_dir = tmp_path / "repo"
        rm_calls = 0

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            nonlocal rm_calls
            if cmd[:2] == ["docker", "rm"]:
                rm_calls += 1
                if rm_calls == 2:
                    raise subprocess.TimeoutExpired(cmd, 30)
            return _ok()

        with (
            caplog.at_level(logging.WARNING, logger="swe_runner.run.workspace.docker"),
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            patch("swe_runner.run.workspace.docker.install_repo_exclude_rules") as excludes,
        ):
            result = prepare_workspace_from_image("img:latest", instance_id="sample", work_dir=work_dir)

        assert result == work_dir
        assert work_dir.exists()
        assert "DOCKER_CLEANUP_FAILED" in caplog.text
        excludes.assert_called_once_with(work_dir, instance_id="sample")

    def test_prepare_workspace_post_copy_rm_interrupt_cleans_target_dir_and_reraises(
        self, tmp_path: Path
    ) -> None:
        work_dir = tmp_path / "repo"
        interrupt = KeyboardInterrupt("ctrl-c during post-copy rm")
        rm_calls = 0

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            nonlocal rm_calls
            if cmd[:2] == ["docker", "rm"]:
                rm_calls += 1
                if rm_calls == 2:
                    raise interrupt
            if cmd[:2] == ["docker", "cp"]:
                (work_dir / "file.py").write_text("copied", encoding="utf-8")
            return _ok()

        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            patch("swe_runner.run.workspace.docker.install_repo_exclude_rules") as excludes,
            pytest.raises(KeyboardInterrupt) as caught,
        ):
            prepare_workspace_from_image("img:latest", instance_id="sample", work_dir=work_dir)

        assert caught.value is interrupt
        assert not work_dir.exists()
        excludes.assert_not_called()

    @pytest.mark.parametrize("error_type", [OSError, KeyboardInterrupt])
    def test_prepare_workspace_repo_exclude_failure_removes_target_dir(
        self,
        tmp_path: Path,
        error_type: type[BaseException],
    ) -> None:
        work_dir = tmp_path / "repo"
        error = error_type("cannot write exclude rules")

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            if cmd[:2] == ["docker", "cp"]:
                (work_dir / "copied.py").write_text("data", encoding="utf-8")
            return _ok()

        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            patch("swe_runner.run.workspace.docker.install_repo_exclude_rules", side_effect=error),
            pytest.raises(error_type) as caught,
        ):
            prepare_workspace_from_image("img:latest", instance_id="sample", work_dir=work_dir)

        assert caught.value is error
        assert not work_dir.exists()


class TestDockerManagerStartHardening:
    def test_manager_rejects_internal_whitespace_in_image_name(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="whitespace"):
            DockerManager("example.com/org/app:bad tag", work_dir=tmp_path / "workdir")

    def test_start_removes_stale_container_before_clearing_dirty_work_dir(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        (manager.work_dir / ".git").mkdir(parents=True)
        (manager.work_dir / ".git" / "index.lock").write_text("stale lock", encoding="utf-8")
        (manager.work_dir / "leftover.txt").write_text("dirty file", encoding="utf-8")
        observed: list[tuple[str, bool]] = []

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            if cmd[:2] == ["docker", "rm"]:
                # Stale bind mount must be released before wiping dirty work_dir.
                observed.append(("rm", (manager.work_dir / "leftover.txt").exists()))
            elif cmd[:2] == ["docker", "run"]:
                # work_dir must be completely clean before docker run mounts it.
                observed.append(("run", list(manager.work_dir.iterdir()) == []))
            elif cmd[:2] == ["docker", "cp"]:
                (manager.work_dir / "fresh.py").write_text("clean", encoding="utf-8")
            return _ok()

        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            patch("swe_runner.run.workspace.docker.install_repo_exclude_rules"),
        ):
            result = manager.start()

        assert result == manager.work_dir
        assert observed == [("rm", True), ("run", True)]
        assert not (manager.work_dir / ".git" / "index.lock").exists()
        assert not (manager.work_dir / "leftover.txt").exists()
        assert (manager.work_dir / "fresh.py").exists()

    def test_start_propagates_interrupt_during_stale_removal_without_wiping_work_dir(
        self, tmp_path: Path
    ) -> None:
        manager = _manager(tmp_path)
        manager.work_dir.mkdir(parents=True)
        marker = manager.work_dir / "existing.txt"
        marker.write_text("keep", encoding="utf-8")
        interrupt = KeyboardInterrupt("ctrl-c during stale rm")
        commands: list[list[str]] = []

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            commands.append(cmd)
            if cmd[:2] == ["docker", "rm"]:
                raise interrupt
            return _ok()

        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            pytest.raises(KeyboardInterrupt) as caught,
        ):
            manager.start()

        assert caught.value is interrupt
        assert marker.read_text(encoding="utf-8") == "keep"
        assert [c[1] for c in commands] == ["pull", "rm"]
        assert manager.container_id is None

    def test_start_failed_pull_preserves_existing_work_dir(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        manager.work_dir.mkdir(parents=True)
        marker = manager.work_dir / "prior.txt"
        marker.write_text("preserve me", encoding="utf-8")
        failed = CommandResult(("docker",), 1, "", "network unreachable")

        with (
            patch("swe_runner.run.workspace.docker.run_command", return_value=failed),
            pytest.raises(RuntimeError, match="network unreachable"),
        ):
            manager.start()

        assert marker.read_text(encoding="utf-8") == "preserve me"
        assert manager.container_id is None

    @pytest.mark.parametrize(
        "run_error",
        [
            subprocess.CalledProcessError(125, ["docker", "run"]),
            subprocess.TimeoutExpired(["docker", "run"], 60),
            KeyboardInterrupt("interrupted during docker run"),
        ],
    )
    def test_start_cleans_container_and_work_dir_when_docker_run_fails(
        self,
        tmp_path: Path,
        run_error: BaseException,
    ) -> None:
        manager = _manager(tmp_path)
        commands: list[list[str]] = []

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            commands.append(cmd)
            if cmd[:2] == ["docker", "run"]:
                raise run_error
            return _ok()

        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            pytest.raises(type(run_error)) as caught,
        ):
            manager.start()

        assert caught.value is run_error
        assert [c[1] for c in commands] == ["pull", "rm", "run", "rm"]
        assert commands[-1] == ["docker", "rm", "-f", manager.container_name]
        assert manager.container_id is None
        assert not manager.work_dir.exists()

    @pytest.mark.parametrize("stage", ["cp", "exclude"])
    @pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt, SystemExit])
    def test_start_cleans_container_and_partial_work_dir_on_post_run_failure(
        self,
        tmp_path: Path,
        stage: str,
        error_type: type[BaseException],
    ) -> None:
        manager = _manager(tmp_path)
        error = error_type(f"failure in {stage}")
        commands: list[list[str]] = []
        rm_saw_work_dir: list[bool] = []

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            commands.append(cmd)
            if cmd[:2] == ["docker", "cp"]:
                (manager.work_dir / "partial.py").write_text("partial", encoding="utf-8")
                if stage == "cp":
                    raise error
            elif cmd[:2] == ["docker", "rm"] and any(c[:2] == ["docker", "run"] for c in commands):
                # Force-remove runs before deleting the bind-mounted work_dir.
                rm_saw_work_dir.append(manager.work_dir.exists())
            return _ok()

        def _exclude_side_effect(work_dir: Path, *, instance_id: str) -> None:
            if stage == "exclude":
                raise error

        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            patch("swe_runner.run.workspace.docker.install_repo_exclude_rules", side_effect=_exclude_side_effect),
            pytest.raises(error_type) as caught,
        ):
            manager.start()

        assert caught.value is error
        assert rm_saw_work_dir == [True]
        assert commands[-1] == ["docker", "rm", "-f", manager.container_name]
        assert manager.container_id is None
        assert not manager.work_dir.exists()

    @pytest.mark.parametrize(
        "cleanup_error",
        [
            subprocess.TimeoutExpired(["docker", "rm", "-f", "swe-repo__issue-42"], 30),
            KeyboardInterrupt("second ctrl-c during rollback"),
            SystemExit(1),
        ],
    )
    def test_start_rollback_failure_never_masks_primary_error(
        self,
        tmp_path: Path,
        cleanup_error: BaseException,
    ) -> None:
        manager = _manager(tmp_path)
        primary = subprocess.CalledProcessError(1, ["docker", "cp"])
        rm_calls = 0

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            nonlocal rm_calls
            if cmd[:2] == ["docker", "rm"]:
                rm_calls += 1
                if rm_calls == 2:
                    raise cleanup_error
                return _ok()
            if cmd[:2] == ["docker", "cp"]:
                (manager.work_dir / "partial.py").write_text("partial", encoding="utf-8")
                raise primary
            return _ok()

        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            pytest.raises(subprocess.CalledProcessError) as caught,
        ):
            manager.start()

        assert caught.value is primary
        assert rm_calls == 2
        assert manager.container_id is None
        assert not manager.work_dir.exists()


class TestDockerManagerCleanupHardening:
    def test_cleanup_passes_check_true_to_docker_stop(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        manager._container_id = "cid-123"
        manager.work_dir.mkdir(parents=True)

        with patch("swe_runner.run.workspace.docker.run_command", return_value=_ok()) as run:
            manager.cleanup(timeout=45)

        run.assert_called_once_with(
            ["docker", "stop", "--time", "45", manager.container_name],
            timeout=75,
            check=True,
        )
        assert manager.container_id is None
        assert not manager.work_dir.exists()

    def test_cleanup_nonzero_docker_stop_falls_back_to_force_remove(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        manager = _manager(tmp_path)
        manager._container_id = "cid-123"
        manager.work_dir.mkdir(parents=True)
        (manager.work_dir / "artifact.txt").write_text("temp", encoding="utf-8")
        commands: list[list[str]] = []

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            commands.append(cmd)
            if cmd[:2] == ["docker", "stop"]:
                assert kwargs.get("check") is True
                raise subprocess.CalledProcessError(1, cmd, stderr="stop failed")
            return _ok()

        with (
            caplog.at_level(logging.INFO, logger="swe_runner.run.workspace.docker"),
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
        ):
            manager.cleanup(timeout=10)

        assert commands == [
            ["docker", "stop", "--time", "10", manager.container_name],
            ["docker", "rm", "-f", manager.container_name],
        ]
        assert "DOCKER_STOP_FAILED" in caplog.text
        assert f"DOCKER_REMOVE_DONE instance={manager.instance_id} container={manager.container_name}" in caplog.text
        assert manager.container_id is None
        assert not manager.work_dir.exists()

    def test_cleanup_fallback_rm_exception_still_resets_state_and_removes_work_dir(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        manager = _manager(tmp_path)
        manager._container_id = "cid-123"
        manager.work_dir.mkdir(parents=True)
        (manager.work_dir / "artifact.txt").write_text("temp", encoding="utf-8")

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            if cmd[:2] == ["docker", "stop"]:
                raise subprocess.CalledProcessError(1, cmd)
            raise subprocess.TimeoutExpired(cmd, 30)

        with (
            caplog.at_level(logging.INFO, logger="swe_runner.run.workspace.docker"),
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
        ):
            manager.cleanup(timeout=0)

        assert "DOCKER_CLEANUP_FAILED" in caplog.text
        assert "DOCKER_REMOVE_DONE" not in caplog.text
        assert manager.container_id is None
        assert not manager.work_dir.exists()

    @pytest.mark.parametrize("interrupt_cls", [KeyboardInterrupt, SystemExit])
    def test_cleanup_stop_interrupt_still_force_removes_and_cleans_work_dir(
        self,
        tmp_path: Path,
        interrupt_cls: type[BaseException],
    ) -> None:
        manager = _manager(tmp_path)
        manager._container_id = "cid-123"
        manager.work_dir.mkdir(parents=True)
        (manager.work_dir / "artifact.txt").write_text("temp", encoding="utf-8")
        interrupt = interrupt_cls("ctrl-c during docker stop")
        commands: list[list[str]] = []

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            commands.append(cmd)
            if cmd[:2] == ["docker", "stop"]:
                raise interrupt
            return _ok()

        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            patch("swe_runner.run.workspace.docker.logger.warning", side_effect=KeyboardInterrupt("log interrupt")),
            pytest.raises(interrupt_cls) as caught,
        ):
            manager.cleanup(timeout=0)

        assert caught.value is interrupt
        assert commands == [
            ["docker", "stop", "--time", "0", manager.container_name],
            ["docker", "rm", "-f", manager.container_name],
        ]
        assert manager.container_id is None
        assert not manager.work_dir.exists()

    def test_cleanup_fallback_rm_interrupt_still_cleans_work_dir_and_reraises(
        self, tmp_path: Path
    ) -> None:
        manager = _manager(tmp_path)
        manager._container_id = "cid-123"
        manager.work_dir.mkdir(parents=True)
        (manager.work_dir / "artifact.txt").write_text("temp", encoding="utf-8")
        rm_interrupt = KeyboardInterrupt("ctrl-c during fallback rm -f")

        def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
            if cmd[:2] == ["docker", "stop"]:
                raise subprocess.CalledProcessError(1, cmd)
            raise rm_interrupt

        with (
            patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
            pytest.raises(KeyboardInterrupt) as caught,
        ):
            manager.cleanup(timeout=0)

        assert caught.value is rm_interrupt
        assert manager.container_id is None
        assert not manager.work_dir.exists()
