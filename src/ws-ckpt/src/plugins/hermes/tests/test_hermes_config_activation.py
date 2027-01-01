"""Rejected configuration updates must not redirect hooks, commands or cron."""

import copy
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from types import ModuleType
from typing import Any

import hermes
import pytest
from hermes import checkpoint_manager, cron, tools
from hermes.checkpoint_manager import CheckpointManager, CommandOutput
from hermes.config import HermesPluginConfig


@dataclass
class ConfigHarness:
    manager: CheckpointManager
    old_workspace: str
    new_workspace: str
    stored: dict[str, Any]
    lines: list[str]
    writes: list[list[str]]
    commands: list[list[str]]
    status_calls: list[str]
    init_calls: list[str]
    failure: str = ""

    def load(self) -> dict[str, Any]:
        if self.failure == "load":
            raise OSError("configuration cannot be read")
        return copy.deepcopy(self.stored)

    def save(self, config: dict[str, Any]) -> None:
        if self.failure == "save":
            raise PermissionError("configuration is read-only")
        self.stored.clear()
        self.stored.update(copy.deepcopy(config))

    def write_cron(self, lines: list[str]) -> bool:
        self.writes.append(list(lines))
        self.lines[:] = lines
        return True

    def run_command(self, argv: list[str]) -> tuple[bool, str]:
        self.commands.append(list(argv))
        return True, "checkpoint created"


@pytest.fixture
def config_harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ConfigHarness:
    old_workspace = str(tmp_path / "old-workspace")
    new_workspace = str(tmp_path / "new-workspace")
    config = HermesPluginConfig(old_workspace, False, ["0 * * * *"])
    harness = ConfigHarness(
        manager=CheckpointManager(config),
        old_workspace=old_workspace,
        new_workspace=new_workspace,
        stored={
            "plugins": {
                "ws-ckpt": {
                    "workspace": old_workspace,
                    "autoCheckpoint": False,
                    "cronSchedules": ["0 * * * *"],
                }
            }
        },
        lines=[cron._build_cron_line(old_workspace, "0 * * * *", "/usr/bin/ws-ckpt")],
        writes=[],
        commands=[],
        status_calls=[],
        init_calls=[],
    )
    host_config = ModuleType("hermes_cli.config")
    host_config.is_managed = lambda: harness.failure == "managed"
    host_config.load_config = harness.load
    host_config.save_config = harness.save
    monkeypatch.setitem(sys.modules, "hermes_cli", ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.config", host_config)
    monkeypatch.setattr(checkpoint_manager, "_manager", harness.manager)
    monkeypatch.setattr(cron, "_LOCK_PATH", str(tmp_path / "cron.lock"))
    monkeypatch.setattr(cron, "_read_crontab", lambda: list(harness.lines))
    monkeypatch.setattr(cron, "_write_crontab", harness.write_cron)
    monkeypatch.setattr(cron.shutil, "which", lambda _command: "/usr/bin/ws-ckpt")
    monkeypatch.setattr(tools, "_run_ws_ckpt_cmd", harness.run_command)
    def record_status(workspace: str | None = None) -> CommandOutput:
        harness.status_calls.append(workspace or "")
        return CommandOutput(
            1, "", f"Error [WorkspaceNotFound]: workspace not found: {workspace or ''}"
        )

    def record_init(workspace: str | None = None) -> CommandOutput:
        harness.init_calls.append(workspace or "")
        return CommandOutput(0, "initialized", "")

    monkeypatch.setattr(harness.manager, "status_workspace", record_status)
    monkeypatch.setattr(harness.manager, "init_workspace", record_init)
    return harness


@pytest.mark.parametrize("failure", ["managed", "load", "save"])
@pytest.mark.parametrize("key", ["workspace", "cronSchedules"])
def test_rejected_update_keeps_active_configuration(
    config_harness: ConfigHarness, failure: str, key: str
) -> None:
    harness = config_harness
    harness.failure = failure
    original_config = copy.deepcopy(harness.manager.config)
    original_stored = copy.deepcopy(harness.stored)
    original_lines = list(harness.lines)
    value = harness.new_workspace if key == "workspace" else 'set ["30 * * * *"]'

    result = json.loads(
        tools.handle_ws_ckpt_config({"action": "update", "key": key, "value": value})
    )

    assert result["success"] is False
    assert "Failed to persist config" in result["error"]
    assert harness.manager.config == original_config
    assert harness.stored == original_stored
    assert harness.lines == original_lines
    assert harness.writes == []
    assert harness.status_calls == []
    assert harness.init_calls == []

    # Follow the real hook and command resolution after the rejected update.
    hermes._on_session_start()
    assert cron.CrontabManager.list_installed(harness.old_workspace) == ["0 * * * *"]
    assert cron.CrontabManager.list_installed(harness.new_workspace) == []
    followup = json.loads(tools.handle_ws_ckpt_checkpoint({"id": "followup"}))
    assert followup["success"] is True
    assert harness.commands[0][2:4] == ["-w", harness.old_workspace]


@pytest.mark.parametrize("key", ["workspace", "cronSchedules"])
@pytest.mark.parametrize("cron_failure", [False, True])
def test_saved_update_activates_configuration_and_preserves_cron_warnings(
    config_harness: ConfigHarness, monkeypatch: pytest.MonkeyPatch, key: str, cron_failure: bool
) -> None:
    harness = config_harness
    if cron_failure:
        monkeypatch.setattr(cron, "_write_crontab", lambda _lines: False)
    value = harness.new_workspace if key == "workspace" else 'set ["30 * * * *"]'

    result = json.loads(
        tools.handle_ws_ckpt_config({"action": "update", "key": key, "value": value})
    )

    assert result["success"] is True
    assert ("WARNING" in result["output"]) is cron_failure
    expected_workspace = harness.new_workspace if key == "workspace" else harness.old_workspace
    expected_schedules = ["0 * * * *"] if key == "workspace" else ["30 * * * *"]
    assert harness.manager.config.workspace == expected_workspace
    assert harness.manager.config.cron_schedules == expected_schedules
    assert harness.stored["plugins"]["ws-ckpt"]["workspace"] == expected_workspace
    assert harness.stored["plugins"]["ws-ckpt"]["cronSchedules"] == expected_schedules
    assert harness.status_calls == ([harness.new_workspace] if key == "workspace" else [])
    assert harness.init_calls == ([harness.new_workspace] if key == "workspace" else [])
    followup = json.loads(tools.handle_ws_ckpt_checkpoint({"id": "followup"}))
    assert followup["success"] is True
    assert harness.commands[0][2:4] == ["-w", expected_workspace]
    if not cron_failure:
        assert cron.CrontabManager.list_installed(expected_workspace) == expected_schedules
        if key == "workspace":
            assert cron.CrontabManager.list_installed(harness.old_workspace) == []


def test_view_shows_the_active_workspace_after_switching_from_an_env_default(
    config_harness: ConfigHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = config_harness
    monkeypatch.setenv("WS_CKPT_WORKSPACE", harness.old_workspace)
    update = {"action": "update", "key": "workspace", "value": harness.new_workspace}
    assert json.loads(tools.handle_ws_ckpt_config(update))["success"]

    view = json.loads(tools.handle_ws_ckpt_config({"action": "view"}))
    assert view["success"]
    assert harness.commands[-1][2:4] == ["-w", harness.new_workspace]
    lines = view["output"].splitlines()
    field = next(line for line in lines if line.strip().startswith("workspace:"))
    assert field.split(":", 1)[1].strip() == harness.new_workspace


def test_auto_checkpoint_persistence_failure_keeps_existing_setting(
    config_harness: ConfigHarness,
) -> None:
    harness = config_harness
    harness.manager.set_auto_checkpoint(True)
    harness.stored["plugins"]["ws-ckpt"]["autoCheckpoint"] = True
    harness.failure = "managed"

    result = json.loads(
        tools.handle_ws_ckpt_config({"action": "update", "key": "autoCheckpoint", "value": "false"})
    )

    assert result["success"] is False
    assert harness.manager.config.auto_checkpoint is True
    assert harness.stored["plugins"]["ws-ckpt"]["autoCheckpoint"] is True
    assert harness.writes == []
    assert harness.status_calls == []
    assert harness.init_calls == []


@pytest.mark.parametrize("overlap", ["add", "move", "session_start", "first_load"])
def test_overlapping_updates_keep_active_saved_and_installed_schedules_together(
    config_harness: ConfigHarness, monkeypatch: pytest.MonkeyPatch, overlap: str
) -> None:
    h = config_harness
    paused = Event()
    second_started = Event()
    second_done = Event()

    def update(key: str, value: str) -> None:
        args = {"action": "update", "key": key, "value": value}
        assert json.loads(tools.handle_ws_ckpt_config(args))["success"]

    # Pause a save, a session sync or the first manager initialization.
    # Let an independent update finish if it can enter, then resume the first.
    target: Any = sys.modules["hermes_cli.config"]
    method = "save_config"
    if overlap == "session_start":
        target = cron.CrontabManager
        method = "sync_with_retry"
    elif overlap == "first_load":
        monkeypatch.setattr(checkpoint_manager, "_manager", None)
        monkeypatch.setattr(
            checkpoint_manager, "load_config", lambda: copy.deepcopy(h.manager.config)
        )
        target = CheckpointManager
        method = "__init__"
    original = getattr(target, method)

    def pause_first(*args: Any, **kwargs: Any) -> Any:
        if not paused.is_set():
            paused.set()
            assert second_started.wait(5)
            second_done.wait(0.25)
        return original(*args, **kwargs)

    monkeypatch.setattr(target, method, pause_first)

    def second_update() -> None:
        second_started.set()
        try:
            if overlap == "move":
                update("workspace", h.new_workspace)
            elif overlap == "add":
                update("cronSchedules", "add 30 * * * *")
            else:
                update("cronSchedules", "remove 0 * * * *")
        finally:
            second_done.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        if overlap == "session_start":
            first = pool.submit(hermes._on_session_start)
        elif overlap == "first_load":
            first = pool.submit(checkpoint_manager.get_manager)
        else:
            first = pool.submit(update, "cronSchedules", "add 15 * * * *")
        assert paused.wait(5)
        second = pool.submit(second_update)
        first.result(timeout=5)
        second.result(timeout=5)

    workspace = h.new_workspace if overlap == "move" else h.old_workspace
    schedules = {
        "add": ["0 * * * *", "15 * * * *", "30 * * * *"],
        "move": ["0 * * * *", "15 * * * *"],
        "session_start": [],
        "first_load": [],
    }[overlap]
    stored = h.stored["plugins"]["ws-ckpt"]
    active = checkpoint_manager.get_manager().config
    assert stored["workspace"] == active.workspace == workspace
    assert stored["cronSchedules"] == active.cron_schedules == schedules
    assert h.lines == [
        cron._build_cron_line(workspace, expr, "/usr/bin/ws-ckpt") for expr in schedules
    ]


def test_workspace_init_runs_after_migrate_and_outside_config_lock(
    config_harness: ConfigHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = config_harness
    init_entered = Event()
    release_init = Event()
    seen_lines_at_init: list[str] = []

    def blocking_init(workspace: str | None = None) -> CommandOutput:
        seen_lines_at_init[:] = list(h.lines)
        h.init_calls.append(workspace or "")
        init_entered.set()
        assert release_init.wait(5)
        return CommandOutput(0, "initialized", "")

    monkeypatch.setattr(h.manager, "init_workspace", blocking_init)

    with ThreadPoolExecutor(max_workers=2) as pool:
        ws_future = pool.submit(
            tools.handle_ws_ckpt_config,
            {"action": "update", "key": "workspace", "value": h.new_workspace},
        )
        assert init_entered.wait(5)
        # Crontab migration already completed before init started.
        assert seen_lines_at_init == [
            cron._build_cron_line(h.new_workspace, "0 * * * *", "/usr/bin/ws-ckpt")
        ]
        # Concurrent config update acquires plugin_config_lock without blocking on init.
        concurrent_future = pool.submit(
            tools.handle_ws_ckpt_config,
            {"action": "update", "key": "autoCheckpoint", "value": "false"},
        )
        concurrent_result = json.loads(concurrent_future.result(timeout=2))
        assert concurrent_result["success"] is True
        release_init.set()
        ws_result = json.loads(ws_future.result(timeout=5))
        assert ws_result["success"] is True
        assert h.status_calls == [h.new_workspace]
        assert h.init_calls == [h.new_workspace]
