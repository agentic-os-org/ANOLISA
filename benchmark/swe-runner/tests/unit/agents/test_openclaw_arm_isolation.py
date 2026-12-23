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

"""Offline checks for inherited OpenClaw plugin settings in each comparison arm."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents.openclaw import sandbox
from swe_runner.agents.openclaw.evidence_probes import plugin_config_probe
from swe_runner.agents.openclaw.sandbox import (
    OpenClawSandboxManager,
    OpenClawSandboxSpec,
    validate_staged_openclaw_profile,
)


@pytest.fixture
def profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, OpenClawSandboxSpec]:
    extensions = tmp_path / "host" / "extensions"
    for plugin in ("tokenless", "headroom"):
        directory = extensions / plugin
        directory.mkdir(parents=True)
        (directory / "openclaw.plugin.json").write_text(json.dumps({"id": plugin}), encoding="utf-8")
    binary = tmp_path / "tokenless"
    binary.write_text("offline fixture", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setattr(sandbox, "resolve_openclaw_state_dir_from_env", lambda: None)
    monkeypatch.setattr(sandbox, "_HOST_OPENCLAW_EXTENSIONS_DIR", extensions)
    monkeypatch.setattr(sandbox, "_resolve_host_tokenless_binary", lambda name: binary)
    monkeypatch.setattr(OpenClawSandboxManager, "remove_agent_containers", lambda *args: None)
    monkeypatch.setattr(OpenClawSandboxManager, "_check_agent_config", lambda *args: None)
    config = tmp_path / "profile" / "openclaw.json"
    config.parent.mkdir()
    return config, OpenClawSandboxSpec("case", "image", tmp_path / "work", tmp_path, "instructions")


@pytest.mark.parametrize(("tokenless", "headroom"), [(False, False), (True, False), (False, True), (True, True)])
def test_arm_matches_staged_config_and_probes(
    profile: tuple[Path, OpenClawSandboxSpec], tokenless: bool, headroom: bool
) -> None:
    path, spec = profile
    requested = {"tokenless": tokenless, "headroom": headroom}
    memory = {"enabled": True, "config": {"store": "keep"}}
    custom = str(path.parent / "tokenless-helper")
    paths = [custom]
    expected_paths = [custom]
    for plugin, enabled in requested.items():
        alias = path.parent / f"alias-{plugin}"
        alias.mkdir()
        (alias / "openclaw.plugin.json").write_text(json.dumps({"id": plugin}), encoding="utf-8")
        plugin_paths = [str(path.parent / plugin), str(path.parent / f"{plugin}.js"), str(alias)]
        paths.extend(plugin_paths)
        if enabled:
            expected_paths.extend(plugin_paths)
    plugins = {
        "entries": {
            "memory-core": memory,
            "tokenless": {"enabled": True, "config": {"keep": 1, "verbose": False}},
            "headroom": {"enabled": True, "config": {"keep": 2}},
        },
        "allow": ["memory-core", "tokenless", "headroom", "tokenless"],
        "deny": ["other", "tokenless", "tokenless", "headroom"],
        "load": {"paths": paths},
        "slots": {"contextEngine": "headroom", "memory": "memory-core"},
    }
    original = json.dumps({"plugins": plugins})
    path.write_text(original, encoding="utf-8")
    with patch.object(sandbox, "_serialize_strict_json", wraps=sandbox._serialize_strict_json) as serialize:
        validate_staged_openclaw_profile(path.parent, tokenless=tokenless, headroom=headroom)
        staged = serialize.call_args.args[0]["plugins"]
    assert path.read_text(encoding="utf-8") == original
    OpenClawSandboxManager(config_path=path, profile="case", tokenless=tokenless, headroom=headroom).configure(spec)
    actual = json.loads(path.read_text(encoding="utf-8"))["plugins"]
    assert actual == staged
    assert actual["entries"]["memory-core"] == memory
    assert actual["entries"]["tokenless"]["config"] == {"keep": 1, "verbose": tokenless}
    assert actual["entries"]["headroom"]["config"] == {"keep": 2}
    assert actual["slots"]["memory"] == "memory-core"
    assert "memory-core" in actual["allow"]
    assert "other" in actual["deny"]
    assert actual["load"]["paths"] == expected_paths
    for plugin, enabled in requested.items():
        assert actual["entries"][plugin]["enabled"] is enabled
        assert (plugin in actual["allow"]) is enabled
        assert actual["deny"].count(plugin) == (0 if enabled else 1)
        assert (path.parent / "extensions" / plugin).is_symlink() is enabled
        probe = plugin_config_probe(path, plugin)
        assert probe["entry_enabled"] is enabled
        assert probe["allow_contains_plugin"] is enabled
        assert probe["context_engine_slot"] == ("headroom" if headroom else None)


@pytest.mark.parametrize("plugin", ["tokenless", "headroom"])
@pytest.mark.parametrize("source", ["entries", "allow", "deny", "load", "slots", "manifest"])
def test_one_inherited_setting_blocks_rediscovery(
    profile: tuple[Path, OpenClawSandboxSpec], plugin: str, source: str
) -> None:
    path, spec = profile
    settings = {
        "entries": {plugin: {"enabled": True}},
        "allow": [plugin],
        "deny": [plugin, plugin],
        "load": {"paths": [str(path.parent / plugin)]},
        "slots": {"contextEngine": plugin},
    }
    if source == "manifest":
        alias = path.parent / "checkout"
        alias.mkdir()
        (alias / "openclaw.plugin.json").write_text(json.dumps({"id": plugin}), encoding="utf-8")
        settings["load"] = {"paths": [str(alias)]}
        source = "load"
    path.write_text(json.dumps({"plugins": {source: settings[source]}}), encoding="utf-8")
    manager = OpenClawSandboxManager(config_path=path, profile="baseline")
    manager.configure(spec)
    manager.configure(spec)
    plugins = json.loads(path.read_text(encoding="utf-8"))["plugins"]
    assert plugins["deny"] == [plugin]
    assert plugins.get("entries", {}) == ({plugin: {"enabled": False}} if source == "entries" else {})
    assert plugin not in plugins.get("allow", [])
    assert not plugins.get("load", {}).get("paths")
    assert "contextEngine" not in plugins.get("slots", {})


@pytest.mark.parametrize("tokenless", [False, True])
def test_release_inherited_engine_preserves_unrelated_plugin_settings(
    profile: tuple[Path, OpenClawSandboxSpec], tokenless: bool, caplog: pytest.LogCaptureFixture
) -> None:
    path, spec = profile
    custom = path.parent / "custom"
    custom.mkdir()
    (custom / "openclaw.plugin.json").write_text("invalid json", encoding="utf-8")
    other = path.parent / "tokenless.backup"
    other.mkdir()
    (other / "openclaw.plugin.json").write_text('{"id":"memory-core"}', encoding="utf-8")
    engine = {"enabled": True, "config": {"keep": 1}}
    plugins = {
        "slots": {"contextEngine": "selective-claw", "memory": "memory-core"},
        "entries": {"selective-claw": engine},
        "allow": ["memory-core", "selective-claw"],
        "load": {"paths": [str(custom), str(other), "other.js"]},
    }
    path.write_text(json.dumps({"plugins": plugins}), encoding="utf-8")
    caplog.set_level(logging.INFO, logger=sandbox.__name__)
    event = (sandbox.__name__, logging.INFO, "OPENCLAW_CONTEXT_ENGINE_SLOT_RELEASED inherited=selective-claw")
    validate_staged_openclaw_profile(path.parent, tokenless=tokenless)
    assert caplog.record_tuples.count(event) == 1
    caplog.clear()
    OpenClawSandboxManager(config_path=path, profile="case", tokenless=tokenless).configure(spec)
    actual = json.loads(path.read_text(encoding="utf-8"))["plugins"]
    assert actual["slots"] == {"memory": "memory-core"}
    assert caplog.record_tuples.count(event) == 1
    assert actual["entries"]["selective-claw"] == engine
    assert actual["allow"] == ["memory-core", "selective-claw"] + (["tokenless"] if tokenless else [])
    assert actual["load"] == plugins["load"]
    assert "deny" not in actual


def test_headroom_replaces_a_slot_only_tokenless_reference(profile: tuple[Path, OpenClawSandboxSpec]) -> None:
    path, spec = profile
    path.write_text('{"plugins":{"slots":{"contextEngine":"tokenless"}}}', encoding="utf-8")
    OpenClawSandboxManager(config_path=path, profile="case", headroom=True).configure(spec)
    plugins = json.loads(path.read_text(encoding="utf-8"))["plugins"]
    assert plugins["slots"]["contextEngine"] == "headroom"
    assert plugins["deny"] == ["tokenless"]
    assert "allow" not in plugins


def test_requested_plugins_override_a_host_denylist(profile: tuple[Path, OpenClawSandboxSpec]) -> None:
    path, spec = profile
    plugins = {
        "entries": {"tokenless": {"enabled": False}, "headroom": {"enabled": False}},
        "allow": ["memory-core"],
        "deny": ["headroom", "other", "tokenless", "headroom"],
        "slots": {"contextEngine": "custom"},
    }
    path.write_text(json.dumps({"plugins": plugins}), encoding="utf-8")
    OpenClawSandboxManager(config_path=path, profile="case", tokenless=True, headroom=True).configure(spec)
    actual = json.loads(path.read_text(encoding="utf-8"))["plugins"]
    assert actual["deny"] == ["other"]
    assert actual["allow"] == ["memory-core", "tokenless", "headroom"]
    assert actual["entries"]["tokenless"]["enabled"] is True
    assert actual["entries"]["headroom"]["enabled"] is True
    assert actual["slots"]["contextEngine"] == "headroom"


def test_empty_baseline_does_not_add_plugins(profile: tuple[Path, OpenClawSandboxSpec]) -> None:
    path, spec = profile
    path.write_text("{}", encoding="utf-8")
    OpenClawSandboxManager(config_path=path, profile="baseline").configure(spec)
    assert "plugins" not in json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "plugins",
    [
        None,
        [],
        {"entries": []},
        {"entries": {"tokenless": None}},
        {"entries": {"headroom": "on"}},
        {"allow": "tokenless"},
        {"allow": ["tokenless", 1]},
        {"deny": None},
        {"deny": ["headroom", {}]},
        {"load": []},
        {"load": {"paths": "tokenless"}},
        {"load": {"paths": [None]}},
    ],
)
@pytest.mark.parametrize("staged", [True, False])
@pytest.mark.parametrize("requested", [False, True])
def test_invalid_plugin_config_fails_before_writes(
    profile: tuple[Path, OpenClawSandboxSpec], plugins: object, staged: bool, requested: bool
) -> None:
    path, spec = profile
    original = json.dumps({"plugins": plugins})
    path.write_text(original, encoding="utf-8")
    with pytest.raises(RuntimeError, match=r"^Invalid OpenClaw config: plugins"):
        if staged:
            validate_staged_openclaw_profile(path.parent, tokenless=requested, headroom=requested)
        else:
            OpenClawSandboxManager(config_path=path, profile="case", tokenless=requested, headroom=requested).configure(
                spec
            )
    assert path.read_text(encoding="utf-8") == original
    assert not spec.workspace_root.exists()
    assert not (path.parent / "extensions").exists()
