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

"""Regression tests for bounded SWE Docker workspace create, run, and copy timeouts."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from swe_runner.common.commands import CommandResult
from swe_runner.run.workspace import docker as docker_mod
from swe_runner.run.workspace.docker import (
    DEFAULT_DOCKER_PULL_TIMEOUT_SECONDS,
    DockerManager,
    prepare_workspace_from_image,
    pull_docker_image,
)

_INVALID_TIMEOUTS: tuple[object, ...] = (
    0,
    -1,
    0.0,
    -0.5,
    True,
    False,
    float("inf"),
    float("-inf"),
    float("nan"),
    "120",
    None,
)


def _ok(stdout: str = "cid-123\n", returncode: int = 0) -> CommandResult:
    return CommandResult(args=("docker",), returncode=returncode, stdout=stdout, stderr="")


def test_default_docker_workspace_timeout_constants_and_exports() -> None:
    assert DEFAULT_DOCKER_PULL_TIMEOUT_SECONDS == 1200
    assert docker_mod.DEFAULT_DOCKER_START_TIMEOUT_SECONDS == 120
    assert docker_mod.DEFAULT_DOCKER_COPY_TIMEOUT_SECONDS == 300
    assert "DEFAULT_DOCKER_PULL_TIMEOUT_SECONDS" in docker_mod.__all__
    assert "DEFAULT_DOCKER_START_TIMEOUT_SECONDS" in docker_mod.__all__
    assert "DEFAULT_DOCKER_COPY_TIMEOUT_SECONDS" in docker_mod.__all__

    manager = DockerManager(image_name="img:latest", instance_id="repo__1")
    assert manager.pull_timeout == 1200
    assert manager.start_timeout == 120
    assert manager.copy_timeout == 300


def test_prepare_workspace_passes_default_create_and_copy_timeouts(tmp_path: Path) -> None:
    work_dir = tmp_path / "repo"
    recorded: list[tuple[list[str], dict[str, object]]] = []

    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        recorded.append((list(cmd), dict(kwargs)))
        return _ok()

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect),
        patch("swe_runner.run.workspace.docker.install_repo_exclude_rules"),
    ):
        result = prepare_workspace_from_image("img:latest", instance_id="sample", work_dir=work_dir)

    assert result == work_dir
    assert [(cmd[:2], kwargs.get("timeout"), kwargs.get("check")) for cmd, kwargs in recorded] == [
        (["docker", "pull"], 1200, None),
        (["docker", "rm"], 30, None),
        (["docker", "create"], 120, True),
        (["docker", "cp"], 300, True),
        (["docker", "rm"], 30, None),
    ]


def test_docker_manager_start_passes_default_start_and_copy_timeouts(tmp_path: Path) -> None:
    work_dir = tmp_path / "workdir"
    manager = DockerManager(image_name="img:latest", instance_id="sample", work_dir=work_dir)
    recorded: list[tuple[list[str], dict[str, object]]] = []

    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        recorded.append((list(cmd), dict(kwargs)))
        return _ok()

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect),
        patch("swe_runner.run.workspace.docker.install_repo_exclude_rules"),
    ):
        result = manager.start()

    assert result == work_dir
    assert [(cmd[:2], kwargs.get("timeout"), kwargs.get("check")) for cmd, kwargs in recorded] == [
        (["docker", "pull"], 1200, None),
        (["docker", "rm"], 30, None),
        (["docker", "run"], 120, True),
        (["docker", "cp"], 300, True),
    ]


@pytest.mark.parametrize(
    ("pull_timeout", "create_timeout", "copy_timeout"),
    [(60, 45, 90), (60.5, 12.5, 25.5)],
)
def test_prepare_workspace_forwards_custom_timeouts(
    tmp_path: Path,
    pull_timeout: int | float,
    create_timeout: int | float,
    copy_timeout: int | float,
) -> None:
    work_dir = tmp_path / "repo"
    recorded: list[tuple[list[str], dict[str, object]]] = []

    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        recorded.append((list(cmd), dict(kwargs)))
        return _ok()

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect),
        patch("swe_runner.run.workspace.docker.install_repo_exclude_rules"),
    ):
        prepare_workspace_from_image(
            "img:latest",
            instance_id="sample",
            work_dir=work_dir,
            pull_timeout=pull_timeout,
            create_timeout=create_timeout,
            copy_timeout=copy_timeout,
        )

    timeouts_by_subcmd = {cmd[1]: kwargs.get("timeout") for cmd, kwargs in recorded if cmd[1] != "rm"}
    assert timeouts_by_subcmd == {
        "pull": pull_timeout,
        "create": create_timeout,
        "cp": copy_timeout,
    }


@pytest.mark.parametrize(
    ("pull_timeout", "start_timeout", "copy_timeout"),
    [(60, 45, 90), (60.5, 12.5, 25.5)],
)
def test_docker_manager_start_forwards_custom_timeouts(
    tmp_path: Path,
    pull_timeout: int | float,
    start_timeout: int | float,
    copy_timeout: int | float,
) -> None:
    work_dir = tmp_path / "workdir"
    manager = DockerManager(
        image_name="img:latest",
        instance_id="sample",
        work_dir=work_dir,
        pull_timeout=pull_timeout,
        start_timeout=start_timeout,
        copy_timeout=copy_timeout,
    )
    assert manager.pull_timeout == pull_timeout
    assert manager.start_timeout == start_timeout
    assert manager.copy_timeout == copy_timeout

    recorded: list[tuple[list[str], dict[str, object]]] = []

    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        recorded.append((list(cmd), dict(kwargs)))
        return _ok()

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect),
        patch("swe_runner.run.workspace.docker.install_repo_exclude_rules"),
    ):
        manager.start()

    timeouts_by_subcmd = {cmd[1]: kwargs.get("timeout") for cmd, kwargs in recorded if cmd[1] != "rm"}
    assert timeouts_by_subcmd == {
        "pull": pull_timeout,
        "run": start_timeout,
        "cp": copy_timeout,
    }


@pytest.mark.parametrize("bad_timeout", _INVALID_TIMEOUTS)
def test_pull_docker_image_rejects_invalid_pull_timeout_before_running(bad_timeout: object) -> None:
    with (
        patch("swe_runner.run.workspace.docker.run_command") as mock_run,
        pytest.raises(ValueError, match="pull_timeout"),
    ):
        pull_docker_image("img:latest", pull_timeout=bad_timeout)  # type: ignore[arg-type]

    mock_run.assert_not_called()


@pytest.mark.parametrize("param_name", ["pull_timeout", "create_timeout", "copy_timeout"])
@pytest.mark.parametrize("bad_timeout", _INVALID_TIMEOUTS)
def test_prepare_workspace_rejects_invalid_timeouts_before_side_effects(
    tmp_path: Path,
    param_name: str,
    bad_timeout: object,
) -> None:
    work_dir = tmp_path / "repo"
    work_dir.mkdir()
    marker = work_dir / "keep.txt"
    marker.write_text("unchanged", encoding="utf-8")
    reset = Mock()

    kwargs: dict[str, object] = {
        "instance_id": "sample",
        "work_dir": work_dir,
        "reset_workspace": reset,
        param_name: bad_timeout,
    }
    with (
        patch("swe_runner.run.workspace.docker.run_command") as mock_run,
        pytest.raises(ValueError, match=param_name),
    ):
        prepare_workspace_from_image("img:latest", **kwargs)  # type: ignore[arg-type]

    mock_run.assert_not_called()
    reset.assert_not_called()
    assert marker.read_text(encoding="utf-8") == "unchanged"


@pytest.mark.parametrize("param_name", ["pull_timeout", "start_timeout", "copy_timeout"])
@pytest.mark.parametrize("bad_timeout", _INVALID_TIMEOUTS)
def test_docker_manager_init_rejects_invalid_timeouts(
    tmp_path: Path,
    param_name: str,
    bad_timeout: object,
) -> None:
    kwargs: dict[str, object] = {
        "instance_id": "sample",
        "work_dir": tmp_path / "workdir",
        param_name: bad_timeout,
    }
    with pytest.raises(ValueError, match=param_name):
        DockerManager("img:latest", **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("attr_name", ["pull_timeout", "start_timeout", "copy_timeout"])
@pytest.mark.parametrize("bad_timeout", [0, -5, True, False, float("inf"), float("nan"), None])
def test_docker_manager_start_revalidates_mutated_timeouts_before_side_effects(
    tmp_path: Path,
    attr_name: str,
    bad_timeout: object,
) -> None:
    work_dir = tmp_path / "workdir"
    work_dir.mkdir()
    marker = work_dir / "keep.txt"
    marker.write_text("unchanged", encoding="utf-8")
    manager = DockerManager("img:latest", instance_id="sample", work_dir=work_dir)
    setattr(manager, attr_name, bad_timeout)

    with (
        patch("swe_runner.run.workspace.docker.run_command") as mock_run,
        pytest.raises(ValueError, match=attr_name),
    ):
        manager.start()

    mock_run.assert_not_called()
    assert marker.read_text(encoding="utf-8") == "unchanged"


def test_prepare_workspace_create_timeout_cleans_container_and_work_dir(tmp_path: Path) -> None:
    work_dir = tmp_path / "repo"
    events: list[tuple[str, object]] = []
    rm_calls = 0

    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        nonlocal rm_calls
        if cmd[:2] == ["docker", "rm"]:
            rm_calls += 1
            events.append((f"rm-{rm_calls}", (kwargs.get("timeout"), work_dir.exists())))
            return _ok()
        if cmd[:2] == ["docker", "create"]:
            events.append(("create", kwargs.get("timeout")))
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))  # type: ignore[arg-type]
        if cmd[:2] == ["docker", "cp"]:
            raise AssertionError("docker cp must not run after docker create times out")
        events.append((cmd[1], kwargs.get("timeout")))
        return _ok()

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect),
        patch("swe_runner.run.workspace.docker.install_repo_exclude_rules") as excludes,
        pytest.raises(subprocess.TimeoutExpired) as exc_info,
    ):
        prepare_workspace_from_image(
            "img:latest",
            instance_id="sample",
            work_dir=work_dir,
            create_timeout=35,
        )

    assert exc_info.value.timeout == 35
    assert exc_info.value.cmd[:2] == ["docker", "create"]
    assert events == [
        ("pull", 1200),
        ("rm-1", (30, True)),
        ("create", 35),
        ("rm-2", (30, True)),
    ]
    assert not work_dir.exists()
    excludes.assert_not_called()


def test_prepare_workspace_cp_timeout_cleans_container_and_partial_work_dir(tmp_path: Path) -> None:
    work_dir = tmp_path / "repo"
    events: list[tuple[str, object]] = []
    rm_calls = 0

    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        nonlocal rm_calls
        if cmd[:2] == ["docker", "rm"]:
            rm_calls += 1
            events.append((f"rm-{rm_calls}", (kwargs.get("timeout"), work_dir.exists())))
            return _ok()
        if cmd[:2] == ["docker", "cp"]:
            events.append(("cp", kwargs.get("timeout")))
            (work_dir / "partial.py").write_text("half-written", encoding="utf-8")
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))  # type: ignore[arg-type]
        events.append((cmd[1], kwargs.get("timeout")))
        return _ok()

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect),
        patch("swe_runner.run.workspace.docker.install_repo_exclude_rules") as excludes,
        pytest.raises(subprocess.TimeoutExpired) as exc_info,
    ):
        prepare_workspace_from_image(
            "img:latest",
            instance_id="sample",
            work_dir=work_dir,
            copy_timeout=75,
        )

    assert exc_info.value.timeout == 75
    assert exc_info.value.cmd[:2] == ["docker", "cp"]
    assert events == [
        ("pull", 1200),
        ("rm-1", (30, True)),
        ("create", 120),
        ("cp", 75),
        ("rm-2", (30, True)),
    ]
    assert not work_dir.exists()
    excludes.assert_not_called()


def test_docker_manager_start_run_timeout_cleans_container_and_work_dir(tmp_path: Path) -> None:
    work_dir = tmp_path / "workdir"
    manager = DockerManager(
        image_name="img:latest",
        instance_id="sample",
        work_dir=work_dir,
        start_timeout=40,
    )
    events: list[tuple[str, object]] = []
    rm_calls = 0

    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        nonlocal rm_calls
        if cmd[:2] == ["docker", "rm"]:
            rm_calls += 1
            events.append((f"rm-{rm_calls}", (cmd[-1], kwargs.get("timeout"), work_dir.exists())))
            return _ok()
        if cmd[:2] == ["docker", "run"]:
            events.append(("run", kwargs.get("timeout")))
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))  # type: ignore[arg-type]
        if cmd[:2] == ["docker", "cp"]:
            raise AssertionError("docker cp must not run after docker run times out")
        events.append((cmd[1], kwargs.get("timeout")))
        return _ok()

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect),
        patch("swe_runner.run.workspace.docker.install_repo_exclude_rules") as excludes,
        pytest.raises(subprocess.TimeoutExpired) as exc_info,
    ):
        manager.start()

    assert exc_info.value.timeout == 40
    assert exc_info.value.cmd[:2] == ["docker", "run"]
    assert events == [
        ("pull", 1200),
        ("rm-1", (manager.container_name, 30, False)),
        ("run", 40),
        ("rm-2", (manager.container_name, 30, True)),
    ]
    assert manager.container_id is None
    assert not work_dir.exists()
    excludes.assert_not_called()


def test_docker_manager_start_cp_timeout_cleans_container_and_partial_work_dir(tmp_path: Path) -> None:
    work_dir = tmp_path / "workdir"
    manager = DockerManager(
        image_name="img:latest",
        instance_id="sample",
        work_dir=work_dir,
        copy_timeout=80,
    )
    events: list[tuple[str, object]] = []
    rm_calls = 0

    def _side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        nonlocal rm_calls
        if cmd[:2] == ["docker", "rm"]:
            rm_calls += 1
            events.append((f"rm-{rm_calls}", (cmd[-1], kwargs.get("timeout"), work_dir.exists())))
            return _ok()
        if cmd[:2] == ["docker", "cp"]:
            events.append(("cp", kwargs.get("timeout")))
            (work_dir / "partial.py").write_text("half-written", encoding="utf-8")
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))  # type: ignore[arg-type]
        events.append((cmd[1], kwargs.get("timeout")))
        return _ok()

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_side_effect),
        patch("swe_runner.run.workspace.docker.install_repo_exclude_rules") as excludes,
        pytest.raises(subprocess.TimeoutExpired) as exc_info,
    ):
        manager.start()

    assert exc_info.value.timeout == 80
    assert exc_info.value.cmd[:2] == ["docker", "cp"]
    assert events == [
        ("pull", 1200),
        ("rm-1", (manager.container_name, 30, False)),
        ("run", 120),
        ("cp", 80),
        ("rm-2", (manager.container_name, 30, True)),
    ]
    assert manager.container_id is None
    assert not work_dir.exists()
    excludes.assert_not_called()


def test_workspace_timeout_cleanup_failure_does_not_mask_primary_timeout(tmp_path: Path) -> None:
    prep_dir = tmp_path / "prep"
    prep_rm = 0

    def _prep_side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        nonlocal prep_rm
        if cmd[:2] == ["docker", "rm"]:
            prep_rm += 1
            if prep_rm == 2:
                raise subprocess.TimeoutExpired(cmd, 30)
            return _ok()
        if cmd[:2] == ["docker", "cp"]:
            (prep_dir / "partial.py").write_text("partial", encoding="utf-8")
            raise subprocess.TimeoutExpired(cmd, 55)
        return _ok()

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_prep_side_effect),
        pytest.raises(subprocess.TimeoutExpired) as prep_exc,
    ):
        prepare_workspace_from_image("img:latest", instance_id="sample", work_dir=prep_dir, copy_timeout=55)

    assert prep_exc.value.timeout == 55
    assert prep_rm == 2
    assert not prep_dir.exists()

    start_dir = tmp_path / "start"
    manager = DockerManager("img:latest", instance_id="sample", work_dir=start_dir, start_timeout=25)
    start_rm = 0

    def _start_side_effect(cmd: list[str], **kwargs: object) -> CommandResult:
        nonlocal start_rm
        if cmd[:2] == ["docker", "rm"]:
            start_rm += 1
            if start_rm == 2:
                raise subprocess.TimeoutExpired(cmd, 30)
            return _ok()
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd, 25)
        return _ok()

    with (
        patch("swe_runner.run.workspace.docker.run_command", side_effect=_start_side_effect),
        pytest.raises(subprocess.TimeoutExpired) as start_exc,
    ):
        manager.start()

    assert start_exc.value.timeout == 25
    assert start_rm == 2
    assert manager.container_id is None
    assert not start_dir.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell docker shim")
def test_end_to_end_hung_docker_cp_times_out_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "docker-calls.log"
    docker_shim = bin_dir / "docker"
    docker_shim.write_text(
        f"""#!/bin/sh
printf '%s\\n' "$*" >> "{log_file}"
case "$1" in
  pull|rm|create)
    exit 0
    ;;
  run)
    printf 'fake-cid-99\\n'
    exit 0
    ;;
  cp)
    exec "{sys.executable}" -c "import time; time.sleep(10)"
    ;;
  *)
    exit 0
    ;;
esac
""",
        encoding="utf-8",
    )
    docker_shim.chmod(docker_shim.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    prep_dir = tmp_path / "prep-e2e"
    with pytest.raises(subprocess.TimeoutExpired) as prep_exc:
        prepare_workspace_from_image(
            "img:latest",
            instance_id="e2e-prep",
            work_dir=prep_dir,
            copy_timeout=0.15,
        )

    assert prep_exc.value.timeout == 0.15
    assert not prep_dir.exists()

    start_dir = tmp_path / "start-e2e"
    manager = DockerManager(
        "img:latest",
        instance_id="e2e-start",
        work_dir=start_dir,
        copy_timeout=0.15,
    )
    with pytest.raises(subprocess.TimeoutExpired) as start_exc:
        manager.start()

    assert start_exc.value.timeout == 0.15
    assert manager.container_id is None
    assert not start_dir.exists()

    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert lines.count("rm -f swe-prep-e2e-prep") == 2
    assert lines.count("rm -f swe-e2e-start") == 2
