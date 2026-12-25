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

"""Agent descriptor registry.

This module is the single place where agent capabilities are discovered.
Adapter modules stay lazily imported so ``import swe_runner.agents`` remains
cheap.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from swe_runner.agents.lifecycle import AgentAdapter, PreparedAgentRun

MetadataCollectorFunc = Callable[[Mapping[str, object]], object]
InputManifestCollectorFunc = Callable[[PreparedAgentRun, Mapping[str, object]], object]
EnvironmentCheckFunc = Callable[..., None]


@dataclass(frozen=True)
class AgentDescriptor:
    """Declared capabilities for one external agent."""

    name: str
    adapter_cls: type[AgentAdapter] | None = None
    adapter_module: str | None = None
    required_binaries: tuple[str, ...] = field(default_factory=tuple)
    environment_checks: tuple[EnvironmentCheckFunc, ...] = field(default_factory=tuple)
    supported_run_options: tuple[str, ...] = field(default_factory=tuple)
    metadata_collectors: tuple[MetadataCollectorFunc, ...] = field(default_factory=tuple)
    input_manifest_collectors: tuple[InputManifestCollectorFunc, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        normalized_module = (
            self.adapter_module.strip()
            if isinstance(self.adapter_module, str) and self.adapter_module.strip()
            else None
        )
        object.__setattr__(self, "adapter_module", normalized_module)
        object.__setattr__(self, "required_binaries", _dedupe(self.required_binaries))
        object.__setattr__(self, "environment_checks", _dedupe(self.environment_checks))
        object.__setattr__(self, "supported_run_options", _dedupe(self.supported_run_options))
        object.__setattr__(self, "metadata_collectors", _dedupe(self.metadata_collectors))
        object.__setattr__(self, "input_manifest_collectors", _dedupe(self.input_manifest_collectors))

    def merged_with(self, other: AgentDescriptor) -> AgentDescriptor:
        """Merge another descriptor for the same agent name."""
        if self.name != other.name:
            raise ValueError(f"Cannot merge descriptors for different agents: {self.name} != {other.name}")
        return AgentDescriptor(
            name=self.name,
            adapter_cls=other.adapter_cls or self.adapter_cls,
            adapter_module=other.adapter_module or self.adapter_module,
            required_binaries=_dedupe((*self.required_binaries, *other.required_binaries)),
            environment_checks=_dedupe((*self.environment_checks, *other.environment_checks)),
            supported_run_options=_dedupe((*self.supported_run_options, *other.supported_run_options)),
            metadata_collectors=_dedupe((*self.metadata_collectors, *other.metadata_collectors)),
            input_manifest_collectors=_dedupe(
                (*self.input_manifest_collectors, *other.input_manifest_collectors)
            ),
        )


AGENT_DESCRIPTOR_REGISTRY: dict[str, AgentDescriptor] = {}
ADAPTER_REGISTRY: dict[str, type[AgentAdapter]] = {}

# Lazy-loading mapping: agent name -> descriptor module path.
_AGENT_MODULES: dict[str, str] = {
    "cosh": "swe_runner.agents.cosh.registration",
    "openclaw": "swe_runner.agents.openclaw.registration",
}

# Compatibility alias for code/tests that know the adapter module registry.
_ADAPTER_MODULES: dict[str, str] = {
    "cosh": "swe_runner.agents.cosh.adapter",
    "openclaw": "swe_runner.agents.openclaw.adapter",
}

_LOADED_AGENT_MODULES: set[str] = set()

TOKENLESS_RUN_OPTION = "tokenless"
HEADROOM_RUN_OPTION = "headroom"
BASE_CONFIG_RUN_OPTION = "base_config"
TEMPERATURE_RUN_OPTION = "temperature"
SEED_RUN_OPTION = "seed"

AGENT_RUN_OPTION_FLAGS: dict[str, str] = {
    TOKENLESS_RUN_OPTION: "--tokenless",
    HEADROOM_RUN_OPTION: "--headroom",
    BASE_CONFIG_RUN_OPTION: "--base-config",
    TEMPERATURE_RUN_OPTION: "--temperature",
    SEED_RUN_OPTION: "--seed",
}


def register_agent_descriptor(descriptor: AgentDescriptor) -> None:
    """Register all declared capabilities for one agent."""
    existing = AGENT_DESCRIPTOR_REGISTRY.get(descriptor.name)
    merged = existing.merged_with(descriptor) if existing is not None else descriptor
    AGENT_DESCRIPTOR_REGISTRY[descriptor.name] = merged

    if merged.adapter_module:
        _ADAPTER_MODULES[merged.name] = merged.adapter_module
    if merged.adapter_cls is not None:
        ADAPTER_REGISTRY[merged.name] = merged.adapter_cls


def register_agent(name: str, adapter_cls: type[AgentAdapter]) -> None:
    """Register an external agent adapter class with the given CLI name."""
    register_agent_descriptor(
        AgentDescriptor(
            name=name,
            adapter_cls=adapter_cls,
            adapter_module=_ADAPTER_MODULES.get(name),
        )
    )


def _available_agent_names() -> set[str]:
    """Return names of built-in and registered runnable agents.

    Covers every source ``get_agent()`` can resolve an adapter from; descriptor-only
    registrations are excluded. Lazy module paths are trusted and fail on import.
    """
    names = {*_ADAPTER_MODULES, *_AGENT_MODULES, *ADAPTER_REGISTRY}
    names.update(
        name
        for name, descriptor in AGENT_DESCRIPTOR_REGISTRY.items()
        if descriptor.adapter_cls is not None or descriptor.adapter_module is not None
    )
    return names


def is_known_agent(name: str) -> bool:
    """Return whether *name* identifies a built-in or registered runnable agent."""
    return name in _available_agent_names()


def format_unknown_agent_error(name: str) -> str:
    """Format a consistent error message for an unrecognized agent name."""
    available = ", ".join(sorted(_available_agent_names())) or "(none)"
    return f"Unknown agent '{name}'. Available agents: {available}"


def get_agent(name: str, **kwargs: Any) -> AgentAdapter:
    """Get an external agent adapter instance by CLI name."""
    if name not in ADAPTER_REGISTRY:
        _load_agent_descriptor(name)
        _sync_adapter_registry_from_descriptor(name)

    if name not in ADAPTER_REGISTRY:
        descriptor = AGENT_DESCRIPTOR_REGISTRY.get(name)
        adapter_module = _ADAPTER_MODULES.get(name) or (descriptor.adapter_module if descriptor else None)
        if adapter_module is not None:
            importlib.import_module(adapter_module)
            _sync_adapter_registry_from_descriptor(name)

    if name not in ADAPTER_REGISTRY:
        if is_known_agent(name):
            raise KeyError(f"Agent '{name}' is registered but did not provide an adapter class")
        raise KeyError(format_unknown_agent_error(name))
    return ADAPTER_REGISTRY[name](**kwargs)


def get_agent_descriptor(name: str) -> AgentDescriptor | None:
    """Return the descriptor for one agent, importing its registration module if needed.

    Descriptor-only registrations are returned too; use ``is_known_agent()`` for runnability.
    """
    _load_agent_descriptor(name)
    return AGENT_DESCRIPTOR_REGISTRY.get(name)


def list_available_agent_names() -> tuple[str, ...]:
    """Return known agent names without importing heavyweight adapter modules."""
    return tuple(sorted(_available_agent_names()))


def agent_supports_run_option(agent_name: str, option_name: str) -> bool:
    """Return whether an agent declares support for a named run option.

    Capability query over descriptors, including descriptor-only registrations.
    """
    descriptor = get_agent_descriptor(agent_name)
    return descriptor is not None and option_name in descriptor.supported_run_options


def requested_agent_run_options(
    *,
    tokenless: bool = False,
    headroom: bool = False,
    base_config: object | None = None,
    temperature: object | None = None,
    seed: object | None = None,
) -> tuple[str, ...]:
    """Return agent-specific run option names explicitly requested by a caller."""
    requested: list[str] = []
    if tokenless:
        requested.append(TOKENLESS_RUN_OPTION)
    if headroom:
        requested.append(HEADROOM_RUN_OPTION)
    if base_config is not None:
        requested.append(BASE_CONFIG_RUN_OPTION)
    if temperature is not None:
        requested.append(TEMPERATURE_RUN_OPTION)
    if seed is not None:
        requested.append(SEED_RUN_OPTION)
    return tuple(requested)


def format_unsupported_run_option_error(agent_name: str, option_name: str) -> str:
    """Format a consistent error message for an unsupported agent run option."""
    flag = AGENT_RUN_OPTION_FLAGS.get(option_name, f"--{option_name.replace('_', '-')}")
    return f"{flag} is not supported by agent '{agent_name}'"


def validate_agent_run_options(agent_name: str, requested_options: Iterable[str]) -> None:
    """Validate that *agent_name* is known and declares support for every requested run option.

    Raises:
        KeyError: if *agent_name* is not a known runnable agent.
        ValueError: if *agent_name* does not declare support for a requested run option.
    """
    descriptor = get_agent_descriptor(agent_name)
    _sync_adapter_registry_from_descriptor(agent_name)
    if not is_known_agent(agent_name):
        raise KeyError(format_unknown_agent_error(agent_name))

    supported_options = descriptor.supported_run_options if descriptor is not None else ()
    for option_name in _dedupe(requested_options):
        if option_name not in supported_options:
            raise ValueError(format_unsupported_run_option_error(agent_name, option_name))


def iter_required_binaries(agent_name: str) -> tuple[str, ...]:
    """Return CLI binaries required by one agent descriptor, including descriptor-only ones."""
    descriptor = get_agent_descriptor(agent_name)
    if descriptor is None:
        return ()
    return descriptor.required_binaries


def iter_environment_checks(agent_name: str) -> tuple[EnvironmentCheckFunc, ...]:
    """Return environment checks declared by one agent descriptor, including descriptor-only ones."""
    descriptor = get_agent_descriptor(agent_name)
    if descriptor is None:
        return ()
    return descriptor.environment_checks


def iter_metadata_collectors() -> tuple[MetadataCollectorFunc, ...]:
    """Return metadata collectors declared by registered agent descriptors."""
    _load_all_agent_descriptors()
    collectors: list[MetadataCollectorFunc] = []
    for descriptor in AGENT_DESCRIPTOR_REGISTRY.values():
        collectors.extend(descriptor.metadata_collectors)
    return _dedupe(collectors)


def iter_input_manifest_collectors() -> tuple[InputManifestCollectorFunc, ...]:
    """Return input manifest collectors declared by registered agent descriptors."""
    _load_all_agent_descriptors()
    collectors: list[InputManifestCollectorFunc] = []
    for descriptor in AGENT_DESCRIPTOR_REGISTRY.values():
        collectors.extend(descriptor.input_manifest_collectors)
    return _dedupe(collectors)


def _load_all_agent_descriptors() -> None:
    for name in tuple(_AGENT_MODULES):
        _load_agent_descriptor(name)


def _load_agent_descriptor(name: str) -> None:
    module_name = _AGENT_MODULES.get(name)
    if module_name is None or module_name in _LOADED_AGENT_MODULES:
        return
    importlib.import_module(module_name)
    _LOADED_AGENT_MODULES.add(module_name)


def _sync_adapter_registry_from_descriptor(name: str) -> None:
    descriptor = AGENT_DESCRIPTOR_REGISTRY.get(name)
    if descriptor is not None and descriptor.adapter_cls is not None:
        ADAPTER_REGISTRY[name] = descriptor.adapter_cls


def _dedupe[T](items: Iterable[T]) -> tuple[T, ...]:
    seen_hashable: set[Any] = set()
    seen_unhashable: list[T] = []
    result: list[T] = []
    for item in items:
        try:
            hash(item)
        except TypeError:
            if any(existing == item for existing in seen_unhashable):
                continue
            seen_unhashable.append(item)
            result.append(item)
        else:
            if item in seen_hashable:
                continue
            seen_hashable.add(item)
            result.append(item)
    return tuple(result)
