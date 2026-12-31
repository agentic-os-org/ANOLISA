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

"""Regression tests for keeping JSON numbers intact in runtime config updates."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import _common, infra, tool_injector  # noqa: E402
from ce_runner.tool_injector import ToolInjectionContext, ToolInjector  # noqa: E402

SECRET = "sk-fixture-secret"
BACKUPS = (".last-good", ".bak")
UNSAFE_NUMBERS = ["1e400", "1e-400", "0.1234567890123456789", "NaN", "-Infinity"]
SAFE_NUMBERS = ["0.1", "1.10", "1e2", "5e-324", "0.30000000000000004", "9007199254740993"]


def _config(number: str) -> bytes:
    return (
        '{"channels": {"token": "%s", "ratio": %s},'
        ' "mcp": {"servers": {"ce-mock-T001": {}, "user": {}}},'
        ' "agents": {"list": [{"id": "claweval-T001"}, {"id": "keep"}]}}\n' % (SECRET, number)
    ).encode()


class Workspace:
    """An OpenClaw config behind a symlink, with two backups and a task."""

    def __init__(self, root: Path) -> None:
        self.state = root / "state"
        self.state.mkdir()
        self.target = self.state / "actual.json"
        self.config = self.state / "openclaw.json"
        try:
            self.config.symlink_to(self.target.name)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlinks are unavailable: {exc}")
        self.task = root / "task.yaml"
        self.task.write_text("task_id: T001\ntools: []\n", encoding="utf-8")
        self.logs: list[str] = []
        self.commands: list[list[str]] = []

    def fill(self, number: str) -> None:
        self.target.write_bytes(_config(number))
        self.target.chmod(0o640)
        for suffix in BACKUPS:
            backup = Path(f"{self.target}{suffix}")
            backup.write_text('{"earlier": true}\n', encoding="utf-8")
            backup.chmod(0o600)

    def snapshot(self) -> dict[str, tuple]:
        return {
            path.name: (path.is_symlink(), stat.S_IMODE(path.stat().st_mode), path.read_bytes())
            for path in self.state.iterdir()
        }


def _stub_claw_eval(monkeypatch: pytest.MonkeyPatch) -> None:
    """setup_parallel_workers() only builds these objects; it starts no container."""
    for name, attributes in {
        "claw_eval": {},
        "claw_eval.config": {"SandboxConfig": lambda image: SimpleNamespace(image=image)},
        "claw_eval.models": {},
        "claw_eval.models.task": {"TaskDefinition": SimpleNamespace(from_yaml=lambda path: path)},
        "claw_eval.runner": {},
        "claw_eval.runner.sandbox_runner": {"SandboxRunner": lambda config: config},
    }.items():
        module = ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Workspace:
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    space = Workspace(tmp_path)
    monkeypatch.setenv("OPENCLAW_CONFIG", str(space.config))

    def run(command, **_kwargs):
        space.commands.append(command)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    for module in (infra, tool_injector):
        monkeypatch.setattr(module, "log", space.logs.append)
        monkeypatch.setattr(module.subprocess, "run", run)
    _stub_claw_eval(monkeypatch)
    monkeypatch.setattr(tool_injector, "init_config_defaults", lambda _config_path=None: None)
    monkeypatch.setattr(infra, "_check_user_bus", lambda _env: None)
    monkeypatch.setattr(infra, "_gateway_env", lambda *_a, **_kw: {})
    monkeypatch.setattr(infra.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        infra.httpx, "get", lambda *_args, **_kwargs: type("Response", (), {"status_code": 200})
    )
    return space


def _context() -> ToolInjectionContext:
    return ToolInjectionContext(task_id="T001", agent_id="claweval-T001", mcp_name="ce-mock-T001")


# Operation -> whether it raises. Cleanup is best effort and logs instead.
UPDATES = {
    "configure": (True, lambda w: ToolInjector(str(w.config)).configure(str(w.task))),
    "setup_parallel_workers": (
        True,
        lambda w: ToolInjector(str(w.config)).setup_parallel_workers([str(w.task)], 1),
    ),
    "restart_gateway": (True, lambda w: infra.restart_gateway(str(w.config), 18789)),
    "cleanup": (
        False,
        lambda w: ToolInjector(str(w.config)).cleanup(_context(), skip_dirs=True),
    ),
    "cleanup_parallel": (
        False,
        lambda w: ToolInjector(str(w.config)).cleanup_parallel({"task_slots": {}}, skip_dirs=True),
    ),
    "cleanup_config": (
        False,
        lambda w: infra.cleanup_config(config_path=str(w.config), skip_dirs=True),
    ),
}


@pytest.mark.parametrize("number", UNSAFE_NUMBERS)
@pytest.mark.parametrize("operation", UPDATES)
def test_unsafe_number_keeps_config_and_backups(
    workspace: Workspace, operation: str, number: str
) -> None:
    raises, update = UPDATES[operation]
    workspace.fill(number)
    before = workspace.snapshot()

    if raises:
        with pytest.raises(ValueError, match="cannot update OpenClaw config") as caught:
            update(workspace)
        output = str(caught.value)
    else:
        update(workspace)
        output = "\n".join(workspace.logs)
        assert "cannot update OpenClaw config" in output

    assert workspace.snapshot() == before
    assert workspace.commands == []
    assert SECRET not in output
    if number[0].isdigit():
        assert number not in output


@pytest.mark.parametrize("operation", UPDATES)
def test_ordinary_numbers_survive_every_update(workspace: Workspace, operation: str) -> None:
    for number in SAFE_NUMBERS:
        workspace.fill(number)

        UPDATES[operation][1](workspace)

        published = workspace.target.read_bytes()
        saved = json.loads(published, parse_float=Decimal, parse_int=Decimal)
        assert saved["channels"] == {"token": SECRET, "ratio": Decimal(number)}
        assert "user" in saved["mcp"]["servers"]
        assert "keep" in [agent["id"] for agent in saved["agents"]["list"]]
        assert workspace.config.is_symlink()
        for suffix in BACKUPS:
            assert Path(f"{workspace.target}{suffix}").read_bytes() == published
        if os.name == "posix":
            assert stat.S_IMODE(workspace.target.stat().st_mode) == 0o640
        assert not list(workspace.state.glob("*.tmp")) + list(workspace.state.glob(".*.tmp"))


def test_restart_without_rewrite_ignores_number_precision(workspace: Workspace) -> None:
    workspace.fill("0.5")
    content = b'{"gateway": {"mode": "local"}, "ratio": 0.1234567890123456789}\n'
    workspace.target.write_bytes(content)
    before = workspace.snapshot()

    assert infra.restart_gateway(str(workspace.config), 18789) is True

    assert workspace.commands == [["openclaw", "gateway", "restart"]]
    assert workspace.snapshot() == before


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_writer_refuses_non_finite_values(workspace: Workspace, value: float) -> None:
    workspace.fill("0.5")
    before = workspace.snapshot()

    with pytest.raises(ValueError):
        _common.atomic_write_config(workspace.config, {"ratio": value})

    assert workspace.snapshot() == before


def test_missing_config_cleanup_stays_silent(workspace: Workspace) -> None:
    infra.cleanup_config(config_path=str(workspace.state / "absent.json"), skip_dirs=True)

    assert workspace.logs == []


def test_malformed_config_cleanup_is_logged_and_untouched(workspace: Workspace) -> None:
    workspace.fill("0.5")
    workspace.target.write_bytes(b"{broken")
    before = workspace.snapshot()

    infra.cleanup_config(config_path=str(workspace.config), skip_dirs=True)

    assert workspace.snapshot() == before
    assert len(workspace.logs) == 1
