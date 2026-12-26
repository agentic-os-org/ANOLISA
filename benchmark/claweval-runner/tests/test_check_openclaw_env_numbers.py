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

"""Regression tests for keeping JSON numbers intact in check_openclaw_env.py --fix."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_openclaw_env.py"
SECRET = "sk-fixture-secret"
BACKUPS = (".last-good", ".bak")
LONG_INTEGER = "9" * 5000
UNSAFE_NUMBERS = [
    pytest.param(number, id=number[:12])
    for number in ("1e400", "1e-400", "0.1234567890123456789", "NaN", "-Infinity", LONG_INTEGER)
]
SAFE_NUMBERS = ["0.1", "1.10", "1e2", "5e-324", "0.30000000000000004", "9007199254740993"]
ARTIFACTS = {
    "agent": '"agents": {"list": [{"id": "claweval-T001"}, {"id": "keep"}]}',
    "server": '"mcp": {"servers": {"ce-mock-T001": {}, "user": {}}}',
    "tools": '"tools": {"profile": "minimal", "alsoAllow": ["x"]}',
}
CONFIG_ACTIONS = ("deleted agent", "removed mcp.server", "fixed ", "wrote updated config")


class Workspace:
    """An OpenClaw config behind a symlink, with two backups."""

    def __init__(self, root: Path, module: ModuleType) -> None:
        self.module = module
        self.state = root / "state"
        self.state.mkdir()
        self.target = self.state / "actual.json"
        self.config = self.state / "openclaw.json"
        try:
            self.config.symlink_to(self.target.name)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlinks are unavailable: {exc}")

    def fill(self, number: str, *artifacts: str) -> None:
        unrelated = f'"channels": {{"token": "{SECRET}", "nested": [{{"ratio": {number}}}]}}'
        sections = [unrelated, *(ARTIFACTS[name] for name in artifacts)]
        self.target.write_text("{" + ", ".join(sections) + "}\n", encoding="utf-8")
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

    def main(self, monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
        argv = [str(SCRIPT), "--config", str(self.config), *args]
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as stopped:
            self.module.main()
        return stopped.value.code


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Workspace:
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    spec = importlib.util.spec_from_file_location("check_openclaw_env_numbers", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Never look at or stop real processes and containers.
    for name in (
        "_fix_processes", "_fix_docker_containers", "check_processes", "check_docker_containers"
    ):
        monkeypatch.setattr(module, name, list)
    return Workspace(tmp_path, module)


@pytest.mark.parametrize("number", UNSAFE_NUMBERS)
@pytest.mark.parametrize("artifact", ARTIFACTS)
def test_fix_refuses_to_change_unrelated_numbers(
    workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    artifact: str,
    number: str,
) -> None:
    workspace.fill(number, artifact)
    before = workspace.snapshot()
    leftover = workspace.state / "workspace-claweval-t001"
    leftover.mkdir()

    assert workspace.main(monkeypatch, "--fix") == 2

    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert not leftover.exists()
    assert workspace.snapshot() == before
    assert "Failed to write config" in output
    assert "it contains" in output
    for action in CONFIG_ACTIONS:
        assert f"✓ {action}" not in output
    assert SECRET not in output
    if number[0].isdigit():
        assert number not in output


@pytest.mark.parametrize("number", SAFE_NUMBERS)
def test_fix_keeps_ordinary_numbers(
    workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    number: str,
) -> None:
    workspace.fill(number, *ARTIFACTS)

    assert workspace.main(monkeypatch, "--fix") == 0

    published = workspace.target.read_bytes()
    saved = json.loads(published, parse_float=Decimal, parse_int=Decimal)
    assert saved == {
        "channels": {"token": SECRET, "nested": [{"ratio": Decimal(number)}]},
        "agents": {"list": [{"id": "keep"}]},
        "mcp": {"servers": {"user": {}}},
        "tools": {"profile": "coding"},
    }
    for suffix in BACKUPS:
        assert Path(f"{workspace.target}{suffix}").read_bytes() == published
    assert workspace.config.is_symlink()
    if os.name == "posix":
        assert stat.S_IMODE(workspace.target.stat().st_mode) == 0o640
    output = capsys.readouterr().out
    for action in CONFIG_ACTIONS:
        assert f"✓ {action}" in output


@pytest.mark.parametrize("args", [(), ("--fix",)], ids=["check", "fix"])
@pytest.mark.parametrize("number", UNSAFE_NUMBERS)
def test_number_alone_is_not_an_issue(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch, number: str, args: tuple[str, ...]
) -> None:
    workspace.fill(number)
    before = workspace.snapshot()

    assert workspace.main(monkeypatch, *args) == 0
    assert workspace.module.fix_env(workspace.config) is True

    assert workspace.snapshot() == before


@pytest.mark.parametrize("number", UNSAFE_NUMBERS)
def test_check_still_reports_artifacts(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch, number: str
) -> None:
    workspace.fill(number, *ARTIFACTS)
    before = workspace.snapshot()

    assert workspace.main(monkeypatch) == 1

    assert len(workspace.module.check_config(workspace.config)) == 4
    assert workspace.snapshot() == before


def test_failed_write_is_not_reported_as_fixed(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace.fill("0.1", *ARTIFACTS)
    before = workspace.snapshot()

    def fail(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("read-only directory")

    monkeypatch.setattr(workspace.module.tempfile, "mkstemp", fail)

    assert workspace.main(monkeypatch, "--fix") == 2

    output = capsys.readouterr().out
    assert workspace.snapshot() == before
    assert "read-only directory" in output
    for action in CONFIG_ACTIONS:
        assert f"✓ {action}" not in output
