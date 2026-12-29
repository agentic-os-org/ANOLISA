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

"""Regression tests for refusing to rewrite OpenClaw configs with repeated keys."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import _common, infra, tool_injector  # noqa: E402
from ce_runner.tool_injector import ToolInjectionContext, ToolInjector  # noqa: E402

SCRIPTS = REPO_ROOT / "scripts"
CONFIGURE_SCRIPT = SCRIPTS / "configure_openclaw.py"
BACKUPS = (".last-good", ".bak")
SECRET = "sk-fixture-secret"
KEY = "fixtureKey"
REASON = "it contains an object with a repeated key"

ARTIFACTS = (
    '"mcp": {"servers": {"ce-mock-T001": {}, "user": {}}}, '
    '"agents": {"list": [{"id": "claweval-T001"}, {"id": "keep"}]}'
)
DUPLICATES = {
    "top-level": f'"{KEY}": {{"token": "{SECRET}"}}, "{KEY}": {{"other": 2}}, {ARTIFACTS}',
    "nested": f'"app": {{"inner": {{"{KEY}": "{SECRET}", "{KEY}": 2}}}}, {ARTIFACTS}',
    "in-array": f'"app": [1, [{{"{KEY}": "{SECRET}", "x": 0, "{KEY}": 2}}]], {ARTIFACTS}',
    "escaped": f'"app": {{"{KEY}": "{SECRET}", "fixture\\u004bey": 2}}, {ARTIFACTS}',
    "same-value": f'"app": {{"{KEY}": "{SECRET}", "{KEY}": "{SECRET}"}}, {ARTIFACTS}',
    # The dropped section is the one that holds a user setting.
    "real-section": f'"agents": {{"defaults": {{"params": {{"topP": 0.75}}}}}}, {ARTIFACTS}',
}
# Equal names in different objects, or names that only look alike, are fine.
DISTINCT = (
    f'"app": {{"{KEY}": 1, "nested": {{"{KEY}": 2}}, "list": [{{"{KEY}": 3}}, {{"{KEY}": 4}}]}}, '
    f'"{KEY}": 5, "{KEY.lower()}": 6, "caf\\u00e9": 7, "cafe\\u0301": 8, {ARTIFACTS}'
)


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

    def fill(self, body: str) -> None:
        self.target.write_text("{" + body + "}\n", encoding="utf-8")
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


def _assert_private(output: str) -> None:
    for text in (SECRET, KEY, "topP"):
        assert text not in output


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Workspace:
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.delenv("CE_RESERVE_TOKENS", raising=False)
    space = Workspace(tmp_path)
    monkeypatch.setenv("OPENCLAW_CONFIG", str(space.config))
    return space


# ── ce-runner ────────────────────────────────────────────────────────────────


@pytest.fixture
def runner(workspace: Workspace, monkeypatch: pytest.MonkeyPatch) -> Workspace:
    """Replace the OpenClaw CLI, the gateway and claw-eval with stubs."""

    def run(command, **_kwargs):
        workspace.commands.append(command)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    for module in (infra, tool_injector):
        monkeypatch.setattr(module, "log", workspace.logs.append)
        monkeypatch.setattr(module, "subprocess", SimpleNamespace(
            run=run, SubprocessError=subprocess.SubprocessError))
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
    monkeypatch.setattr(tool_injector, "init_config_defaults", lambda _config_path=None: None)
    monkeypatch.setattr(infra, "_check_user_bus", lambda _env: None)
    monkeypatch.setattr(infra, "_gateway_env", lambda *_a, **_kw: {})
    monkeypatch.setattr(infra.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        infra.httpx, "get", lambda *_args, **_kwargs: SimpleNamespace(status_code=200)
    )
    return workspace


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


@pytest.mark.parametrize("body", DUPLICATES.values(), ids=DUPLICATES)
@pytest.mark.parametrize("operation", UPDATES)
def test_runtime_update_refuses_repeated_keys(
    runner: Workspace, operation: str, body: str
) -> None:
    raises, update = UPDATES[operation]
    runner.fill(body)
    before = runner.snapshot()

    if raises:
        with pytest.raises(ValueError, match="cannot update OpenClaw config") as caught:
            update(runner)
        output = str(caught.value)
    else:
        update(runner)
        output = "\n".join(runner.logs)
        assert "cannot update OpenClaw config" in output

    assert REASON in output
    _assert_private(output)
    assert runner.snapshot() == before
    assert runner.commands == []


@pytest.mark.parametrize("operation", UPDATES)
def test_runtime_update_accepts_equal_names_in_different_objects(
    runner: Workspace, operation: str
) -> None:
    runner.fill(DISTINCT)
    original = json.loads(runner.target.read_bytes())

    UPDATES[operation][1](runner)

    published = runner.target.read_bytes()
    saved = json.loads(published)
    for name in ("app", KEY, KEY.lower(), "caf\u00e9", "cafe\u0301"):
        assert saved[name] == original[name]
    for suffix in BACKUPS:
        assert Path(f"{runner.target}{suffix}").read_bytes() == published


def test_restart_without_rewrite_accepts_repeated_keys(runner: Workspace) -> None:
    runner.fill(f'"gateway": {{"mode": "local"}}, {DUPLICATES["nested"]}')
    before = runner.snapshot()

    assert infra.restart_gateway(str(runner.config), 18789) is True

    assert runner.commands == [["openclaw", "gateway", "restart"]]
    assert runner.snapshot() == before


def test_malformed_json_after_a_valid_object_keeps_its_own_error(workspace: Workspace) -> None:
    workspace.target.write_text('{"a": {"b": 1}, broken', encoding="utf-8")

    with pytest.raises(json.JSONDecodeError):
        _common.load_config_for_update(workspace.config)


# ── configure_openclaw.py ────────────────────────────────────────────────────


def _configure(workspace: Workspace) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CONFIGURE_SCRIPT), "--config", str(workspace.config)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


@pytest.mark.parametrize("body", DUPLICATES.values(), ids=DUPLICATES)
def test_configure_refuses_repeated_keys(workspace: Workspace, body: str) -> None:
    workspace.fill(body)
    before = workspace.snapshot()

    result = _configure(workspace)

    assert result.returncode == 1
    assert REASON in result.stderr
    assert "Traceback" not in result.stderr
    assert result.stdout == ""
    _assert_private(result.stderr)
    assert workspace.snapshot() == before


def test_configure_accepts_equal_names_in_different_objects(workspace: Workspace) -> None:
    workspace.fill(DISTINCT)
    original = json.loads(workspace.target.read_bytes())

    result = _configure(workspace)

    assert result.returncode == 0, result.stderr
    saved = json.loads(workspace.target.read_bytes())
    for name in ("app", KEY, KEY.lower(), "caf\u00e9", "cafe\u0301"):
        assert saved[name] == original[name]


# ── check_openclaw_env.py ────────────────────────────────────────────────────


@pytest.fixture
def env_check(workspace: Workspace, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    script = SCRIPTS / "check_openclaw_env.py"
    spec = importlib.util.spec_from_file_location("check_openclaw_env_duplicates", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Never look at or stop real processes and containers.
    for name in (
        "_fix_processes", "_fix_docker_containers", "check_processes", "check_docker_containers"
    ):
        monkeypatch.setattr(module, name, list)
    return module


def _env_main(
    module: ModuleType, workspace: Workspace, monkeypatch: pytest.MonkeyPatch, *args: str
) -> int:
    argv = ["check_openclaw_env.py", "--config", str(workspace.config), *args]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as stopped:
        module.main()
    return stopped.value.code


@pytest.mark.parametrize("body", DUPLICATES.values(), ids=DUPLICATES)
def test_fix_refuses_repeated_keys_but_cleans_the_rest(
    workspace: Workspace,
    env_check: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    body: str,
) -> None:
    workspace.fill(body)
    before = workspace.snapshot()
    leftover = workspace.state / "workspace-claweval-t001"
    leftover.mkdir()

    assert _env_main(env_check, workspace, monkeypatch, "--fix") == 2

    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert not leftover.exists()
    assert workspace.snapshot() == before
    assert "Failed to write config" in output
    assert REASON in output
    for action in ("deleted agent", "removed mcp.server", "fixed ", "wrote updated config"):
        assert f"✓ {action}" not in output
    assert "Environment is now clean" not in output
    _assert_private(output)


@pytest.mark.parametrize("args", [(), ("--fix",)], ids=["check", "fix"])
def test_repeated_keys_alone_are_not_an_issue(
    workspace: Workspace,
    env_check: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
) -> None:
    workspace.fill(f'"app": {{"{KEY}": 1, "{KEY}": 2}}')
    before = workspace.snapshot()

    assert _env_main(env_check, workspace, monkeypatch, *args) == 0

    assert workspace.snapshot() == before


def test_check_still_reports_artifacts_next_to_repeated_keys(
    workspace: Workspace, env_check: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace.fill(DUPLICATES["real-section"])
    before = workspace.snapshot()

    assert _env_main(env_check, workspace, monkeypatch) == 1

    issues = "\n".join(env_check.check_config(workspace.config))
    assert "claweval-T001" in issues
    assert "ce-mock-T001" in issues
    assert workspace.snapshot() == before


def test_fix_accepts_equal_names_in_different_objects(
    workspace: Workspace, env_check: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace.fill(DISTINCT)
    original = json.loads(workspace.target.read_bytes())

    assert _env_main(env_check, workspace, monkeypatch, "--fix") == 0

    published = workspace.target.read_bytes()
    saved = json.loads(published)
    for name in ("app", KEY, KEY.lower(), "caf\u00e9", "cafe\u0301"):
        assert saved[name] == original[name]
    assert saved["agents"]["list"] == [{"id": "keep"}]
    for suffix in BACKUPS:
        assert Path(f"{workspace.target}{suffix}").read_bytes() == published
    if os.name == "posix":
        assert stat.S_IMODE(workspace.target.stat().st_mode) == 0o640
