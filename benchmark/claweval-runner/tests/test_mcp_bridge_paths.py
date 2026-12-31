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

"""Offline tests for MCP bridge --task-yaml path validation."""

from __future__ import annotations

import builtins
import importlib.machinery
import importlib.util
import os
import stat
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from ce_runner import mcp_mock_services

if "mcp" not in sys.modules and importlib.util.find_spec("mcp") is None:
    class _StubContent:
        def __init__(self, **kwargs: object) -> None:
            self.__dict__.update(kwargs)

        def __eq__(self, other: object) -> bool:
            return isinstance(other, type(self)) and self.__dict__ == other.__dict__

    _mcp_pkg = types.ModuleType("mcp")
    _mcp_pkg.__spec__ = importlib.machinery.ModuleSpec("mcp", None)
    _mcp_types = types.ModuleType("mcp.types")
    _mcp_types.__spec__ = importlib.machinery.ModuleSpec("mcp.types", None)
    setattr(_mcp_types, "ImageContent", type("ImageContent", (_StubContent,), {}))
    setattr(_mcp_types, "TextContent", type("TextContent", (_StubContent,), {}))
    setattr(_mcp_pkg, "types", _mcp_types)
    sys.modules.setdefault("mcp", _mcp_pkg)
    sys.modules.setdefault("mcp.types", _mcp_types)

from ce_runner import mcp_sandbox_tools


def test_mock_services_validates_task_yaml_before_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = tmp_path / "plain.txt"
    plain.write_text("x", encoding="utf-8")
    malformed = tmp_path / "malformed.yaml"
    malformed.write_text("task_id: [unterminated\n", encoding="utf-8")
    for bad in (
        "",
        "   ",
        "bad\x85.yaml",
        str(tmp_path),
        str(tmp_path / "missing.yaml"),
        str(plain / "task.yaml"),
        str(malformed),
    ):
        with pytest.raises(ValueError):
            mcp_mock_services.MockServiceManager(bad)
        monkeypatch.setattr(mcp_mock_services.sys, "argv", ["mcp_mock_services.py", "--task-yaml", bad])
        with pytest.raises(SystemExit) as exc:
            mcp_mock_services.main()
        assert exc.value.code == 2 and capsys.readouterr().err
    tilde_dir = tmp_path / "~"
    tilde_dir.mkdir()
    anchored = tilde_dir / "task.yaml"
    anchored.write_text("task_id: T001\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert mcp_mock_services.MockServiceManager("./~/task.yaml").task_yaml_path == anchored.resolve()


def test_sandbox_tools_validates_task_yaml_before_fastmcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert mcp_sandbox_tools._resolve_sandbox_task_id(None) == "sandbox"
    assert mcp_sandbox_tools._resolve_sandbox_task_id(tmp_path / "missing.yaml") == "sandbox"
    plain = tmp_path / "plain.txt"
    plain.write_text("x", encoding="utf-8")
    non_mapping = tmp_path / "list.yaml"
    non_mapping.write_text("- item\n", encoding="utf-8")
    malformed = tmp_path / "malformed.yaml"
    malformed.write_text("task_id: [unterminated\n", encoding="utf-8")
    real_import = builtins.__import__
    monkeypatch.setattr(
        builtins, "__import__",
        lambda name, *a, **k: (_ for _ in ()).throw(AssertionError("FastMCP must not start"))
        if name == "mcp.server.fastmcp" else real_import(name, *a, **k),
    )
    for bad in (
        "",
        "   ",
        "bad\x85.yaml",
        str(tmp_path),
        str(plain / "task.yaml"),
        str(non_mapping),
        str(malformed),
    ):
        monkeypatch.setattr(
            mcp_sandbox_tools.sys, "argv",
            ["mcp_sandbox_tools.py", "--sandbox-url", "http://127.0.0.1:9000", "--task-yaml", bad],
        )
        with pytest.raises(SystemExit) as exc:
            mcp_sandbox_tools.main()
        assert exc.value.code == 2 and capsys.readouterr().err
    home_task = tmp_path / "task.yaml"
    home_task.write_text("\ufefftask_id: T042_demo\n", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE" if os.name == "nt" else "HOME", str(tmp_path))
    assert mcp_sandbox_tools._resolve_sandbox_task_id("~/task.yaml") == "T042_demo"
    monkeypatch.setattr(mcp_sandbox_tools.os, "stat", lambda _p: SimpleNamespace(st_mode=stat.S_IFIFO))
    with pytest.raises(ValueError, match="regular file"):
        mcp_sandbox_tools._resolve_sandbox_task_id(home_task)
