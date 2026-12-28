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

"""Regression tests for OpenClawAdapter Headroom probe isolation, model ID, and cleanup safety."""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from swe_runner.agents.openclaw.adapter import (
    OpenClawAdapter,
    _agent_id_from_model,
    clean_openclaw_workspace_root,
)
from swe_runner.common.models import AgentConfig, OutputConfig, Settings, SWEInstance


def _prepared_headroom_run(tmp_path: Path, *, config_path: str | None) -> MagicMock:
    prepared = MagicMock()
    prepared.prompt = "fix the bug"
    prepared.timeout = 600
    prepared.max_turns = 50
    prepared.instance.instance_id = "case-1"
    prepared.settings.output.output_dir = tmp_path / "run"
    prepared.settings.agent.workers = 1
    metadata: dict[str, str] = {
        "agent_id": "case-1",
        "session_id": "case-1-session",
        "openclaw_profile": "swebench-case-1",
        "openclaw_headroom_requested": "true",
    }
    if config_path is not None:
        metadata["openclaw_config_path"] = config_path
    prepared.metadata = metadata
    return prepared


def _configure_success_client(mock_client_cls: MagicMock) -> MagicMock:
    mock_client: MagicMock = mock_client_cls.return_value
    mock_client.run_prompt.return_value.returncode = 0
    mock_client.run_prompt.return_value.raw_output = "done"
    mock_client.run_prompt.return_value.duration_seconds = 1.5
    mock_client.run_prompt.return_value.error = None
    return mock_client


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("", "swebench"),
        ("   ", "swebench"),
        ("openclaw", "swebench"),
        ("  openclaw  ", "swebench"),
        ("/", "swebench"),
        ("   /   ", "swebench"),
        ("provider/", "swebench"),
        ("provider/   ", "swebench"),
        ("provider/openclaw", "openclaw"),
        ("  my-agent  ", "my-agent"),
        ("provider/claude-sonnet", "claude-sonnet"),
        ("provider/ my-model ", "my-model"),
    ],
)
def test_agent_id_from_model_normalizes_blank_and_trailing_slash(model: str, expected: str) -> None:
    assert _agent_id_from_model(model) == expected
    assert OpenClawAdapter(model=model).agent_id == expected


def test_clean_openclaw_workspace_root_handles_dir_file_missing_and_symlink(tmp_path: Path) -> None:
    clean_openclaw_workspace_root(tmp_path / "absent")

    nested_dir = tmp_path / "ws-dir"
    (nested_dir / "repo").mkdir(parents=True)
    (nested_dir / "repo" / "a.txt").write_text("x", encoding="utf-8")
    clean_openclaw_workspace_root(nested_dir)
    assert not nested_dir.exists()

    stray_file = tmp_path / "ws-file"
    stray_file.write_text("stray", encoding="utf-8")
    clean_openclaw_workspace_root(stray_file)
    assert not stray_file.exists()

    real_target = tmp_path / "real-target"
    real_target.mkdir()
    sentinel = real_target / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    link = tmp_path / "ws-link"
    broken_link = tmp_path / "ws-broken"
    try:
        link.symlink_to(real_target, target_is_directory=True)
        broken_link.symlink_to(tmp_path / "missing-target", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")

    clean_openclaw_workspace_root(link)
    assert not link.is_symlink()
    assert sentinel.read_text(encoding="utf-8") == "keep"

    clean_openclaw_workspace_root(broken_link)
    assert not broken_link.is_symlink()


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS directory junctions are Windows-only")
def test_clean_openclaw_workspace_root_unlinks_windows_junction_without_deleting_target(tmp_path: Path) -> None:
    real_target = tmp_path / "junction-target"
    real_target.mkdir()
    sentinel = real_target / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")

    junction = tmp_path / "ws-junction"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(real_target)], check=True, capture_output=True)
    assert junction.is_junction()

    clean_openclaw_workspace_root(junction)

    assert not junction.is_junction()
    assert not junction.exists()
    assert sentinel.read_text(encoding="utf-8") == "keep"


def test_prepare_rollback_does_not_remove_unowned_workspace_paths(tmp_path: Path) -> None:
    instance = SWEInstance(
        instance_id="case-rollback",
        repo="django/django",
        version="1",
        base_commit="abc123",
        problem_statement="Fix it",
        patch="",
        test_patch="",
    )
    settings = Settings(
        agent=AgentConfig(name="openclaw", timeout=60, step_limit=10, workers=1),
        output=OutputConfig(output_dir=tmp_path / "run"),
    )

    stray_file_root = tmp_path / "stray-file-root"
    stray_file_root.write_text("stray", encoding="utf-8")
    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=stray_file_root),
        patch(
            "swe_runner.agents.openclaw.adapter.prepare_workspace_from_image",
            return_value=stray_file_root / "repo",
        ),
        patch("swe_runner.agents.openclaw.adapter.get_git_revision", side_effect=RuntimeError("rev failed")),
        pytest.raises(RuntimeError, match="rev failed"),
    ):
        OpenClawAdapter().prepare(instance, settings)

    assert stray_file_root.read_text(encoding="utf-8") == "stray"
    assert not list(tmp_path.glob("stray-file-root-*"))

    real_target = tmp_path / "real-target-rollback"
    real_target.mkdir()
    sentinel = real_target / "keep.txt"
    sentinel.write_text("preserve", encoding="utf-8")
    link_root = tmp_path / "link-root"
    try:
        link_root.symlink_to(real_target, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")

    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=link_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", return_value=link_root / "repo"),
        patch("swe_runner.agents.openclaw.adapter.get_git_revision", side_effect=RuntimeError("rev failed")),
        pytest.raises(RuntimeError, match="rev failed"),
    ):
        OpenClawAdapter().prepare(instance, settings)

    assert link_root.is_symlink()
    assert not list(tmp_path.glob("link-root-*"))
    assert sentinel.read_text(encoding="utf-8") == "preserve"


@pytest.mark.parametrize("bad_profile", [None, "", "   "])
def test_run_rejects_missing_or_blank_openclaw_profile(tmp_path: Path, bad_profile: str | None) -> None:
    prepared = _prepared_headroom_run(tmp_path, config_path=None)
    if bad_profile is None:
        prepared.metadata.pop("openclaw_profile", None)
    else:
        prepared.metadata["openclaw_profile"] = bad_profile

    with pytest.raises(RuntimeError, match="missing openclaw_profile"):
        OpenClawAdapter().run(prepared)


def test_run_skips_headroom_probe_when_headroom_not_requested(tmp_path: Path) -> None:
    agent = OpenClawAdapter()
    config_file = tmp_path / "openclaw.json"
    config_file.write_text("{}", encoding="utf-8")
    prepared = _prepared_headroom_run(tmp_path, config_path=str(config_file))
    prepared.metadata["openclaw_headroom_requested"] = "false"

    with (
        patch("swe_runner.agents.openclaw.adapter.OpenClawClient") as mock_client_cls,
        patch("swe_runner.agents.openclaw.adapter.resolve_proxy_url") as mock_resolve,
        patch("swe_runner.agents.openclaw.adapter.fetch_proxy_counters") as mock_fetch,
        patch("swe_runner.agents.openclaw.adapter.write_headroom_evidence") as mock_evidence,
    ):
        mock_client = _configure_success_client(mock_client_cls)
        result = agent.run(prepared)

    assert result.success is True
    mock_client.run_prompt.assert_called_once()
    mock_resolve.assert_not_called()
    mock_fetch.assert_not_called()
    mock_evidence.assert_not_called()


@pytest.mark.parametrize("bad_config_path", [None, "", "   ", "bad\x00config.json"])
def test_run_skips_headroom_before_probe_for_missing_blank_or_nul_config_path(
    tmp_path: Path,
    bad_config_path: str | None,
) -> None:
    agent = OpenClawAdapter()
    prepared = _prepared_headroom_run(tmp_path, config_path=bad_config_path)

    with (
        patch("swe_runner.agents.openclaw.adapter.OpenClawClient") as mock_client_cls,
        patch("swe_runner.agents.openclaw.adapter.resolve_proxy_url") as mock_resolve,
        patch("swe_runner.agents.openclaw.adapter.fetch_proxy_counters") as mock_fetch,
        patch(
            "swe_runner.agents.openclaw.adapter.write_headroom_evidence",
            return_value={"openclaw_headroom_evidence_strong": "false"},
        ) as mock_evidence,
    ):
        mock_client = _configure_success_client(mock_client_cls)
        result = agent.run(prepared)

    assert result.success is True
    mock_client.run_prompt.assert_called_once()
    mock_resolve.assert_not_called()
    mock_fetch.assert_not_called()
    delta = mock_evidence.call_args.kwargs["proxy_delta"]
    assert delta["before"] is None
    assert delta["after"] is None
    assert delta["traffic_observed"] is False


def test_run_skips_counter_fetch_when_resolve_proxy_url_returns_none(tmp_path: Path) -> None:
    agent = OpenClawAdapter()
    config_file = tmp_path / "openclaw.json"
    config_file.write_text("{}", encoding="utf-8")
    prepared = _prepared_headroom_run(tmp_path, config_path=str(config_file))

    with (
        patch("swe_runner.agents.openclaw.adapter.OpenClawClient") as mock_client_cls,
        patch("swe_runner.agents.openclaw.adapter.resolve_proxy_url", return_value=None) as mock_resolve,
        patch("swe_runner.agents.openclaw.adapter.fetch_proxy_counters") as mock_fetch,
        patch(
            "swe_runner.agents.openclaw.adapter.write_headroom_evidence",
            return_value={"openclaw_headroom_evidence_strong": "false"},
        ) as mock_evidence,
    ):
        mock_client = _configure_success_client(mock_client_cls)
        result = agent.run(prepared)

    assert result.success is True
    mock_client.run_prompt.assert_called_once()
    mock_resolve.assert_called_once_with(config_file)
    mock_fetch.assert_not_called()
    delta = mock_evidence.call_args.kwargs["proxy_delta"]
    assert delta["before"] is None
    assert delta["after"] is None
    assert delta["traffic_observed"] is False


def test_run_isolates_headroom_resolve_proxy_url_exception(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    agent = OpenClawAdapter()
    config_file = tmp_path / "openclaw.json"
    config_file.write_text("{}", encoding="utf-8")
    prepared = _prepared_headroom_run(tmp_path, config_path=str(config_file))

    with (
        caplog.at_level(logging.ERROR, logger="swe_runner.agents.openclaw.adapter"),
        patch("swe_runner.agents.openclaw.adapter.OpenClawClient") as mock_client_cls,
        patch("swe_runner.agents.openclaw.adapter.resolve_proxy_url", side_effect=ValueError("Invalid IPv6 URL")),
        patch("swe_runner.agents.openclaw.adapter.fetch_proxy_counters") as mock_fetch,
        patch(
            "swe_runner.agents.openclaw.adapter.write_headroom_evidence",
            return_value={"openclaw_headroom_evidence_strong": "false"},
        ) as mock_evidence,
    ):
        mock_client = _configure_success_client(mock_client_cls)
        result = agent.run(prepared)

    assert result.success is True
    mock_client.run_prompt.assert_called_once()
    mock_fetch.assert_not_called()
    delta = mock_evidence.call_args.kwargs["proxy_delta"]
    assert delta["before"] is None
    assert delta["after"] is None
    assert delta["traffic_observed"] is False
    assert "OPENCLAW_HEADROOM_BEFORE_PROBE_FAILED instance=case-1" in caplog.text


def test_run_isolates_headroom_before_counter_fetch_exception(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    agent = OpenClawAdapter()
    config_file = tmp_path / "openclaw.json"
    config_file.write_text("{}", encoding="utf-8")
    prepared = _prepared_headroom_run(tmp_path, config_path=str(config_file))

    with (
        caplog.at_level(logging.ERROR, logger="swe_runner.agents.openclaw.adapter"),
        patch("swe_runner.agents.openclaw.adapter.OpenClawClient") as mock_client_cls,
        patch("swe_runner.agents.openclaw.adapter.resolve_proxy_url", return_value="http://127.0.0.1:8787"),
        patch(
            "swe_runner.agents.openclaw.adapter.fetch_proxy_counters",
            side_effect=RuntimeError("proxy stats exploded"),
        ) as mock_fetch,
        patch(
            "swe_runner.agents.openclaw.adapter.write_headroom_evidence",
            return_value={"openclaw_headroom_evidence_strong": "false"},
        ) as mock_evidence,
    ):
        mock_client = _configure_success_client(mock_client_cls)
        result = agent.run(prepared)

    assert result.success is True
    mock_client.run_prompt.assert_called_once()
    # After the pre-run probe fails, headroom_proxy_url is cleared so post-run skips fetching too.
    mock_fetch.assert_called_once_with("http://127.0.0.1:8787")
    delta = mock_evidence.call_args.kwargs["proxy_delta"]
    assert delta["before"] is None
    assert delta["after"] is None
    assert delta["traffic_observed"] is False
    assert "OPENCLAW_HEADROOM_BEFORE_PROBE_FAILED instance=case-1" in caplog.text


def test_run_passes_before_and_after_headroom_counters_when_healthy(tmp_path: Path) -> None:
    agent = OpenClawAdapter()
    config_file = tmp_path / "openclaw.json"
    config_file.write_text("{}", encoding="utf-8")
    prepared = _prepared_headroom_run(tmp_path, config_path=str(config_file))

    before = {
        "reachable": True,
        "requests_total": 1,
        "requests_compressed": 0,
        "tokens_removed": 0,
        "tokens_before": 0,
    }
    after = {
        "reachable": True,
        "requests_total": 3,
        "requests_compressed": 2,
        "tokens_removed": 500,
        "tokens_before": 2000,
    }

    with (
        patch("swe_runner.agents.openclaw.adapter.OpenClawClient") as mock_client_cls,
        patch("swe_runner.agents.openclaw.adapter.resolve_proxy_url", return_value="http://127.0.0.1:8787") as mock_res,
        patch("swe_runner.agents.openclaw.adapter.fetch_proxy_counters", side_effect=[before, after]) as mock_fetch,
        patch(
            "swe_runner.agents.openclaw.adapter.write_headroom_evidence",
            return_value={"openclaw_headroom_evidence_strong": "true"},
        ) as mock_evidence,
    ):
        _configure_success_client(mock_client_cls)
        result = agent.run(prepared)

    assert result.success is True
    assert result.metadata["openclaw_headroom_evidence_strong"] == "true"
    mock_res.assert_called_once_with(config_file)
    assert mock_fetch.call_count == 2
    delta = mock_evidence.call_args.kwargs["proxy_delta"]
    assert delta["requests_total"] == 2
    assert delta["requests_compressed"] == 2
    assert delta["tokens_removed"] == 500
    assert delta["traffic_observed"] is True
    assert delta["compression_observed"] is True
