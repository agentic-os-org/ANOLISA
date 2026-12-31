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

"""Regression tests for disabling per-agent sandbox overrides in trial profiles."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest


def _write_host_config(tmp_path: Path, payload: dict[str, Any]) -> tuple[Path, str]:
    path = tmp_path / ".openclaw" / "openclaw.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload)
    path.write_text(raw, encoding="utf-8")
    return path, raw


def _run_trial_setup(
    runner: Any,
    *,
    profile_name: str,
    model_name: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if model_name is not None:
        kwargs["model_name"] = model_name
    if extra_env is not None:
        kwargs["extra_env"] = extra_env
    agent = runner.OpenClawExternalAgent(**kwargs)
    agent._profile_name = profile_name
    agent._run_openclaw = AsyncMock(return_value=(1, "", "fixture stop"))
    result = asyncio.run(agent._run_agent_loop("task", object()))
    trial_path = Path(result["openclaw_profile_dir"]) / "openclaw.json"
    return json.loads(trial_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "model_name",
    [None, "openai/qwen3.6-plus"],
    ids=["no-model-override", "explicit-model-override"],
)
def test_selected_main_agent_sandbox_override_disabled_while_others_and_host_preserved(
    runner: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model_name: str | None,
) -> None:
    monkeypatch.delenv("OPENCLAW_AGENT_ID", raising=False)
    other_entry = {
        "id": "reviewer",
        "sandbox": {"mode": "all", "backend": "docker", "workspaceRoot": "/keep"},
    }
    host_path, host_raw = _write_host_config(
        tmp_path,
        {
            "agents": {
                "defaults": {"sandbox": {"mode": "all", "backend": "docker"}},
                "list": [
                    {
                        "id": "main",
                        "name": "Main",
                        "workspace": "/host/ws",
                        "sandbox": {
                            "mode": "all",
                            "backend": "docker",
                            "workspaceRoot": "/stale",
                        },
                    },
                    other_entry,
                ],
            }
        },
    )

    trial_cfg = _run_trial_setup(
        runner, profile_name="main-sandbox", model_name=model_name
    )

    assert trial_cfg["agents"]["defaults"]["sandbox"] == {"mode": "off"}
    assert trial_cfg["agents"]["list"] == [
        {
            "id": "main",
            "name": "Main",
            "workspace": "/host/ws",
            "sandbox": {"mode": "off"},
        },
        other_entry,
    ]
    if model_name is not None:
        assert trial_cfg["agents"]["defaults"]["model"] == {"primary": model_name}
        assert model_name in trial_cfg["agents"]["defaults"]["models"]
    assert host_path.read_text(encoding="utf-8") == host_raw


@pytest.mark.parametrize(
    ("source", "env_agent_id", "entry_id"),
    [
        ("extra_env", "CustomAgent", "customagent"),
        ("os_env", " CustomAgent ", " CUSTOMAGENT "),
    ],
    ids=["extra-env-mixed-case", "os-env-padded-uppercase"],
)
def test_case_insensitive_openclaw_agent_id_disables_only_matching_entry(
    runner: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    env_agent_id: str,
    entry_id: str,
) -> None:
    monkeypatch.delenv("OPENCLAW_AGENT_ID", raising=False)
    extra_env: dict[str, str] | None = None
    if source == "extra_env":
        extra_env = {"OPENCLAW_AGENT_ID": env_agent_id}
    else:
        monkeypatch.setenv("OPENCLAW_AGENT_ID", env_agent_id)

    main_entry = {"id": "main", "default": True, "sandbox": {"mode": "all"}}
    other_entry = {"id": "other", "sandbox": {"mode": "all", "backend": "docker"}}
    host_path, host_raw = _write_host_config(
        tmp_path,
        {
            "agents": {
                "list": [
                    main_entry,
                    {
                        "id": entry_id,
                        "sandbox": {
                            "mode": "non-main",
                            "backend": "docker",
                            "workspaceRoot": "/stale/custom",
                        },
                    },
                    other_entry,
                ]
            }
        },
    )

    trial_cfg = _run_trial_setup(
        runner, profile_name=f"case-{source}", extra_env=extra_env
    )

    assert trial_cfg["agents"]["defaults"]["sandbox"] == {"mode": "off"}
    assert trial_cfg["agents"]["list"] == [
        main_entry,
        {"id": entry_id, "sandbox": {"mode": "off"}},
        other_entry,
    ]
    assert host_path.read_text(encoding="utf-8") == host_raw


def test_default_true_fallback_disables_sandbox_when_main_entry_absent(
    runner: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENCLAW_AGENT_ID", raising=False)
    truthy_str_entry = {"id": "not-bool", "default": "true", "sandbox": {"mode": "all"}}
    other_entry = {"id": "reviewer", "sandbox": {"mode": "all"}}
    host_path, host_raw = _write_host_config(
        tmp_path,
        {
            "agents": {
                "list": [
                    {
                        "id": "coder",
                        "default": True,
                        "sandbox": {
                            "mode": "all",
                            "backend": "docker",
                            "workspaceRoot": "/stale/coder",
                        },
                    },
                    truthy_str_entry,
                    other_entry,
                ]
            }
        },
    )

    trial_cfg = _run_trial_setup(runner, profile_name="default-fallback")

    assert trial_cfg["agents"]["defaults"]["sandbox"] == {"mode": "off"}
    assert trial_cfg["agents"]["list"] == [
        {"id": "coder", "default": True, "sandbox": {"mode": "off"}},
        truthy_str_entry,
        other_entry,
    ]
    assert host_path.read_text(encoding="utf-8") == host_raw


def test_explicit_main_precedence_malformed_sandbox_and_minimal_entry_preservation(
    runner: Any,
    tmp_path: Path,
) -> None:
    default_other = {"id": "coder", "default": True, "sandbox": {"mode": "all"}}
    host_path, host_raw = _write_host_config(
        tmp_path,
        {
            "agents": {
                "list": [
                    {"id": "main", "workspace": "/host/ws"},
                    {"id": "MAIN", "sandbox": "docker"},
                    default_other,
                ]
            }
        },
    )

    trial_cfg = _run_trial_setup(runner, profile_name="main-precedence")

    assert trial_cfg["agents"]["defaults"]["sandbox"] == {"mode": "off"}
    assert trial_cfg["agents"]["list"] == [
        {"id": "main", "workspace": "/host/ws"},
        {"id": "MAIN", "sandbox": {"mode": "off"}},
        default_other,
    ]
    assert host_path.read_text(encoding="utf-8") == host_raw


def test_non_dict_entries_and_non_string_ids_in_agents_list_skipped_safely(
    runner: Any,
    tmp_path: Path,
) -> None:
    non_str_id_1 = {"id": None, "sandbox": {"mode": "all"}}
    non_str_id_2 = {"id": 123, "sandbox": {"mode": "all"}}
    host_path, host_raw = _write_host_config(
        tmp_path,
        {
            "agents": {
                "list": [
                    None,
                    "bad-entry",
                    42,
                    ["nested"],
                    non_str_id_1,
                    non_str_id_2,
                    {
                        "id": "main",
                        "sandbox": {"mode": "all", "backend": "docker"},
                    },
                ]
            }
        },
    )

    trial_cfg = _run_trial_setup(runner, profile_name="non-dict-entries")

    assert trial_cfg["agents"]["defaults"]["sandbox"] == {"mode": "off"}
    assert trial_cfg["agents"]["list"] == [
        None,
        "bad-entry",
        42,
        ["nested"],
        non_str_id_1,
        non_str_id_2,
        {"id": "main", "sandbox": {"mode": "off"}},
    ]
    assert host_path.read_text(encoding="utf-8") == host_raw


@pytest.mark.parametrize(
    "bad_list",
    [None, "not-a-list", 42, {"id": "main", "sandbox": {"mode": "all"}}],
    ids=["none", "string", "int", "dict"],
)
def test_non_list_agents_list_does_not_crash(
    runner: Any,
    tmp_path: Path,
    bad_list: Any,
) -> None:
    host_path, host_raw = _write_host_config(
        tmp_path,
        {"agents": {"defaults": {"sandbox": {"mode": "all"}}, "list": bad_list}},
    )

    trial_cfg = _run_trial_setup(runner, profile_name="non-list")

    assert trial_cfg["agents"]["defaults"]["sandbox"] == {"mode": "off"}
    assert trial_cfg["agents"]["list"] == bad_list
    assert host_path.read_text(encoding="utf-8") == host_raw


def test_default_true_fallback_does_not_trigger_for_non_main_agent_id(
    runner: Any,
    tmp_path: Path,
) -> None:
    default_entry = {"id": "coder", "default": True, "sandbox": {"mode": "all"}}
    host_path, host_raw = _write_host_config(
        tmp_path,
        {"agents": {"list": [default_entry]}},
    )

    trial_cfg = _run_trial_setup(
        runner,
        profile_name="non-main-no-fallback",
        extra_env={"OPENCLAW_AGENT_ID": "custom"},
    )

    assert trial_cfg["agents"]["defaults"]["sandbox"] == {"mode": "off"}
    assert trial_cfg["agents"]["list"] == [default_entry]
    assert host_path.read_text(encoding="utf-8") == host_raw
