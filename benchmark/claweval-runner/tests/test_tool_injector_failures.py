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

"""Regression tests for ToolInjector cleanup safety, schema tolerance, and parallel setup."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

from ce_runner.tool_injector import (
    ToolInjectionContext,
    ToolInjector,
    _coerce_max_concurrent,
    _is_safe_claweval_agent_id,
    build_agent_tools,
)


def _install_fake_claw_eval_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub claw_eval modules so setup_parallel_workers tests run offline."""
    claw_eval_mod = types.ModuleType("claw_eval")
    config_mod = types.ModuleType("claw_eval.config")
    models_mod = types.ModuleType("claw_eval.models")
    models_task_mod = types.ModuleType("claw_eval.models.task")
    runner_mod = types.ModuleType("claw_eval.runner")
    sandbox_runner_mod = types.ModuleType("claw_eval.runner.sandbox_runner")

    class _FakeSandboxConfig:
        def __init__(self, image: str = "claw-eval-agent:latest") -> None:
            self.image = image

    class _FakeTaskDefinition:
        def __init__(self, path: str) -> None:
            self.path = path

        @classmethod
        def from_yaml(cls, path: str) -> _FakeTaskDefinition:
            return cls(path)

    class _FakeSandboxRunner:
        def __init__(self, cfg: _FakeSandboxConfig) -> None:
            self.cfg = cfg
            self.stopped: list[object] = []

        def stop_container(self, handle: object) -> None:
            self.stopped.append(handle)

    config_mod.SandboxConfig = _FakeSandboxConfig  # type: ignore[attr-defined]
    models_task_mod.TaskDefinition = _FakeTaskDefinition  # type: ignore[attr-defined]
    sandbox_runner_mod.SandboxRunner = _FakeSandboxRunner  # type: ignore[attr-defined]

    for name, mod in (
        ("claw_eval", claw_eval_mod),
        ("claw_eval.config", config_mod),
        ("claw_eval.models", models_mod),
        ("claw_eval.models.task", models_task_mod),
        ("claw_eval.runner", runner_mod),
        ("claw_eval.runner.sandbox_runner", sandbox_runner_mod),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


def _write_task_yaml(path: Path, task_id: str, tools_block: str = "tools: []\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"task_id: {task_id}\nservices:\n  - name: calendar\n    port: 5001\n{tools_block}",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# Tool name extraction & deduplication
# ---------------------------------------------------------------------------


def test_extract_mock_tool_names_supports_strings_dicts_nulls_and_deduplicates() -> None:
    assert ToolInjector._extract_mock_tool_names({}) == []
    assert ToolInjector._extract_mock_tool_names({"tools": None}) == []
    assert ToolInjector._extract_mock_tool_names({"tools": "invalid"}) == []
    assert ToolInjector._extract_mock_tool_names("not-a-dict") == []  # type: ignore[arg-type]

    task = {
        "tools": [
            "calendar_list_events",
            {"name": "gmail_send"},
            "  calendar_list_events  ",
            {"name": "  gmail_send "},
            {"name": ""},
            {"name": None},
            {"name": 123},
            "",
            "   ",
            None,
            42,
            {"description": "missing name"},
            "notes_search",
        ]
    }
    assert ToolInjector._extract_mock_tool_names(task) == [
        "calendar_list_events",
        "gmail_send",
        "notes_search",
    ]


def test_build_agent_tools_deduplicates_allow_and_deny_entries() -> None:
    result = build_agent_tools(
        allowed=["exec", "srv__a", "srv__b", "srv__a"],
        extra_deny=["read", "other__*", "other__*", "anolisa_memory_search"],
    )
    assert result["allow"] == ["exec", "srv__a", "srv__b"]
    assert len(result["deny"]) == len(set(result["deny"]))
    assert result["deny"].count("read") == 1
    assert result["deny"].count("other__*") == 1


# ---------------------------------------------------------------------------
# Safe agent_id & directory cleanup / symlink guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("agent_id", "expected"),
    [
        ("claweval-t001", True),
        ("ClawEval-T001_email", True),
        ("", False),
        ("   ", False),
        ("claweval-", False),
        ("user-main", False),
        ("../agents", False),
        ("claweval-../escape", False),
        ("claweval-a/b", False),
        ("claweval-a\\b", False),
        ("claweval-bad\x00id", False),
        (" claweval-t001 ", False),
        (None, False),
        (123, False),
    ],
)
def test_is_safe_claweval_agent_id_rejects_traversal_blank_and_non_owned_ids(
    agent_id: object, expected: bool
) -> None:
    assert _is_safe_claweval_agent_id(agent_id) is expected


@pytest.mark.parametrize("bad_agent_id", ["", "   ", "..", "claweval-../escape", "user-main"])
def test_cleanup_never_wipes_agents_root_or_user_agents_for_unsafe_agent_id(
    tmp_path: Path, bad_agent_id: str
) -> None:
    state_dir = tmp_path / "openclaw_state"
    state_dir.mkdir()
    config_path = state_dir / "openclaw.json"
    config_path.write_text(
        json.dumps({"mcp": {"servers": {}}, "agents": {"list": [{"id": "user-main"}]}}),
        encoding="utf-8",
    )
    user_agent_dir = state_dir / "agents" / "user-main"
    user_agent_dir.mkdir(parents=True)
    sentinel = user_agent_dir / "sessions.json"
    sentinel.write_text('{"keep": true}', encoding="utf-8")

    injector = ToolInjector(config_path)
    ctx = ToolInjectionContext(task_id="T001", agent_id=bad_agent_id, config_path=str(config_path))
    injector.cleanup(ctx, skip_dirs=False)

    assert user_agent_dir.is_dir()
    assert sentinel.read_text(encoding="utf-8") == '{"keep": true}'


def test_cleanup_removes_owned_dirs_and_unlinks_symlinks_without_clobbering_referents(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    config_path = state_dir / "openclaw.json"
    config_path.write_text(
        json.dumps(
            {
                "mcp": {"servers": {"ce-mock-t1": {}, "keep-srv": {}}},
                "agents": {"list": [{"id": "claweval-t1"}, {"id": "user-main"}]},
            }
        ),
        encoding="utf-8",
    )

    owned_agent = state_dir / "agents" / "claweval-t1"
    owned_agent.mkdir(parents=True)
    (owned_agent / "state.txt").write_text("temp", encoding="utf-8")

    user_agent = state_dir / "agents" / "user-main"
    user_agent.mkdir(parents=True)
    (user_agent / "keep.txt").write_text("important", encoding="utf-8")

    outside_dir = tmp_path / "outside_important"
    outside_dir.mkdir()
    outside_file = outside_dir / "secret.txt"
    outside_file.write_text("do-not-delete", encoding="utf-8")

    owned_ws = state_dir / "workspace-claweval-t1"
    if os.name == "posix" and hasattr(os, "symlink"):
        owned_ws.symlink_to(outside_dir, target_is_directory=True)
    else:
        owned_ws.mkdir()
        (owned_ws / "temp.txt").write_text("tmp", encoding="utf-8")

    injector = ToolInjector(config_path)
    ctx = ToolInjectionContext(
        task_id="T1",
        agent_id="claweval-t1",
        mcp_name="ce-mock-t1",
        config_path=str(config_path),
    )
    injector.cleanup(ctx, skip_dirs=False)

    assert not owned_agent.exists()
    assert not owned_ws.exists() and not owned_ws.is_symlink()
    assert outside_file.read_text(encoding="utf-8") == "do-not-delete"
    assert (user_agent / "keep.txt").read_text(encoding="utf-8") == "important"

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert list(saved["mcp"]["servers"].keys()) == ["keep-srv"]
    assert [a["id"] for a in saved["agents"]["list"]] == ["user-main"]


def test_cleanup_parallel_sweeps_orphan_agent_dirs_preserves_tools_and_guards_symlinks(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    config_path = state_dir / "openclaw.json"
    config_path.write_text(
        json.dumps(
            {
                "mcp": {"servers": {"ce-mock-a": {}, "ce-sb-a": {}, "claw-eval-old": {}, "custom-mcp": {}}},
                "agents": {"list": [None, {"id": None}, {"id": 99}, {"id": "claweval-a"}, {"id": "user-agent"}]},
                "tools": {"profile": "minimal", "customFlag": True, "deny": ["user-custom-deny"]},
            }
        ),
        encoding="utf-8",
    )

    orphan_agent = state_dir / "agents" / "claweval-orphan"
    orphan_agent.mkdir(parents=True)
    (orphan_agent / "stale.log").write_text("stale", encoding="utf-8")

    orphan_ws = state_dir / "workspace-claweval-orphan"
    orphan_ws.mkdir(parents=True)

    user_agent = state_dir / "agents" / "user-agent"
    user_agent.mkdir(parents=True)

    mcporter_dir = state_dir / "mcporter"
    mcporter_dir.mkdir(parents=True)
    stale_mcporter = mcporter_dir / "claw-eval-old.json"
    stale_mcporter.write_text("{}", encoding="utf-8")
    keep_mcporter = mcporter_dir / "other.json"
    keep_mcporter.write_text("{}", encoding="utf-8")

    outside_target = tmp_path / "external_dir"
    outside_target.mkdir()
    (outside_target / "keep.txt").write_text("safe", encoding="utf-8")
    symlink_orphan = state_dir / "workspace-claweval-link"
    has_symlink = False
    if os.name == "posix" and hasattr(os, "symlink"):
        symlink_orphan.symlink_to(outside_target, target_is_directory=True)
        has_symlink = True

    injector = ToolInjector(config_path)
    injector.cleanup_parallel(
        {"task_slots": {"bad": "not-a-dict", "t1": {"task_id": "T1", "agent_id": ""}}},
        skip_dirs=False,
    )

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert list(saved["mcp"]["servers"].keys()) == ["custom-mcp"]
    assert saved["agents"]["list"] == [None, {"id": None}, {"id": 99}, {"id": "user-agent"}]
    assert saved["tools"] == {
        "profile": "coding",
        "customFlag": True,
        "deny": ["user-custom-deny"],
    }
    assert not orphan_agent.exists()
    assert not orphan_ws.exists()
    assert user_agent.is_dir()
    assert not stale_mcporter.exists()
    assert keep_mcporter.is_file()
    if has_symlink:
        assert not symlink_orphan.exists() and not symlink_orphan.is_symlink()
        assert (outside_target / "keep.txt").read_text(encoding="utf-8") == "safe"


def test_cleanup_parallel_refuses_symlinked_agents_and_mcporter_parent_dirs(tmp_path: Path) -> None:
    if os.name != "posix" or not hasattr(os, "symlink"):
        pytest.skip("POSIX symlinks required")

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    config_path = state_dir / "openclaw.json"
    config_path.write_text(json.dumps({"mcp": {"servers": {}}, "agents": {"list": []}}), encoding="utf-8")

    outside_agents = tmp_path / "outside_agents"
    (outside_agents / "claweval-keep").mkdir(parents=True)
    (state_dir / "agents").symlink_to(outside_agents, target_is_directory=True)

    outside_mcporter = tmp_path / "outside_mcporter"
    outside_mcporter.mkdir()
    outside_json = outside_mcporter / "claw-eval-orphan.json"
    outside_json.write_text("{}", encoding="utf-8")
    (state_dir / "mcporter").symlink_to(outside_mcporter, target_is_directory=True)

    injector = ToolInjector(config_path)
    injector.cleanup_parallel(
        {"task_slots": {"t1": {"task_id": "keep", "agent_id": "claweval-keep"}}},
        skip_dirs=False,
    )

    assert (outside_agents / "claweval-keep").is_dir()
    assert outside_json.is_file()


# ---------------------------------------------------------------------------
# Malformed / null openclaw.json schema, relative task_yaml, CLI failure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "floor", "expected"),
    [
        (8, 4, 8),
        (2, 4, 4),
        (None, 4, 4),
        ("16", 4, 4),
        (True, 4, 4),
        (False, 4, 4),
        (0, 6, 6),
        (-3, 6, 6),
        (10, 6, 10),
    ],
)
def test_coerce_max_concurrent_rejects_null_strings_booleans_and_nonpositive(
    raw: object, floor: int, expected: int
) -> None:
    assert _coerce_max_concurrent(raw, floor=floor) == expected


def test_configure_handles_null_config_sections_relative_task_yaml_and_missing_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "state" / "openclaw.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "mcp": None,
                "agents": {
                    "list": [None, {"id": None}, {"id": 42}, {"id": "claweval-stale"}, {"id": "user-main"}],
                    "defaults": {"maxConcurrent": None},
                },
            }
        ),
        encoding="utf-8",
    )

    task_dir = tmp_path / "tasks" / "t001"
    task_file = _write_task_yaml(
        task_dir / "task.yaml",
        "T001_email",
        "tools:\n  - gmail_list\n  - name: gmail_read\n",
    )

    monkeypatch.chdir(tmp_path)
    rel_task_yaml = os.path.relpath(task_file, tmp_path)
    assert not os.path.isabs(rel_task_yaml)

    injector = ToolInjector(config_path)
    with patch("ce_runner.tool_injector.init_config_defaults"), patch(
        "ce_runner.tool_injector.subprocess.run",
        side_effect=FileNotFoundError("openclaw binary missing"),
    ):
        ctx = injector.configure(rel_task_yaml, port_offset=50, sandbox_url="http://localhost:20050")

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    mock_args = saved["mcp"]["servers"][ctx.mcp_name]["args"]
    sb_args = saved["mcp"]["servers"][ctx.sandbox_mcp_name]["args"]
    assert mock_args[mock_args.index("--task-yaml") + 1] == str(task_file.resolve())
    assert sb_args[sb_args.index("--task-yaml") + 1] == str(task_file.resolve())

    # Preserved malformed/non-claweval entries, removed stale claweval entry, appended new agent.
    ids = [a.get("id") for a in saved["agents"]["list"] if isinstance(a, dict)]
    assert "claweval-stale" not in ids
    assert "user-main" in ids
    assert ctx.agent_id in ids

    new_agent = next(a for a in saved["agents"]["list"] if isinstance(a, dict) and a.get("id") == ctx.agent_id)
    assert f"{ctx.mcp_name}__gmail_list" in new_agent["tools"]["allow"]
    assert f"{ctx.mcp_name}__gmail_read" in new_agent["tools"]["allow"]
    assert saved["agents"]["defaults"]["maxConcurrent"] == 4


def test_configure_survives_cli_timeout_and_null_tools_in_task_yaml(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_text(json.dumps({"mcp": {"servers": {"preexisting": {}}}, "agents": None}), encoding="utf-8")
    task_file = _write_task_yaml(tmp_path / "task.yaml", "T002_null_tools", "tools: null\n")

    injector = ToolInjector(config_path)
    with patch("ce_runner.tool_injector.init_config_defaults"), patch(
        "ce_runner.tool_injector.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["openclaw"], timeout=15),
    ):
        ctx = injector.configure(str(task_file))

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    agent = saved["agents"]["list"][0]
    assert agent["id"] == ctx.agent_id
    assert agent["tools"]["allow"] == ["exec"]
    assert "preexisting__*" in agent["tools"]["deny"]


def test_build_deny_list_tolerates_null_servers_and_non_dict_config(tmp_path: Path) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(json.dumps({"mcp": {"servers": None}}), encoding="utf-8")
    assert ToolInjector(cfg)._build_deny_list({"ce-mock-t1"}) == []

    cfg.write_text("[]", encoding="utf-8")
    assert ToolInjector(cfg)._build_deny_list({"ce-mock-t1"}) == []


# ---------------------------------------------------------------------------
# setup_parallel_workers validation & cross-task isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_parallel", [0, -1, True, False, "4"])
def test_setup_parallel_workers_rejects_invalid_parallel_values(
    tmp_path: Path, bad_parallel: object
) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text("{}", encoding="utf-8")
    injector = ToolInjector(cfg)
    with pytest.raises(ValueError, match="parallel must be a positive integer"):
        injector.setup_parallel_workers([], parallel=bad_parallel)  # type: ignore[arg-type]


def test_setup_parallel_workers_rejects_duplicate_task_ids_without_modifying_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_claw_eval_modules(monkeypatch)
    cfg = tmp_path / "openclaw.json"
    original = json.dumps({"mcp": {"servers": {"keep": {}}}, "agents": {"list": [{"id": "user-main"}]}})
    cfg.write_text(original, encoding="utf-8")

    t1 = _write_task_yaml(tmp_path / "a" / "task.yaml", "T_DUP")
    t2 = _write_task_yaml(tmp_path / "b" / "task.yaml", "T_DUP")

    injector = ToolInjector(cfg)
    with patch("ce_runner.tool_injector.init_config_defaults"):
        with pytest.raises(ValueError, match="Duplicate task_id"):
            injector.setup_parallel_workers([str(t1), str(t2)], parallel=2)

    assert cfg.read_text(encoding="utf-8") == original


def test_setup_parallel_workers_rejects_worker_id_collision_without_writing_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_claw_eval_modules(monkeypatch)
    cfg = tmp_path / "openclaw.json"
    original = json.dumps(
        {"mcp": {"servers": {"keep": {}}}, "agents": {"list": [{"id": "user-main"}]}}
    )
    cfg.write_text(original, encoding="utf-8")

    t1 = _write_task_yaml(tmp_path / "a" / "task.yaml", "T001")
    t2 = _write_task_yaml(tmp_path / "b" / "task.yaml", "t001")

    injector = ToolInjector(cfg)
    with (
        patch("ce_runner.tool_injector.init_config_defaults"),
        pytest.raises(ValueError, match="Duplicate ClawEval worker ID"),
    ):
        injector.setup_parallel_workers([str(t1), str(t2)], parallel=2)

    assert cfg.read_text(encoding="utf-8") == original


def test_setup_parallel_workers_uses_abs_task_yaml_and_handles_null_config_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_claw_eval_modules(monkeypatch)
    cfg = tmp_path / "state" / "openclaw.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        json.dumps(
            {
                "mcp": {"servers": {"external-srv": {"command": "echo"}}},
                "agents": {
                    "list": [None, {"id": None}, {"id": "claweval-old"}, {"id": "keep-user"}],
                    "defaults": {"maxConcurrent": True},
                },
            }
        ),
        encoding="utf-8",
    )

    t1 = _write_task_yaml(tmp_path / "t1" / "task.yaml", "T101", "tools:\n  - cal_list\n")
    t2 = _write_task_yaml(tmp_path / "t2" / "task.yaml", "T102", "tools: null\n")

    monkeypatch.chdir(tmp_path)
    rel1 = os.path.relpath(t1, tmp_path)
    rel2 = os.path.relpath(t2, tmp_path)

    injector = ToolInjector(cfg)
    with patch("ce_runner.tool_injector.init_config_defaults"):
        setup_info = injector.setup_parallel_workers([rel1, rel2], parallel=6)

    saved = json.loads(cfg.read_text(encoding="utf-8"))
    slot1 = setup_info["task_slots"][rel1]
    slot2 = setup_info["task_slots"][rel2]

    sb1_args = saved["mcp"]["servers"][slot1["sandbox_mcp_name"]]["args"]
    sb2_args = saved["mcp"]["servers"][slot2["sandbox_mcp_name"]]["args"]
    assert sb1_args[sb1_args.index("--task-yaml") + 1] == str(t1.resolve())
    assert sb2_args[sb2_args.index("--task-yaml") + 1] == str(t2.resolve())

    assert saved["agents"]["defaults"]["maxConcurrent"] == 6
    agent1 = next(a for a in saved["agents"]["list"] if isinstance(a, dict) and a.get("id") == slot1["agent_id"])
    assert f"{slot1['mock_mcp_name']}__cal_list" in agent1["tools"]["allow"]
    assert f"{slot2['mock_mcp_name']}__*" in agent1["tools"]["deny"]
    assert "external-srv__*" in agent1["tools"]["deny"]


def test_configure_rejects_missing_task_id_and_non_object_openclaw_json(tmp_path: Path) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text("{}", encoding="utf-8")

    missing_id_task = tmp_path / "no_id.yaml"
    missing_id_task.write_text("services: []\ntools: []\n", encoding="utf-8")
    injector = ToolInjector(cfg)
    with pytest.raises(ValueError, match="missing non-empty task_id"):
        injector.configure(str(missing_id_task))

    blank_id_task = tmp_path / "blank_id.yaml"
    blank_id_task.write_text("task_id: '   '\ntools: []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing non-empty task_id"):
        injector.configure(str(blank_id_task))

    cfg.write_text("[1, 2, 3]", encoding="utf-8")
    valid_task = _write_task_yaml(tmp_path / "valid.yaml", "T099")
    with patch("ce_runner.tool_injector.init_config_defaults"), patch(
        "ce_runner.tool_injector.subprocess.run"
    ):
        with pytest.raises(ValueError, match="Expected JSON object"):
            injector.configure(str(valid_task))


def test_configure_creates_config_from_scratch_when_file_is_absent(tmp_path: Path) -> None:
    cfg = tmp_path / "state" / "openclaw.json"
    cfg.parent.mkdir(parents=True)
    task_file = _write_task_yaml(tmp_path / "task.yaml", "T010_fresh", "tools:\n  - name: search\n")

    injector = ToolInjector(cfg)
    with patch("ce_runner.tool_injector.init_config_defaults"), patch(
        "ce_runner.tool_injector.subprocess.run"
    ):
        ctx = injector.configure(str(task_file))

    assert cfg.is_file()
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert ctx.mcp_name in saved["mcp"]["servers"]
    assert saved["agents"]["list"][0]["id"] == ctx.agent_id
    assert f"{ctx.mcp_name}__search" in saved["agents"]["list"][0]["tools"]["allow"]


def test_cleanup_handles_null_sections_non_matching_entries_and_logs_failures(tmp_path: Path) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(
        json.dumps(
            {
                "mcp": None,
                "agents": {
                    "list": [None, {"id": None}, {"id": 7}, {"id": "claweval-t5"}, {"id": "main-agent"}]
                },
            }
        ),
        encoding="utf-8",
    )
    injector = ToolInjector(cfg)
    ctx = ToolInjectionContext(
        task_id="T5",
        agent_id="claweval-t5",
        mcp_name="ce-mock-t5",
        config_path=str(cfg),
    )
    injector.cleanup(ctx, skip_dirs=True)
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["agents"]["list"] == [None, {"id": None}, {"id": 7}, {"id": "main-agent"}]

    # Corrupt JSON logs warning instead of raising out of cleanup.
    cfg.write_text("{corrupt", encoding="utf-8")
    logged: list[str] = []
    with patch("ce_runner.tool_injector.log", side_effect=logged.append):
        injector.cleanup(ctx, skip_dirs=True)
    assert any("[cleanup] failed" in msg for msg in logged)


def test_cleanup_parallel_isolates_container_stop_errors_and_handles_non_dict_setup(tmp_path: Path) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(json.dumps({"mcp": None, "agents": None, "tools": None}), encoding="utf-8")

    stopped_ok: list[str] = []

    class _FailingRunner:
        def stop_container(self, handle: str) -> None:
            raise RuntimeError(f"boom:{handle}")

    class _OkRunner:
        def stop_container(self, handle: str) -> None:
            stopped_ok.append(handle)

    injector = ToolInjector(cfg)
    injector.cleanup_parallel(
        {
            "task_slots": {
                "a": {"task_id": "A", "agent_id": "claweval-a", "sandbox_handle": "h1", "sandbox_runner": _FailingRunner()},
                "b": {"task_id": "B", "agent_id": "claweval-b", "sandbox_handle": "h2", "sandbox_runner": _OkRunner()},
            }
        },
        skip_dirs=True,
    )
    assert stopped_ok == ["h2"]
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["tools"] == {"profile": "coding"}
    assert saved["agents"]["list"] == []

    # Non-dict setup_info is tolerated safely.
    injector.cleanup_parallel(None, skip_dirs=True)  # type: ignore[arg-type]


def test_cleanup_parallel_skip_dirs_retains_directories_but_sweeps_mcporter(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    (state_dir / "agents" / "claweval-a").mkdir(parents=True)
    (state_dir / "agents" / "claweval-orphan").mkdir(parents=True)
    (state_dir / "workspace-claweval-a").mkdir(parents=True)
    (state_dir / "workspace-claweval-orphan").mkdir(parents=True)
    mcporter_dir = state_dir / "mcporter"
    mcporter_dir.mkdir(parents=True)
    orphan_config = mcporter_dir / "claw-eval-orphan.json"
    orphan_config.write_text("{}", encoding="utf-8")
    other_config = mcporter_dir / "keep.json"
    other_config.write_text("{}", encoding="utf-8")
    cfg = state_dir / "openclaw.json"
    cfg.write_text(
        json.dumps(
            {
                "mcp": {"servers": {"claw-eval-a": {"command": "node"}}},
                "agents": {"list": [{"id": "claweval-a"}]},
                "tools": {"profile": "minimal"},
            }
        ),
        encoding="utf-8",
    )

    injector = ToolInjector(cfg)
    injector.cleanup_parallel(
        {"task_slots": {"a": {"task_id": "A", "agent_id": "claweval-a"}}},
        skip_dirs=True,
    )

    assert (state_dir / "agents" / "claweval-a").is_dir()
    assert (state_dir / "agents" / "claweval-orphan").is_dir()
    assert (state_dir / "workspace-claweval-a").is_dir()
    assert (state_dir / "workspace-claweval-orphan").is_dir()
    assert not orphan_config.exists()
    assert other_config.read_text(encoding="utf-8") == "{}"
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["agents"]["list"] == []
    assert saved["mcp"]["servers"] == {}
    assert saved["tools"]["profile"] == "coding"
