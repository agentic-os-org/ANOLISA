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

"""Regression tests for malformed configs, symlink cleanup, and whitespace --config."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "check_openclaw_env.py"


@pytest.fixture(scope="module")
def env_mod():
    spec = importlib.util.spec_from_file_location(
        "check_openclaw_env_malformed", SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_openclaw_env_malformed"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(
    "raw_json",
    [
        '{"agents": null}',
        '{"agents": {"list": null}}',
        '{"mcp": null}',
        '{"mcp": {"servers": null}}',
        '{"tools": null}',
        '{"agents": "oops", "mcp": [], "tools": 42}',
    ],
)
def test_check_and_fix_tolerate_null_and_wrong_typed_sections(
    env_mod, tmp_path: Path, raw_json: str
) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(raw_json, encoding="utf-8")

    assert env_mod.check_config(cfg) == []
    assert env_mod._fix_agents(json.loads(raw_json)) == []
    assert env_mod._fix_mcp_servers(json.loads(raw_json)) == []
    assert env_mod._fix_tools(json.loads(raw_json)) == []


@pytest.mark.parametrize("raw_json", ["{broken", "[]", '"hello"'])
def test_malformed_or_non_object_config_reports_issue_and_fix_fails_closed(
    env_mod, tmp_path: Path, raw_json: str
) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(raw_json, encoding="utf-8")

    issues = env_mod.check_config(cfg)
    assert len(issues) == 1
    assert "invalid openclaw config" in issues[0]

    with (
        patch.object(env_mod, "_fix_processes", return_value=[]),
        patch.object(env_mod, "_fix_docker_containers", return_value=[]),
        patch.object(env_mod, "check_processes", return_value=[]),
        patch.object(env_mod, "check_docker_containers", return_value=[]),
    ):
        assert env_mod.fix_env(cfg) is False
    assert cfg.read_text(encoding="utf-8") == raw_json


def test_fix_filesystem_removes_symlink_and_file_artifacts_without_touching_unrelated(
    env_mod, tmp_path: Path
) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text('{"agents": {"list": []}}', encoding="utf-8")
    ws_target = tmp_path / "external-keep"
    ws_target.mkdir()
    keep_file = ws_target / "data.txt"
    keep_file.write_text("keep", encoding="utf-8")

    ws_link = tmp_path / "workspace-claweval-t1"
    ws_link.symlink_to(ws_target)
    ws_file = tmp_path / "workspace-claweval-t2"
    ws_file.write_text("stray", encoding="utf-8")

    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    agent_link = agents_dir / "claweval-t1"
    agent_link.symlink_to(ws_target)
    agent_dir = agents_dir / "claweval-t2"
    agent_dir.mkdir()
    unrelated_ws = tmp_path / "workspace-user-main"
    unrelated_ws.mkdir()

    removed = env_mod._fix_filesystem(cfg)

    assert len(removed) == 4
    assert not ws_link.exists() and not ws_link.is_symlink()
    assert not ws_file.exists()
    assert not agent_link.exists() and not agent_link.is_symlink()
    assert not agent_dir.exists()
    assert keep_file.read_text(encoding="utf-8") == "keep"
    assert unrelated_ws.is_dir()
    assert env_mod.check_filesystem(cfg) == []


def test_resolve_openclaw_config_path_ignores_whitespace_argument(
    env_mod, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fallback = tmp_path / "from-env.json"
    monkeypatch.setenv("OPENCLAW_CONFIG", str(fallback))

    assert env_mod.resolve_openclaw_config_path("   ") == fallback
    assert env_mod.resolve_openclaw_config_path("\t\n") == fallback


def test_check_config_still_detects_claweval_entries_when_sibling_sections_null(
    env_mod, tmp_path: Path
) -> None:
    """Counterexample/compat: null mcp/tools must not mask real claweval agents."""
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(
        '{"agents": {"list": [{"id": "claweval-t9"}, {"id": "main"}]},'
        ' "mcp": null, "tools": null}',
        encoding="utf-8",
    )

    issues = env_mod.check_config(cfg)
    assert issues == ["claweval agents in config: ['claweval-t9']"]
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert env_mod._fix_agents(data) == ["claweval-t9"]
    assert data["agents"]["list"] == [{"id": "main"}]
