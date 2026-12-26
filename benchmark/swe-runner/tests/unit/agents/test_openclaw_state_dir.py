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

"""OpenClaw state-directory resolution for host config and plugin discovery."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents import AgentEnvironmentError
from swe_runner.agents.openclaw import config as config_mod
from swe_runner.agents.openclaw import sandbox
from swe_runner.agents.openclaw.adapter import OpenClawAdapter
from swe_runner.agents.openclaw.config import (
    load_openclaw_config,
    resolve_openclaw_config_path,
    resolve_openclaw_state_dir,
)
from swe_runner.agents.openclaw.profile import OpenClawCaseProfileManager
from swe_runner.common.models import AgentConfig, Settings, SWEInstance


@pytest.fixture(autouse=True)
def _clear_openclaw_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("OPENCLAW_CONFIG_PATH", "OPENCLAW_STATE_DIR", "OPENCLAW_HOME"):
        monkeypatch.delenv(name, raising=False)


def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def _extension_dir(extension: Path, plugin_id: str) -> Path:
    extension.mkdir(parents=True)
    (extension / "openclaw.plugin.json").write_text(json.dumps({"id": plugin_id}), encoding="utf-8")
    return extension


def _plugin_extension(state_dir: Path, plugin_id: str) -> Path:
    return _extension_dir(state_dir / "extensions" / plugin_id, plugin_id)


def _tokenless_binary(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nprintf 'state-dir-tokenless\\n'\n", encoding="utf-8")
    path.chmod(0o755)
    return path


# ---------------------------------------------------------------------------
# config.py
# ---------------------------------------------------------------------------


def test_resolve_openclaw_state_dir_precedence_and_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path, monkeypatch)
    assert resolve_openclaw_state_dir() == home / ".openclaw"

    home_state = tmp_path / "home-state"
    monkeypatch.setenv("OPENCLAW_HOME", str(home_state))
    assert resolve_openclaw_state_dir() == home_state

    state_dir = tmp_path / "explicit-state"
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state_dir))
    assert resolve_openclaw_state_dir() == state_dir

    monkeypatch.setenv("OPENCLAW_STATE_DIR", "   ")
    assert resolve_openclaw_state_dir() == home_state


def test_resolve_openclaw_state_dir_expands_tilde_and_rejects_nul(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "~/custom-state")
    assert resolve_openclaw_state_dir() == home / "custom-state"

    monkeypatch.setenv("OPENCLAW_HOME", "~/ignored-home")
    real_getenv = config_mod.os.getenv
    for env_name in ("OPENCLAW_STATE_DIR", "OPENCLAW_HOME"):
        monkeypatch.delenv("OPENCLAW_STATE_DIR", raising=False)
        monkeypatch.delenv("OPENCLAW_HOME", raising=False)
        monkeypatch.setattr(
            config_mod.os,
            "getenv",
            lambda name, default=None, _env=env_name: "bad\x00state" if name == _env else real_getenv(name, default),
        )
        with pytest.raises(RuntimeError, match=f"Invalid {env_name}"):
            resolve_openclaw_state_dir()


def test_resolve_openclaw_config_path_uses_state_dir_unless_overridden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path / "state"))
    assert resolve_openclaw_config_path() == tmp_path / "state" / "openclaw.json"

    monkeypatch.setenv("OPENCLAW_HOME", str(tmp_path / "home-state"))
    assert resolve_openclaw_config_path() == tmp_path / "state" / "openclaw.json"

    config_path = tmp_path / "explicit.json"
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(config_path))
    assert resolve_openclaw_config_path() == config_path
    assert resolve_openclaw_config_path(tmp_path / "argument.json") == tmp_path / "argument.json"

    monkeypatch.delenv("OPENCLAW_CONFIG_PATH")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "   ")
    assert resolve_openclaw_config_path() == tmp_path / "home-state" / "openclaw.json"

    monkeypatch.delenv("OPENCLAW_STATE_DIR")
    monkeypatch.delenv("OPENCLAW_HOME")
    assert resolve_openclaw_config_path() == home / ".openclaw" / "openclaw.json"


def test_openclaw_env_override_paths_preserve_literal_leading_and_trailing_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home(tmp_path, monkeypatch)
    monkeypatch.setattr(sandbox, "_HOST_OPENCLAW_EXTENSIONS_DIR", tmp_path / "default-extensions")

    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", " config.json ")
    resolved_config = resolve_openclaw_config_path()
    assert config_mod.resolve_openclaw_config_path_from_env() == Path(" config.json ")
    assert resolved_config == Path(" config.json ")
    assert resolved_config != Path("config.json")

    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", " ~/config.json ")
    assert resolve_openclaw_config_path() == Path(" ~/config.json ")

    monkeypatch.delenv("OPENCLAW_CONFIG_PATH")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", " state ")
    resolved_state = resolve_openclaw_state_dir()
    assert config_mod.resolve_openclaw_state_dir_from_env() == Path(" state ")
    assert resolved_state == Path(" state ")
    assert resolved_state != Path("state")
    assert resolve_openclaw_config_path() == Path(" state ") / "openclaw.json"
    assert resolve_openclaw_config_path() != Path("state") / "openclaw.json"
    assert sandbox._host_openclaw_extensions_dirs()[0] == Path(" state ") / "extensions"

    monkeypatch.setenv("OPENCLAW_STATE_DIR", "   ")
    monkeypatch.setenv("OPENCLAW_HOME", " home-state ")
    resolved_home_state = resolve_openclaw_state_dir()
    assert resolved_home_state == Path(" home-state ")
    assert resolved_home_state != Path("home-state")
    assert resolve_openclaw_config_path() == Path(" home-state ") / "openclaw.json"


def test_load_openclaw_config_reads_state_dir_config_when_env_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home(tmp_path, monkeypatch)
    state_dir = tmp_path / "custom state"
    (state_dir).mkdir()
    (state_dir / "openclaw.json").write_text(
        json.dumps({"models": {"providers": {"p": {"apiKey": "sk-state"}}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state_dir))

    assert load_openclaw_config()["models"]["providers"]["p"]["apiKey"] == "sk-state"

    monkeypatch.delenv("OPENCLAW_STATE_DIR")
    assert load_openclaw_config() == {}


# ---------------------------------------------------------------------------
# sandbox.py: host plugin extension and Tokenless binary discovery
# ---------------------------------------------------------------------------


def test_host_plugin_extension_resolves_under_custom_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default_extensions = tmp_path / "default-extensions"
    monkeypatch.setattr(sandbox, "_HOST_OPENCLAW_EXTENSIONS_DIR", default_extensions)
    state_dir = tmp_path / "state-dir"
    extension = _plugin_extension(state_dir, "headroom")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state_dir))

    assert sandbox._resolve_host_plugin_extension("headroom", "--headroom") == extension


def test_host_plugin_extension_uses_openclaw_home_and_prefers_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "_HOST_OPENCLAW_EXTENSIONS_DIR", tmp_path / "default-extensions")
    home_state = tmp_path / "home-state"
    home_extension = _plugin_extension(home_state, "tokenless")
    monkeypatch.setenv("OPENCLAW_HOME", str(home_state))
    assert sandbox._resolve_host_plugin_extension("tokenless", "--tokenless") == home_extension

    state_dir = tmp_path / "state-dir"
    state_extension = _plugin_extension(state_dir, "tokenless")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state_dir))
    assert sandbox._resolve_host_plugin_extension("tokenless", "--tokenless") == state_extension


def test_host_plugin_extension_falls_back_to_default_and_lists_searched_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default_extensions = tmp_path / "default-extensions"
    monkeypatch.setattr(sandbox, "_HOST_OPENCLAW_EXTENSIONS_DIR", default_extensions)
    default_extension = _extension_dir(default_extensions / "headroom", "headroom")
    state_dir = tmp_path / "state-dir"
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state_dir))

    # The default constant remains a fallback when the env-selected state dir lacks the plugin.
    assert sandbox._resolve_host_plugin_extension("headroom", "--headroom") == default_extension

    # Missing plugin error names both the env-selected and default locations.
    with pytest.raises(RuntimeError, match="--tokenless") as exc_info:
        sandbox._resolve_host_plugin_extension("tokenless", "--tokenless")
    message = str(exc_info.value)
    assert str(state_dir / "extensions" / "tokenless") in message
    assert str(default_extensions / "tokenless") in message


def test_host_plugin_extension_rejects_nul_state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        config_mod.os,
        "getenv",
        lambda name, default=None: "bad\x00state" if name == "OPENCLAW_STATE_DIR" else default,
    )
    with pytest.raises(RuntimeError, match="Invalid OPENCLAW_STATE_DIR"):
        sandbox._resolve_host_plugin_extension("tokenless", "--tokenless")


@pytest.mark.parametrize("binary_layout", ["bin", "root"])
def test_host_tokenless_binary_resolves_under_custom_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binary_layout: str
) -> None:
    monkeypatch.setattr(sandbox, "_HOST_TOKENLESS_BIN_DIR", tmp_path / "missing-system-bin")
    monkeypatch.setattr(sandbox, "_HOST_TOKENLESS_EXTRA_BIN_DIRS", ())
    monkeypatch.setattr(sandbox, "_HOST_OPENCLAW_EXTENSIONS_DIR", tmp_path / "default-extensions")
    monkeypatch.setattr(sandbox.shutil, "which", lambda _name: None)

    state_dir = tmp_path / "state-dir"
    extension = _plugin_extension(state_dir, "tokenless")
    binary = _tokenless_binary(extension / ("bin" if binary_layout == "bin" else "") / "tokenless")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state_dir))

    assert sandbox._resolve_host_tokenless_binary("tokenless") == binary
    assert binary in list(sandbox._iter_host_tokenless_binary_candidates("tokenless"))


def test_host_tokenless_binary_resolves_under_openclaw_home_and_scans_state_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "_HOST_TOKENLESS_BIN_DIR", tmp_path / "missing-system-bin")
    monkeypatch.setattr(sandbox, "_HOST_TOKENLESS_EXTRA_BIN_DIRS", ())
    monkeypatch.setattr(sandbox, "_HOST_OPENCLAW_EXTENSIONS_DIR", tmp_path / "default-extensions")
    monkeypatch.setattr(sandbox.shutil, "which", lambda _name: None)

    state_dir = tmp_path / "home-state"
    extension = _plugin_extension(state_dir, "tokenless")
    binary = _tokenless_binary(extension / "tokenless")
    monkeypatch.setenv("OPENCLAW_HOME", str(state_dir))

    assert sandbox._resolve_host_tokenless_binary("tokenless") == binary


def test_host_tokenless_binary_prefers_state_dir_over_default_extension_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "_HOST_TOKENLESS_BIN_DIR", tmp_path / "missing-system-bin")
    monkeypatch.setattr(sandbox, "_HOST_TOKENLESS_EXTRA_BIN_DIRS", ())
    default_extensions = tmp_path / "default-extensions"
    monkeypatch.setattr(sandbox, "_HOST_OPENCLAW_EXTENSIONS_DIR", default_extensions)
    monkeypatch.setattr(sandbox.shutil, "which", lambda _name: None)

    default_binary = _tokenless_binary(
        _extension_dir(default_extensions / "tokenless", "tokenless") / "bin" / "tokenless"
    )
    # Default extension binaries are still reachable when no state dir override is set.
    assert sandbox._resolve_host_tokenless_binary("tokenless") == default_binary

    state_dir = tmp_path / "state-dir"
    state_binary = _tokenless_binary(_plugin_extension(state_dir, "tokenless") / "bin" / "tokenless")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state_dir))
    assert sandbox._resolve_host_tokenless_binary("tokenless") == state_binary


def test_host_tokenless_binary_late_env_override_is_seen_after_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "_HOST_TOKENLESS_BIN_DIR", tmp_path / "missing-system-bin")
    monkeypatch.setattr(sandbox, "_HOST_TOKENLESS_EXTRA_BIN_DIRS", ())
    monkeypatch.setattr(sandbox, "_HOST_OPENCLAW_EXTENSIONS_DIR", tmp_path / "default-extensions")
    monkeypatch.setattr(sandbox.shutil, "which", lambda _name: None)

    state_dir = tmp_path / "late-state"
    expected = _tokenless_binary(_plugin_extension(state_dir, "tokenless") / "bin" / "tokenless")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state_dir))
    assert sandbox._resolve_host_tokenless_binary("tokenless") == expected


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation requires platform privileges")
def test_expose_plugin_extension_links_state_dir_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "_HOST_OPENCLAW_EXTENSIONS_DIR", tmp_path / "default-extensions")
    state_dir = tmp_path / "state-dir"
    extension = _plugin_extension(state_dir, "headroom")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state_dir))
    profile = tmp_path / "profile"
    profile.mkdir()

    sandbox._expose_plugin_extension(profile, "headroom", "--headroom")

    link = profile / "extensions" / "headroom"
    assert link.is_symlink()
    assert link.resolve() == extension.resolve()


def _set_home_env(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("HOME", value)
    monkeypatch.setenv("USERPROFILE", value)
    monkeypatch.delenv("HOMEPATH", raising=False)


def test_sandbox_module_imports_without_available_home() -> None:
    src_root = Path(sandbox.__file__).resolve().parents[3]
    code = (
        "import pathlib; "
        "pathlib.Path.home = staticmethod(lambda: (_ for _ in ()).throw(RuntimeError('no home'))); "
        "import swe_runner.agents.openclaw.sandbox as sb; "
        "assert sb._HOST_OPENCLAW_EXTENSIONS_DIR is None and sb._HOST_TOKENLESS_EXTRA_BIN_DIRS is None"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "PYTHONPATH": str(src_root)},
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("blank_home", ["", "   "])
def test_openclaw_paths_reject_blank_home_and_c1_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blank_home: str
) -> None:
    _set_home_env(monkeypatch, blank_home)
    for fn in (resolve_openclaw_state_dir, resolve_openclaw_config_path):
        with pytest.raises(RuntimeError, match="Cannot resolve OpenClaw home directory"):
            fn()
    for env_name, resolver in (
        ("OPENCLAW_STATE_DIR", config_mod.resolve_openclaw_state_dir_from_env),
        ("OPENCLAW_HOME", config_mod.resolve_openclaw_state_dir_from_env),
        ("OPENCLAW_CONFIG_PATH", config_mod.resolve_openclaw_config_path_from_env),
    ):
        monkeypatch.setenv(env_name, "~/item")
        with pytest.raises(RuntimeError, match=f"Invalid {env_name}"):
            resolver()
        monkeypatch.delenv(env_name)
    with pytest.raises(RuntimeError, match="Invalid OpenClaw config path"):
        resolve_openclaw_config_path(Path("~/openclaw.json"))
    for kwargs, pattern in (
        ({"output_dir": tmp_path / "out"}, "Cannot resolve OpenClaw home directory"),
        ({"output_dir": "~/out", "profile_link_root": tmp_path / "links"}, "Invalid OpenClaw output directory"),
        ({"output_dir": tmp_path / "out", "profile_link_root": "~/links"}, "Invalid OpenClaw profile link root"),
    ):
        with pytest.raises(AgentEnvironmentError, match=pattern):
            OpenClawCaseProfileManager(**kwargs)  # type: ignore[arg-type]
    for bad in ("bad\u0085path", "bad\u009bpath"):
        monkeypatch.setenv("OPENCLAW_STATE_DIR", bad)
        with pytest.raises(RuntimeError, match="Invalid OPENCLAW_STATE_DIR"):
            resolve_openclaw_state_dir()
        monkeypatch.delenv("OPENCLAW_STATE_DIR")
        with pytest.raises(AgentEnvironmentError, match="Invalid OpenClaw profile link root"):
            OpenClawCaseProfileManager(output_dir=tmp_path / "out", profile_link_root=bad)


def test_openclaw_paths_anchor_dot_tilde_and_resolve_sandbox_home_lazily(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "_HOST_OPENCLAW_EXTENSIONS_DIR", None)
    monkeypatch.setattr(sandbox, "_HOST_TOKENLESS_EXTRA_BIN_DIRS", None)
    home_a, home_b, work = tmp_path / "home-a", tmp_path / "home-b", tmp_path / "work"
    for directory in (home_a, home_b, work):
        directory.mkdir()
    _set_home_env(monkeypatch, str(home_a))
    monkeypatch.chdir(work)
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "./~/state")
    assert resolve_openclaw_state_dir() == work / "~" / "state"
    monkeypatch.delenv("OPENCLAW_STATE_DIR")
    assert resolve_openclaw_config_path("./~/explicit.json") == work / "~" / "explicit.json"
    spaced = Path(" leading cfg.json ")
    assert resolve_openclaw_config_path(spaced) == spaced
    manager = OpenClawCaseProfileManager(output_dir="./~/run", profile_link_root="./~/links")
    assert manager._output_dir == (work / "~" / "run").resolve() and manager._profile_link_root == work / "~" / "links"
    assert sandbox._host_openclaw_extensions_dirs() == (home_a / ".openclaw" / "extensions",)
    _set_home_env(monkeypatch, str(home_b))
    assert sandbox._host_openclaw_extensions_dirs() == (home_b / ".openclaw" / "extensions",)
    assert home_b / ".local" / "bin" in sandbox._host_tokenless_extra_bin_dirs()
    _extension_dir(work / "~" / "custom-plugin", "tokenless")
    assert sandbox._load_path_plugin_id("./~/custom-plugin") == "tokenless"
    _set_home_env(monkeypatch, "")
    assert sandbox._host_openclaw_extensions_dirs() == () and sandbox._load_path_plugin_id("~/custom-plugin") == "custom-plugin"
    with pytest.raises(RuntimeError, match="not found on host: <none>"):
        sandbox._resolve_host_plugin_extension("tokenless", "--tokenless")
    ext = _plugin_extension(tmp_path / "custom-state", "tokenless")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path / "custom-state"))
    assert sandbox._resolve_host_plugin_extension("tokenless", "--tokenless") == ext


def test_openclaw_adapter_prepare_validates_home_before_workspace_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_home_env(monkeypatch, "")
    instance = SWEInstance(
        instance_id="django__django-13448", repo="django/django", version="1",
        base_commit="abc123", problem_statement="Fix it", patch="", test_patch="",
    )
    settings = Settings(agent=AgentConfig(name="openclaw"), output={"output_dir": tmp_path / "run"})
    with patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image") as prep_ws:
        with pytest.raises(AgentEnvironmentError, match="Cannot resolve OpenClaw home directory"):
            OpenClawAdapter().prepare(instance, settings)
        prep_ws.assert_not_called()
    links = tmp_path / "links"
    links.mkdir()
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "bad\u0085config.json")
    with patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image") as prep_ws:
        with pytest.raises(RuntimeError, match="Invalid OPENCLAW_CONFIG_PATH"):
            OpenClawAdapter(profile_link_root=links).prepare(instance, settings)
        prep_ws.assert_not_called()
