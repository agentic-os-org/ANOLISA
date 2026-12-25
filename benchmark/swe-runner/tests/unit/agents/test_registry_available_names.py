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

"""Regression tests for consistent agent availability across registry entry points."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from swe_runner.agents import registry
from swe_runner.agents.lifecycle import AgentAdapter, PreparedAgentRun
from swe_runner.common.models import AgentResult, Settings, SWEInstance


class _FakeAdapter(AgentAdapter):
    @property
    def name(self) -> str:
        return "fake"

    def prepare(self, instance: SWEInstance, settings: Settings) -> PreparedAgentRun:
        raise NotImplementedError

    def run(self, prepared: PreparedAgentRun) -> AgentResult:
        raise NotImplementedError


_ADAPTER_SOURCE = """\
from swe_runner.agents.lifecycle import AgentAdapter
from swe_runner.agents.registry import register_agent
class TempAdapter(AgentAdapter):
    name = "{agent_name}"
    def prepare(self, instance, settings):
        raise NotImplementedError
    def run(self, prepared):
        raise NotImplementedError
register_agent("{agent_name}", TempAdapter)
"""

_REGISTRATION_SOURCE = """\
from swe_runner.agents.registry import AgentDescriptor, register_agent_descriptor
register_agent_descriptor(AgentDescriptor(name="{agent_name}", adapter_module="{package}.adapter"))
"""


def _isolate_registries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "AGENT_DESCRIPTOR_REGISTRY", {})
    monkeypatch.setattr(registry, "ADAPTER_REGISTRY", {})
    monkeypatch.setattr(registry, "_ADAPTER_MODULES", {})
    monkeypatch.setattr(registry, "_AGENT_MODULES", {})
    monkeypatch.setattr(registry, "_LOADED_AGENT_MODULES", set())


def _write_package(tmp_path: Path, package: str, files: dict[str, str]) -> None:
    package_dir = tmp_path / package
    package_dir.mkdir()
    (package_dir / "__init__.py").write_text("", encoding="utf-8")
    for filename, source in files.items():
        (package_dir / filename).write_text(source, encoding="utf-8")


def test_descriptor_only_agent_is_not_listed_or_known(monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_registries(monkeypatch)
    registry.register_agent_descriptor(
        registry.AgentDescriptor(
            name="metadata-only-agent",
            required_binaries=("metadata-cli",),
            supported_run_options=("tokenless",),
        )
    )
    assert registry.list_available_agent_names() == ()
    assert registry.is_known_agent("metadata-only-agent") is False
    assert "Available agents: (none)" in registry.format_unknown_agent_error("metadata-only-agent")
    with pytest.raises(KeyError, match="Unknown agent 'metadata-only-agent'"):
        registry.get_agent("metadata-only-agent")
    with pytest.raises(KeyError, match="Unknown agent 'metadata-only-agent'"):
        registry.validate_agent_run_options("metadata-only-agent", ())
    assert registry.agent_supports_run_option("metadata-only-agent", "tokenless") is True
    assert registry.iter_required_binaries("metadata-only-agent") == ("metadata-cli",)

    registry.register_agent_descriptor(registry.AgentDescriptor(name="metadata-only-agent", adapter_cls=_FakeAdapter))
    assert registry.list_available_agent_names() == ("metadata-only-agent",)
    assert isinstance(registry.get_agent("metadata-only-agent"), _FakeAdapter)


def test_adapter_sources_are_listed_and_loadable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate_registries(monkeypatch)
    _write_package(tmp_path, "module_agent_pkg", {"adapter.py": _ADAPTER_SOURCE.format(agent_name="module-agent")})
    _write_package(
        tmp_path, "direct_agent_pkg", {"adapter.py": _ADAPTER_SOURCE.format(agent_name="direct-module-agent")}
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    registry.register_agent_descriptor(registry.AgentDescriptor(name="adapter-cls-agent", adapter_cls=_FakeAdapter))
    registry.register_agent_descriptor(
        registry.AgentDescriptor(name="module-agent", adapter_module="module_agent_pkg.adapter")
    )
    registry.AGENT_DESCRIPTOR_REGISTRY["direct-cls-agent"] = registry.AgentDescriptor(
        name="direct-cls-agent", adapter_cls=_FakeAdapter
    )
    registry.AGENT_DESCRIPTOR_REGISTRY["direct-module-agent"] = registry.AgentDescriptor(
        name="direct-module-agent", adapter_module="direct_agent_pkg.adapter"
    )
    expected = ("adapter-cls-agent", "direct-cls-agent", "direct-module-agent", "module-agent")
    assert registry.list_available_agent_names() == expected
    assert all(registry.is_known_agent(name) for name in expected)
    assert isinstance(registry.get_agent("adapter-cls-agent"), _FakeAdapter)
    assert isinstance(registry.get_agent("direct-cls-agent"), _FakeAdapter)
    assert registry.get_agent("module-agent").name == "module-agent"
    assert registry.get_agent("direct-module-agent").name == "direct-module-agent"


def test_lazy_agent_sources_are_listed_and_loadable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate_registries(monkeypatch)
    _write_package(tmp_path, "legacy_agent_pkg", {"adapter.py": _ADAPTER_SOURCE.format(agent_name="legacy-agent")})
    _write_package(
        tmp_path,
        "lazy_agent_pkg",
        {
            "registration.py": _REGISTRATION_SOURCE.format(agent_name="lazy-agent", package="lazy_agent_pkg"),
            "adapter.py": _ADAPTER_SOURCE.format(agent_name="lazy-agent"),
        },
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setitem(registry._ADAPTER_MODULES, "legacy-agent", "legacy_agent_pkg.adapter")
    monkeypatch.setitem(registry._AGENT_MODULES, "lazy-agent", "lazy_agent_pkg.registration")

    assert registry.list_available_agent_names() == ("lazy-agent", "legacy-agent")
    assert all(registry.is_known_agent(name) for name in ("legacy-agent", "lazy-agent"))
    assert registry.get_agent("legacy-agent").name == "legacy-agent"
    assert registry.get_agent("lazy-agent").name == "lazy-agent"
    assert registry.list_available_agent_names() == ("lazy-agent", "legacy-agent")


def test_broken_legacy_adapter_module_errors_are_clear(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate_registries(monkeypatch)
    monkeypatch.setitem(registry._ADAPTER_MODULES, "missing-module-agent", "no_such_module_xyz.adapter")
    assert registry.is_known_agent("missing-module-agent") is True
    with pytest.raises(ModuleNotFoundError):
        registry.get_agent("missing-module-agent")
    _write_package(tmp_path, "empty_agent_pkg", {"adapter.py": "VALUE = 1\n"})
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setitem(registry._ADAPTER_MODULES, "empty-module-agent", "empty_agent_pkg.adapter")
    with pytest.raises(KeyError) as exc_info:
        registry.get_agent("empty-module-agent")
    assert "registered but did not provide an adapter class" in str(exc_info.value)
    assert "Unknown agent" not in str(exc_info.value)


def test_available_names_match_known_agent_and_error_message(monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_registries(monkeypatch)
    monkeypatch.setitem(registry._ADAPTER_MODULES, "cosh", "swe_runner.agents.cosh.adapter")
    monkeypatch.setitem(registry._ADAPTER_MODULES, "openclaw", "swe_runner.agents.openclaw.adapter")
    monkeypatch.setitem(registry._AGENT_MODULES, "cosh", "swe_runner.agents.cosh.registration")
    monkeypatch.setitem(registry._AGENT_MODULES, "openclaw", "swe_runner.agents.openclaw.registration")
    monkeypatch.setitem(registry._ADAPTER_MODULES, "lazy-a", "lazy.a")
    monkeypatch.setitem(registry._AGENT_MODULES, "lazy-b", "lazy.b")
    monkeypatch.setitem(registry.ADAPTER_REGISTRY, "adapter-c", _FakeAdapter)
    monkeypatch.setitem(registry.ADAPTER_REGISTRY, "cosh", _FakeAdapter)
    registry.register_agent_descriptor(registry.AgentDescriptor(name="descriptor-d"))
    registry.register_agent_descriptor(registry.AgentDescriptor(name="descriptor-e", adapter_module="descriptor.e"))
    registry.register_agent_descriptor(registry.AgentDescriptor(name="descriptor-f", adapter_cls=_FakeAdapter))

    expected = ("adapter-c", "cosh", "descriptor-e", "descriptor-f", "lazy-a", "lazy-b", "openclaw")
    assert registry.list_available_agent_names() == expected
    assert all(registry.is_known_agent(name) for name in expected)
    assert registry.is_known_agent("descriptor-d") is False
    assert registry.format_unknown_agent_error("missing") == (
        f"Unknown agent 'missing'. Available agents: {', '.join(expected)}"
    )


def _build_run_settings(tmp_path: Path, agent: str) -> Settings:
    from swe_runner import cli_commands

    return cli_commands.build_run_settings(
        agent=agent,
        subset="lite",
        split="test",
        output=tmp_path,
        timeout=60,
        step_limit=0,
        slice_range=None,
        filter_regex=None,
        instance_id=None,
        workers=1,
        docker_pull_registry=None,
        use_skill=False,
        tokenless=False,
        per_case_prompt=False,
    )


def test_cli_help_and_run_settings_agree_for_descriptor_only_agent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_registries(monkeypatch)
    registry.register_agent_descriptor(
        registry.AgentDescriptor(name="metadata-only-agent", required_binaries=("metadata-cli",))
    )
    registry.register_agent_descriptor(registry.AgentDescriptor(name="runnable-agent", adapter_cls=_FakeAdapter))
    for module_name in ("datasets", "swebench"):
        if importlib.util.find_spec(module_name) is None:
            monkeypatch.setitem(sys.modules, module_name, types.ModuleType(module_name))
    from swe_runner import cli, cli_commands

    assert cli._agent_help() == "Agent name. Available: runnable-agent"
    with pytest.raises(cli_commands.CommandUsageError, match="Unknown agent 'metadata-only-agent'"):
        _build_run_settings(tmp_path, "metadata-only-agent")
    assert _build_run_settings(tmp_path, "runnable-agent").agent.name == "runnable-agent"
