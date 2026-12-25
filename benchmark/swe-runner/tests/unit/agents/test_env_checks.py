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

"""Tests for environment pre-flight checks."""

from __future__ import annotations

import os
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import pytest
from pytest_mock import MockerFixture

from swe_runner.agents import (
    AGENT_DESCRIPTOR_REGISTRY,
    AgentDescriptor,
    AgentEnvironmentError,
    register_agent_descriptor,
)
from swe_runner.agents.env_checks import check_agent_binary, check_agent_environment, check_disk_space


class TestCheckAgentBinary:
    def test_descriptor_declares_required_binary(self) -> None:
        register_agent_descriptor(AgentDescriptor(name="binary-test-agent", required_binaries=("binary-test-cli",)))
        try:
            with patch("shutil.which", return_value="/usr/bin/binary-test-cli") as mock_which:
                check_agent_binary("binary-test-agent")

            mock_which.assert_called_once_with("binary-test-cli")
        finally:
            AGENT_DESCRIPTOR_REGISTRY.pop("binary-test-agent", None)

    def test_openclaw_requires_local_cli(self) -> None:
        with patch("shutil.which", return_value="/usr/bin/openclaw") as mock_which:
            check_agent_binary("openclaw")

        mock_which.assert_called_once_with("openclaw")

    def test_openclaw_missing_cli_raises(self) -> None:
        with (
            patch("shutil.which", return_value=None),
            pytest.raises(AgentEnvironmentError, match="Agent binary 'openclaw' not found"),
        ):
            check_agent_binary("openclaw")

    def test_unknown_agent_has_no_binary_check(self) -> None:
        with patch("shutil.which") as mock_which:
            check_agent_binary("unknown-agent-that-does-not-exist")

        mock_which.assert_not_called()


class TestCheckAgentEnvironment:
    """Tests for check_agent_environment function."""

    def test_dispatches_to_descriptor_check(self, mocker: MockerFixture) -> None:
        """Test that check_agent_environment dispatches to descriptor checks."""
        mocker.patch("swe_runner.agents.env_checks.check_docker_available")
        mocker.patch("swe_runner.agents.env_checks.check_disk_space")
        mocker.patch("swe_runner.agents.env_checks.check_agent_binary")

        mock_check = mocker.MagicMock()
        register_agent_descriptor(AgentDescriptor(name="test-agent-dispatch", environment_checks=(mock_check,)))

        try:
            check_agent_environment("test-agent-dispatch", extra_param="value")
            mock_check.assert_called_once_with(extra_param="value")
        finally:
            AGENT_DESCRIPTOR_REGISTRY.pop("test-agent-dispatch", None)

    def test_no_check_for_unknown_agent(self, mocker: MockerFixture) -> None:
        """Test that unknown agent returns silently after universal checks."""
        mocker.patch("swe_runner.agents.env_checks.check_docker_available")
        mocker.patch("swe_runner.agents.env_checks.check_disk_space")
        mocker.patch("swe_runner.agents.env_checks.check_agent_binary")

        check_agent_environment("unknown-agent-that-does-not-exist")

    def test_openclaw_has_no_gateway_specific_check(self, mocker: MockerFixture) -> None:
        """OpenClaw local mode only needs the shared Docker/disk/binary checks."""
        mocker.patch("swe_runner.agents.env_checks.check_docker_available")
        mocker.patch("swe_runner.agents.env_checks.check_disk_space")
        mock_binary = mocker.patch("swe_runner.agents.env_checks.check_agent_binary")

        check_agent_environment("openclaw")

        mock_binary.assert_called_once_with("openclaw")

    def test_propagates_error_from_check(self, mocker: MockerFixture) -> None:
        """Test that errors from check are propagated."""

        def failing_check() -> None:
            raise AgentEnvironmentError("Check failed")

        mocker.patch("swe_runner.agents.env_checks.check_docker_available")
        mocker.patch("swe_runner.agents.env_checks.check_disk_space")
        mocker.patch("swe_runner.agents.env_checks.check_agent_binary")

        register_agent_descriptor(AgentDescriptor(name="failing-agent-test", environment_checks=(failing_check,)))
        try:
            with pytest.raises(AgentEnvironmentError, match="Check failed"):
                check_agent_environment("failing-agent-test")
        finally:
            AGENT_DESCRIPTOR_REGISTRY.pop("failing-agent-test", None)

    def test_forwards_disk_path_without_leaking_to_agent_checks(self, mocker: MockerFixture, tmp_path: Path) -> None:
        """disk_path is passed to check_disk_space and not forwarded to agent-specific checks."""
        mocker.patch("swe_runner.agents.env_checks.check_docker_available")
        mock_disk = mocker.patch("swe_runner.agents.env_checks.check_disk_space")
        mocker.patch("swe_runner.agents.env_checks.check_agent_binary")

        mock_check = mocker.MagicMock()
        register_agent_descriptor(AgentDescriptor(name="disk-path-test-agent", environment_checks=(mock_check,)))
        target = tmp_path / "custom-output" / "run"

        try:
            check_agent_environment("disk-path-test-agent", disk_path=target, extra_param="value")
            mock_disk.assert_called_once_with(path=target)
            mock_check.assert_called_once_with(extra_param="value")
        finally:
            AGENT_DESCRIPTOR_REGISTRY.pop("disk-path-test-agent", None)

    def test_omitted_disk_path_keeps_default_check_disk_space_call(self, mocker: MockerFixture) -> None:
        """Omitting disk_path preserves check_disk_space()'s default invocation."""
        mocker.patch("swe_runner.agents.env_checks.check_docker_available")
        mock_disk = mocker.patch("swe_runner.agents.env_checks.check_disk_space")
        mocker.patch("swe_runner.agents.env_checks.check_agent_binary")

        check_agent_environment("openclaw")

        mock_disk.assert_called_once_with()

    def test_disk_path_probes_nearest_existing_ancestor_of_output_dir(
        self, mocker: MockerFixture, tmp_path: Path
    ) -> None:
        """Passing a not-yet-created output dir probes its existing ancestor instead of root."""
        mocker.patch("swe_runner.agents.env_checks.check_docker_available")
        mocker.patch("swe_runner.agents.env_checks.check_agent_binary")
        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        probed: list[str] = []

        def fake_disk_usage(path: str) -> object:
            probed.append(path)
            return DiskUsage(total=100 * 1024**3, used=95 * 1024**3, free=5 * 1024**3)

        future_output = tmp_path / "not-yet-created" / "run"
        with (
            patch("shutil.disk_usage", side_effect=fake_disk_usage),
            pytest.raises(AgentEnvironmentError, match="Insufficient disk space"),
        ):
            check_agent_environment("openclaw", include_agent_specific=False, disk_path=future_output)

        assert len(probed) == 1
        assert Path(probed[0]).resolve() == tmp_path.resolve()

    def test_disk_resolution_error_reports_disk_path(self, mocker: MockerFixture, tmp_path: Path) -> None:
        mocker.patch("swe_runner.agents.env_checks.check_docker_available")
        mocker.patch("swe_runner.agents.env_checks.check_agent_binary")
        missing = tmp_path / "not-yet-created"

        with (
            patch.object(Path, "resolve", side_effect=RuntimeError("Symlink loop")),
            pytest.raises(AgentEnvironmentError, match="Failed to check disk space for") as error,
        ):
            check_agent_environment("openclaw", include_agent_specific=False, disk_path=missing)

        assert repr(str(missing)) in str(error.value)
        assert "Environment check failed" not in str(error.value)


class TestCheckDiskSpace:
    def test_symlink_loop_resolution_is_wrapped_with_path(self, tmp_path: Path) -> None:
        missing = tmp_path / "not-yet-created"

        with (
            patch.object(Path, "resolve", side_effect=RuntimeError("Symlink loop")),
            pytest.raises(AgentEnvironmentError, match="Failed to check disk space for") as error,
        ):
            check_disk_space(min_gb=1.0, path=missing)

        assert repr(str(missing)) in str(error.value)
        assert isinstance(error.value.__cause__, RuntimeError)

    def test_unresolvable_home_expansion_is_wrapped_with_path(self) -> None:
        with (
            patch.object(Path, "expanduser", side_effect=RuntimeError("Could not determine home directory.")),
            pytest.raises(AgentEnvironmentError, match="Failed to check disk space for") as error,
        ):
            check_disk_space(min_gb=1.0, path="~/missing")

        assert "~/missing" in str(error.value)
        assert isinstance(error.value.__cause__, RuntimeError)

    def test_relative_dot_tilde_probes_working_directory_without_home_expansion(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        home, work = tmp_path / "home", tmp_path / "work"
        home.mkdir()
        work.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.chdir(work)
        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        probed: list[str] = []

        def fake_disk_usage(path: str) -> object:
            probed.append(path)
            return DiskUsage(10**11, 10**10, 9 * 10**10)

        with patch("shutil.disk_usage", side_effect=fake_disk_usage):
            check_disk_space(min_gb=1.0, path="./~/missing")

        assert len(probed) == 1 and Path(probed[0]).resolve() == work.resolve()

    @pytest.mark.parametrize("home_value", ["", "   ", None])
    def test_tilde_path_rejects_blank_or_unavailable_home(
        self, monkeypatch: pytest.MonkeyPatch, home_value: str | None
    ) -> None:
        if home_value is None:
            for key in ("HOME", "USERPROFILE", "HOMEPATH"):
                monkeypatch.delenv(key, raising=False)
            if os.name != "nt":
                monkeypatch.setattr("pwd.getpwuid", lambda _uid: (_ for _ in ()).throw(KeyError("no passwd entry")))
        else:
            monkeypatch.setenv("HOME", home_value)
            monkeypatch.setenv("USERPROFILE", home_value)
            monkeypatch.delenv("HOMEPATH", raising=False)

        with (
            patch("shutil.disk_usage") as mock_disk_usage,
            pytest.raises(AgentEnvironmentError, match="home directory is unavailable"),
        ):
            check_disk_space(min_gb=1.0, path="~/missing")
        mock_disk_usage.assert_not_called()

    def test_literal_leading_space_directory_is_probed_without_trimming(self, tmp_path: Path) -> None:
        spaced = tmp_path / "  spaced dir"
        spaced.mkdir()
        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        probed: list[str] = []

        def fake_disk_usage(path: str) -> object:
            probed.append(path)
            return DiskUsage(10**11, 10**10, 9 * 10**10)

        with patch("shutil.disk_usage", side_effect=fake_disk_usage):
            check_disk_space(min_gb=1.0, path=str(spaced))

        assert probed == [str(spaced)]
