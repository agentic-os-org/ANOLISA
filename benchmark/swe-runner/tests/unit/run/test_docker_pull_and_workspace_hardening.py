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

"""Regression tests for Docker pull timeout fallback, container ID, and workspace path safety."""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from swe_runner.common.commands import CommandResult
from swe_runner.run.workspace.docker import (
    DockerManager,
    _remove_path,
    prepare_workspace_from_image,
    pull_docker_image,
)


def _ok(stdout: str = "cid-123\n", returncode: int = 0, stderr: str = "") -> CommandResult:
    return CommandResult(args=("docker",), returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.mark.parametrize("blank_image", ["", "   ", "\t\n"])
def test_pull_docker_image_rejects_blank_image_name(blank_image: str) -> None:
    with (
        patch("swe_runner.run.workspace.docker.run_command") as mock_run,
        pytest.raises(ValueError, match="must not be empty"),
    ):
        pull_docker_image(blank_image)

    mock_run.assert_not_called()


@pytest.mark.parametrize(
    "image", ["img:v1\n", "\timg:v1", "img\r:v1", "im\x00g", "img\x1b", "img\x7f", "img\x85"]
)
@pytest.mark.parametrize("entry", ["pull", "prepare", "construct", "start"])
def test_raw_image_rejected_before_docker_or_workspace_changes(
    tmp_path: Path, image: str, entry: str
) -> None:
    work_dir = tmp_path / "checkout"
    work_dir.mkdir()
    marker = work_dir / "keep"
    marker.write_text("unchanged", encoding="utf-8")
    reset = Mock()
    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=AssertionError("unexpected Docker call")) as run,
        patch("swe_runner.run.workspace.docker._remove_path") as remove,
        pytest.raises(ValueError, match="control characters"),
    ):
        if entry == "pull":
            pull_docker_image(image)
        elif entry == "prepare":
            prepare_workspace_from_image(image, instance_id="case", work_dir=work_dir, reset_workspace=reset)
        elif entry == "construct":
            DockerManager(image, work_dir=work_dir)
        else:
            manager = DockerManager("img:v1", work_dir=work_dir)
            manager.image_name = image
            manager.start()

    reset.assert_not_called()
    run.assert_not_called()
    remove.assert_not_called()
    assert marker.read_text(encoding="utf-8") == "unchanged"


def test_pull_docker_image_strips_whitespace_without_retagging() -> None:
    with patch("swe_runner.run.workspace.docker.run_command", return_value=_ok()) as mock_run:
        pull_docker_image("  org/image:v1  ")

    assert [call.args[0] for call in mock_run.call_args_list] == [["docker", "pull", "org/image:v1"]]


def test_pull_docker_image_timeout_falls_back_to_cached_canonical_image(caplog: pytest.LogCaptureFixture) -> None:
    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        if cmd[:2] == ["docker", "pull"]:
            raise subprocess.TimeoutExpired(cmd, 30)
        if cmd[:3] == ["docker", "image", "inspect"]:
            return _ok(stdout="sha256:cached-local\n")
        raise AssertionError(f"unexpected command: {cmd}")

    with (
        caplog.at_level(logging.WARNING, logger="swe_runner.run.workspace.docker"),
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect) as mock_run,
    ):
        pull_docker_image("org/image:v1", pull_registry="mirror.test", pull_timeout=30)

    assert [call.args[0] for call in mock_run.call_args_list] == [
        ["docker", "pull", "mirror.test/org/image:v1"],
        ["docker", "image", "inspect", "--format", "{{.Id}}", "org/image:v1"],
    ]
    assert "timed out after 30s" in caplog.text
    assert "sha256:cached-local" in caplog.text


def test_pull_docker_image_timeout_falls_back_to_cached_mirror_after_inspect_timeout() -> None:
    inspect_calls = 0

    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        nonlocal inspect_calls
        if cmd[:2] == ["docker", "pull"]:
            raise subprocess.TimeoutExpired(cmd, 45)
        if cmd[:3] == ["docker", "image", "inspect"]:
            inspect_calls += 1
            if inspect_calls == 1:
                raise subprocess.TimeoutExpired(cmd, 30)
            return _ok(stdout="sha256:cached-mirror\n")
        if cmd[:2] == ["docker", "tag"]:
            return _ok()
        raise AssertionError(f"unexpected command: {cmd}")

    with patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect) as mock_run:
        pull_docker_image("org/image:v1", pull_registry="mirror.test", pull_timeout=45)

    assert [call.args[0] for call in mock_run.call_args_list] == [
        ["docker", "pull", "mirror.test/org/image:v1"],
        ["docker", "image", "inspect", "--format", "{{.Id}}", "org/image:v1"],
        ["docker", "image", "inspect", "--format", "{{.Id}}", "mirror.test/org/image:v1"],
        ["docker", "tag", "sha256:cached-mirror", "org/image:v1"],
    ]


def test_pull_docker_image_timeout_without_local_cache_raises_runtime_error() -> None:
    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        if cmd[:2] == ["docker", "pull"]:
            raise subprocess.TimeoutExpired(cmd, 15)
        return _ok(stdout="", returncode=1)

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect),
        pytest.raises(RuntimeError, match="timed out after 15s"),
    ):
        pull_docker_image("org/image:v1", pull_timeout=15)


def test_pull_docker_image_timeout_when_all_inspects_timeout_raises_runtime_error() -> None:
    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        raise subprocess.TimeoutExpired(cmd, 15)

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect),
        pytest.raises(RuntimeError, match="timed out after 15s"),
    ):
        pull_docker_image("org/image:v1", pull_registry="mirror.test", pull_timeout=15)


def test_pull_docker_image_nonzero_exit_without_stderr_reports_exit_code() -> None:
    failed = _ok(stdout="", returncode=2, stderr="")
    with (
        patch("swe_runner.run.workspace.docker.run_command", return_value=failed),
        pytest.raises(RuntimeError, match="exit code 2"),
    ):
        pull_docker_image("org/image:v1")


def test_pull_docker_image_tag_nonzero_exit_without_stderr_reports_exit_code() -> None:
    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        if cmd[:2] == ["docker", "pull"]:
            return _ok()
        if cmd[:2] == ["docker", "tag"]:
            return _ok(stdout="", returncode=3, stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect),
        pytest.raises(RuntimeError, match="Cannot tag mirror.test/org/image:v1 as org/image:v1: exit code 3"),
    ):
        pull_docker_image("org/image:v1", pull_registry="mirror.test")


def test_pull_docker_image_tag_timeout_raises_runtime_error_with_cause() -> None:
    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        if cmd[:2] == ["docker", "pull"]:
            return _ok()
        if cmd[:2] == ["docker", "tag"]:
            raise subprocess.TimeoutExpired(cmd, 30)
        raise AssertionError(f"unexpected command: {cmd}")

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect),
        pytest.raises(
            RuntimeError,
            match="Cannot tag mirror.test/org/image:v1 as org/image:v1: timed out after 30s",
        ) as exc_info,
    ):
        pull_docker_image("org/image:v1", pull_registry="mirror.test")

    assert isinstance(exc_info.value.__cause__, subprocess.TimeoutExpired)


def test_prepare_workspace_blank_image_preserves_existing_dir_and_skips_reset(tmp_path: Path) -> None:
    work_dir = tmp_path / "repo"
    work_dir.mkdir()
    marker = work_dir / "keep.txt"
    marker.write_text("existing", encoding="utf-8")
    reset_calls: list[str] = []

    with (
        patch("swe_runner.run.workspace.docker.run_command") as mock_run,
        pytest.raises(ValueError, match="must not be empty"),
    ):
        prepare_workspace_from_image(
            "   ",
            instance_id="case-blank",
            work_dir=work_dir,
            reset_workspace=lambda: reset_calls.append("called"),
        )

    assert reset_calls == []
    assert marker.read_text(encoding="utf-8") == "existing"
    mock_run.assert_not_called()


def test_start_rejects_empty_container_id_and_runs_cleanup(tmp_path: Path) -> None:
    work_dir = tmp_path / "workdir"
    manager = DockerManager(image_name="  test-image:latest  ", instance_id="sample", work_dir=work_dir)
    commands: list[list[str]] = []

    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        commands.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            return _ok(stdout="   \n")
        return _ok()

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect),
        pytest.raises(RuntimeError, match="empty container id"),
    ):
        manager.start()

    assert manager.container_id is None
    assert not work_dir.exists()
    assert commands == [
        ["docker", "pull", "test-image:latest"],
        ["docker", "rm", "-f", manager.container_name],
        [
            "docker",
            "run",
            "-d",
            "--name",
            manager.container_name,
            "-v",
            f"{work_dir}:{work_dir}",
            "-w",
            str(work_dir),
            "--rm",
            "test-image:latest",
            "sleep",
            "2h",
        ],
        ["docker", "rm", "-f", manager.container_name],
    ]


def test_prepare_workspace_and_start_replace_regular_file_at_work_dir(tmp_path: Path) -> None:
    prep_path = tmp_path / "prep-file"
    prep_path.write_text("stray file", encoding="utf-8")

    with (
        patch("swe_runner.run.workspace.docker.run_command", return_value=_ok()) as mock_prep_run,
        patch("swe_runner.run.workspace.docker.install_repo_exclude_rules"),
    ):
        result_dir = prepare_workspace_from_image("  img:latest  ", instance_id="case-1", work_dir=prep_path)

    assert result_dir == prep_path
    assert prep_path.is_dir()
    create_cmds = [call.args[0] for call in mock_prep_run.call_args_list if call.args[0][:2] == ["docker", "create"]]
    assert create_cmds == [["docker", "create", "--name", "swe-prep-case-1", "img:latest", "sleep", "1"]]

    start_path = tmp_path / "start-file"
    start_path.write_text("stray file", encoding="utf-8")
    manager = DockerManager(image_name="img:latest", instance_id="case-2", work_dir=start_path)

    with (
        patch("swe_runner.run.workspace.docker.run_command", return_value=_ok()),
        patch("swe_runner.run.workspace.docker.install_repo_exclude_rules"),
    ):
        manager.start()

    assert start_path.is_dir()


def test_remove_path_unlinks_symlinks_without_touching_target_and_handles_missing(tmp_path: Path) -> None:
    assert _remove_path(tmp_path / "does-not-exist") is False

    target_dir = tmp_path / "real-target"
    target_dir.mkdir()
    sentinel = target_dir / "keep.txt"
    sentinel.write_text("preserve", encoding="utf-8")

    live_link = tmp_path / "live-link"
    broken_link = tmp_path / "broken-link"
    try:
        live_link.symlink_to(target_dir, target_is_directory=True)
        broken_link.symlink_to(tmp_path / "missing-target", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")

    assert _remove_path(live_link) is True
    assert not live_link.is_symlink()
    assert sentinel.read_text(encoding="utf-8") == "preserve"

    assert _remove_path(broken_link) is True
    assert not broken_link.is_symlink()


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS directory junctions are Windows-only")
def test_remove_path_unlinks_windows_junction_without_deleting_target(tmp_path: Path) -> None:
    target_dir = tmp_path / "junction-target"
    target_dir.mkdir()
    sentinel = target_dir / "keep.txt"
    sentinel.write_text("preserve", encoding="utf-8")

    junction = tmp_path / "work-junction"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(target_dir)], check=True, capture_output=True)
    assert junction.is_junction()

    assert _remove_path(junction) is True
    assert not junction.is_junction()
    assert not junction.exists()
    assert sentinel.read_text(encoding="utf-8") == "preserve"


def test_remove_path_returns_false_and_cleanup_skips_removed_log_when_unlink_fails(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    work_file = tmp_path / "locked-work-file"
    work_file.write_text("locked", encoding="utf-8")
    manager = DockerManager(image_name="img:latest", instance_id="case-locked", work_dir=work_file)

    with (
        caplog.at_level(logging.INFO, logger="swe_runner.run.workspace.docker"),
        patch.object(Path, "unlink", side_effect=PermissionError("access denied")),
        patch("swe_runner.run.workspace.docker.run_command", return_value=_ok()),
    ):
        assert _remove_path(work_file) is False
        manager.cleanup()

    assert work_file.exists()
    assert "DOCKER_WORKDIR_REMOVED" not in caplog.text


def test_cleanup_removes_file_work_dir_and_logs_removed(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    work_file = tmp_path / "stray-work-file"
    work_file.write_text("stray", encoding="utf-8")
    manager = DockerManager(image_name="img:latest", instance_id="case-3", work_dir=work_file)

    with (
        caplog.at_level(logging.INFO, logger="swe_runner.run.workspace.docker"),
        patch("swe_runner.run.workspace.docker.run_command", return_value=_ok()),
    ):
        manager.cleanup()

    assert not work_file.exists()
    assert "DOCKER_WORKDIR_REMOVED instance=case-3" in caplog.text


def test_remove_path_returns_false_when_path_inspection_raises(tmp_path: Path) -> None:
    target = tmp_path / "workdir"
    target.mkdir()

    with patch.object(Path, "lstat", side_effect=PermissionError("access denied")):
        assert _remove_path(target) is False


def test_remove_path_returns_false_when_final_inspection_is_inaccessible(tmp_path: Path) -> None:
    work_file = tmp_path / "locked-work-file"
    work_file.write_text("locked", encoding="utf-8")
    real_lstat = Path.lstat
    calls = 0

    def flaky_lstat(path: Path):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise PermissionError("stat denied")
        return real_lstat(path)

    with (
        patch.object(Path, "lstat", flaky_lstat),
        patch.object(Path, "unlink", side_effect=PermissionError("unlink denied")),
    ):
        assert _remove_path(work_file) is False


def test_cleanup_remove_error_does_not_mask_primary_interrupt(tmp_path: Path) -> None:
    target = tmp_path / "workdir"
    target.mkdir()
    manager = DockerManager(image_name="img:latest", instance_id="case-interrupt", work_dir=target)
    manager._container_id = "cid-123"
    interrupt = KeyboardInterrupt("ctrl-c during docker stop")

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=interrupt),
        patch("swe_runner.run.workspace.docker._remove_path", side_effect=PermissionError("access denied")),
        pytest.raises(KeyboardInterrupt) as caught,
    ):
        manager.cleanup(timeout=0)

    assert caught.value is interrupt
    assert manager.container_id is None


def test_prepare_cleanup_remove_error_does_not_mask_primary_failure(tmp_path: Path) -> None:
    work_dir = tmp_path / "repo"
    primary = RuntimeError("docker cp failed")

    def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
        if cmd[:2] == ["docker", "cp"]:
            raise primary
        return _ok()

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
        patch("swe_runner.run.workspace.docker.install_repo_exclude_rules"),
        patch(
            "swe_runner.run.workspace.docker._remove_path",
            side_effect=[False, PermissionError("access denied")],
        ) as remove,
        pytest.raises(RuntimeError) as caught,
    ):
        prepare_workspace_from_image("img:latest", instance_id="sample", work_dir=work_dir)

    assert caught.value is primary
    assert remove.call_count == 2


def test_start_rollback_remove_error_does_not_mask_primary_failure(tmp_path: Path) -> None:
    work_dir = tmp_path / "workdir"
    work_dir.mkdir()
    manager = DockerManager(image_name="img:latest", instance_id="case-start", work_dir=work_dir)
    primary = RuntimeError("docker run failed")

    def _run_side_effect(cmd: list[str], **kwargs) -> CommandResult:
        if cmd[:2] == ["docker", "run"]:
            raise primary
        return _ok()

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_run_side_effect),
        patch("swe_runner.run.workspace.docker.install_repo_exclude_rules"),
        patch(
            "swe_runner.run.workspace.docker._remove_path",
            side_effect=[False, PermissionError("access denied")],
        ) as remove,
        pytest.raises(RuntimeError) as caught,
    ):
        manager.start()

    assert caught.value is primary
    assert remove.call_count == 2
    assert manager.container_id is None


@pytest.mark.parametrize(
    ("image_name", "expected_pull"),
    [
        ("Example/repo:tag", "mirror.test/repo:tag"),
        ("LOCALHOST/repo:tag", "mirror.test/repo:tag"),
        ("LOCALHOST:5000/repo:tag", "mirror.test/repo:tag"),
        ("Example:5000/repo:tag", "mirror.test/repo:tag"),
        ("MyRegistry/ns/repo:1.0", "mirror.test/ns/repo:1.0"),
    ],
)
def test_pull_docker_image_strips_uppercase_single_label_registry(
    image_name: str,
    expected_pull: str,
) -> None:
    with patch("swe_runner.run.workspace.docker.run_command", return_value=_ok()) as mock_run:
        pull_docker_image(image_name, pull_registry="mirror.test")

    assert [call.args[0] for call in mock_run.call_args_list] == [
        ["docker", "pull", expected_pull],
        ["docker", "tag", expected_pull, image_name],
    ]


def test_pull_docker_image_keeps_lowercase_namespace_under_mirror() -> None:
    with patch("swe_runner.run.workspace.docker.run_command", return_value=_ok()) as mock_run:
        pull_docker_image("example/repo:tag", pull_registry="mirror.test")

    assert [call.args[0] for call in mock_run.call_args_list] == [
        ["docker", "pull", "mirror.test/example/repo:tag"],
        ["docker", "tag", "mirror.test/example/repo:tag", "example/repo:tag"],
    ]


def test_pull_docker_image_does_not_strip_invalid_uppercase_host() -> None:
    with patch("swe_runner.run.workspace.docker.run_command", return_value=_ok()) as mock_run:
        pull_docker_image("Example_/repo:tag", pull_registry="mirror.test")

    assert mock_run.call_args_list[0].args[0] == ["docker", "pull", "mirror.test/Example_/repo:tag"]


def test_pull_docker_image_uppercase_registry_fallback_prefers_cached_canonical() -> None:
    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        if cmd[:2] == ["docker", "pull"]:
            return _ok(stdout="", returncode=1, stderr="not found")
        if cmd[:3] == ["docker", "image", "inspect"]:
            return _ok(stdout="sha256:cached-canonical\n")
        raise AssertionError(f"unexpected command: {cmd}")

    with patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect) as mock_run:
        pull_docker_image("Example/repo:tag", pull_registry="mirror.test")

    assert [call.args[0] for call in mock_run.call_args_list] == [
        ["docker", "pull", "mirror.test/repo:tag"],
        ["docker", "image", "inspect", "--format", "{{.Id}}", "Example/repo:tag"],
    ]


def test_pull_docker_image_uppercase_registry_fallback_uses_cached_mirror() -> None:
    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        if cmd[:2] == ["docker", "pull"]:
            return _ok(stdout="", returncode=1, stderr="not found")
        if cmd[:3] == ["docker", "image", "inspect"]:
            if cmd[-1] == "Example/repo:tag":
                return _ok(stdout="", returncode=1)
            return _ok(stdout="sha256:cached-mirror\n")
        if cmd[:2] == ["docker", "tag"]:
            return _ok()
        raise AssertionError(f"unexpected command: {cmd}")

    with patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect) as mock_run:
        pull_docker_image("Example/repo:tag", pull_registry="mirror.test")

    assert [call.args[0] for call in mock_run.call_args_list] == [
        ["docker", "pull", "mirror.test/repo:tag"],
        ["docker", "image", "inspect", "--format", "{{.Id}}", "Example/repo:tag"],
        ["docker", "image", "inspect", "--format", "{{.Id}}", "mirror.test/repo:tag"],
        ["docker", "tag", "sha256:cached-mirror", "Example/repo:tag"],
    ]
