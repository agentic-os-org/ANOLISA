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

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.cli_commands import CommandUsageError, build_run_settings


def test_build_run_settings_maps_cli_values_to_settings(tmp_path: Path) -> None:
    settings = build_run_settings(
        agent="openclaw",
        subset="lite",
        split="test",
        output=tmp_path,
        timeout=120,
        step_limit=10,
        slice_range="0:2",
        filter_regex="django",
        instance_id="a, b",
        workers=2,
        docker_pull_registry="mirror.local",
        use_skill=False,
        skills_dir=tmp_path / "skills",
        tokenless=True,
        per_case_prompt=True,
        prompts_dir=tmp_path / "prompts",
    )

    assert settings.agent.name == "openclaw"
    assert settings.agent.timeout == 120
    assert settings.agent.step_limit == 10
    assert settings.agent.workers == 2
    assert settings.agent.docker_pull_registry == "mirror.local"
    assert settings.agent.skills_dir == tmp_path / "skills"
    assert settings.agent.tokenless is True
    assert settings.agent.per_case_prompt is True
    assert settings.agent.prompts_dir == tmp_path / "prompts"
    assert settings.dataset.subset == "lite"
    assert settings.dataset.split == "test"
    assert settings.dataset.slice_range == "0:2"
    assert settings.dataset.filter_regex == "django"
    assert settings.dataset.instance_ids == ["a", "b"]
    assert settings.output.output_dir == tmp_path / "run"


def test_build_run_settings_rejects_conflicting_prompt_guidance(tmp_path: Path) -> None:
    with pytest.raises(CommandUsageError, match="mutually exclusive"):
        build_run_settings(
            agent="openclaw",
            subset="lite",
            split="test",
            output=tmp_path,
            timeout=120,
            step_limit=0,
            slice_range=None,
            filter_regex=None,
            instance_id=None,
            workers=1,
            docker_pull_registry=None,
            use_skill=True,
            tokenless=False,
            per_case_prompt=True,
        )


def test_build_run_settings_rejects_unsupported_tokenless_agent(tmp_path: Path) -> None:
    with pytest.raises(CommandUsageError, match="not supported"):
        build_run_settings(
            agent="cosh",
            subset="lite",
            split="test",
            output=tmp_path,
            timeout=120,
            step_limit=0,
            slice_range=None,
            filter_regex=None,
            instance_id=None,
            workers=1,
            docker_pull_registry=None,
            use_skill=False,
            tokenless=True,
            per_case_prompt=False,
        )


def test_build_run_settings_rejects_unsupported_headroom_agent(tmp_path: Path) -> None:
    with pytest.raises(CommandUsageError, match="not supported"):
        build_run_settings(
            agent="cosh",
            subset="lite",
            split="test",
            output=tmp_path,
            timeout=120,
            step_limit=0,
            slice_range=None,
            filter_regex=None,
            instance_id=None,
            workers=1,
            docker_pull_registry=None,
            use_skill=False,
            tokenless=False,
            headroom=True,
            per_case_prompt=False,
        )


def test_build_run_settings_rejects_tokenless_combined_with_headroom(tmp_path: Path) -> None:
    with pytest.raises(CommandUsageError, match="mutually exclusive"):
        build_run_settings(
            agent="openclaw",
            subset="lite",
            split="test",
            output=tmp_path,
            timeout=120,
            step_limit=0,
            slice_range=None,
            filter_regex=None,
            instance_id=None,
            workers=1,
            docker_pull_registry=None,
            use_skill=False,
            tokenless=True,
            headroom=True,
            per_case_prompt=False,
        )


def test_build_run_settings_maps_headroom_into_agent_config(tmp_path: Path) -> None:
    settings = build_run_settings(
        agent="openclaw",
        subset="lite",
        split="test",
        output=tmp_path,
        timeout=120,
        step_limit=0,
        slice_range=None,
        filter_regex=None,
        instance_id=None,
        workers=1,
        docker_pull_registry=None,
        use_skill=False,
        tokenless=False,
        headroom=True,
        per_case_prompt=False,
    )

    assert settings.agent.headroom is True
    assert settings.agent.tokenless is False


@pytest.mark.parametrize(
    ("extra_args", "expected_flag", "expected_detail"),
    [
        (["--timeout", "0"], "--timeout", "greater than 0"),
        (["--workers", "0"], "--workers", "greater than or equal to 1"),
        (["--step-limit", "-1"], "--step-limit", "greater than or equal to 0"),
        (["--temperature", "-0.1"], "--temperature", "greater than or equal to 0"),
        (["--temperature", "2.5"], "--temperature", "less than or equal to 2"),
        (["--temperature", "nan"], "--temperature", "finite"),
        (["--temperature", "inf"], "--temperature", "finite"),
    ],
)
def test_run_cli_reports_usage_error_for_out_of_range_options(
    tmp_path: Path,
    extra_args: list[str],
    expected_flag: str,
    expected_detail: str,
) -> None:
    output = tmp_path / "out"
    with (
        patch("swe_runner.cli_commands.setup_logging") as mock_logging,
        patch("swe_runner.cli_commands.RunSession") as mock_session,
    ):
        result = CliRunner().invoke(app, ["run", "--agent", "openclaw", "--output", str(output), *extra_args])

    mock_logging.assert_not_called()
    mock_session.assert_not_called()
    assert not output.exists()
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Error:" in result.output
    assert expected_flag in result.output
    assert expected_detail in result.output


def test_build_run_settings_converts_model_validation_errors(tmp_path: Path) -> None:
    with pytest.raises(CommandUsageError, match="--temperature.*finite"):
        build_run_settings(
            agent="openclaw",
            subset="lite",
            split="test",
            output=tmp_path,
            timeout=1,
            step_limit=0,
            slice_range=None,
            filter_regex=None,
            instance_id=None,
            workers=1,
            docker_pull_registry=None,
            use_skill=False,
            tokenless=False,
            per_case_prompt=False,
            temperature=float("nan"),
        )
