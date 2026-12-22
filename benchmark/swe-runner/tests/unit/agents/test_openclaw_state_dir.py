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
import sys
from pathlib import Path

import pytest

from swe_runner.agents.openclaw import config as config_mod
from swe_runner.agents.openclaw import sandbox
from swe_runner.agents.openclaw.config import (
    load_openclaw_config,
    resolve_openclaw_config_path,
    resolve_openclaw_state_dir,
)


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
    monkeypatch.setenv("OPENCLAW_HOME", f"  {home_state}  ")
    assert resolve_openclaw_state_dir() == home_state

    state_dir = tmp_path / "explicit-state"
    monkeypatch.setenv("OPENCLAW_STATE_DIR", f" {state_dir} ")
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
    monkeypatch.setenv("OPENCLAW_STATE_DIR", f"  {tmp_path / 'state'}  ")
    assert resolve_openclaw_config_path() == tmp_path / "state" / "openclaw.json"

    monkeypatch.setenv("OPENCLAW_HOME", str(tmp_path / "home-state"))
    assert resolve_openclaw_config_path() == tmp_path / "state" / "openclaw.json"

    config_path = tmp_path / "explicit.json"
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", f" {config_path} ")
    assert resolve_openclaw_config_path() == config_path
    assert resolve_openclaw_config_path(tmp_path / "argument.json") == tmp_path / "argument.json"

    monkeypatch.delenv("OPENCLAW_CONFIG_PATH")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "   ")
    assert resolve_openclaw_config_path() == tmp_path / "home-state" / "openclaw.json"

    monkeypatch.delenv("OPENCLAW_STATE_DIR")
    monkeypatch.delenv("OPENCLAW_HOME")
    assert resolve_openclaw_config_path() == home / ".openclaw" / "openclaw.json"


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
