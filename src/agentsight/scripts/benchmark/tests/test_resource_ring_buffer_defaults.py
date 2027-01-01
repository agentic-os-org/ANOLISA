"""The resource runner must record the ring buffer default AgentSight applies."""

from __future__ import annotations

import re
import sys
import types
from pathlib import Path
from types import SimpleNamespace

try:
    import fcntl  # noqa: F401
except ImportError:  # pragma: no cover - Windows test host
    fcntl = types.ModuleType("fcntl")
    fcntl.LOCK_EX = 1
    fcntl.LOCK_NB = 2
    fcntl.flock = lambda *_args, **_kwargs: None
    sys.modules["fcntl"] = fcntl

SINGLE_RUN = Path(__file__).parents[1] / "single_run"
sys.path.insert(0, str(SINGLE_RUN))
import check_resource_limits
import resource_run


def _args(**overrides):
    values = {
        "connection_capacity": 2,
        "ring_buffer_mb": None,
        "cpu_budget_percent": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_default_matches_the_resource_gate_expectation():
    assert (
        resource_run.DEFAULT_RING_BUFFER_MB
        == check_resource_limits.EXPECTED_SETTINGS["ring_buffer_mb"]
    )


def test_default_matches_the_rust_config_default():
    config_rs = Path(__file__).parents[3] / "src" / "config.rs"
    match = re.search(
        r"pub const DEFAULT_RING_BUFFER_MB: usize = (\d+);",
        config_rs.read_text(encoding="utf-8"),
    )
    assert match, "DEFAULT_RING_BUFFER_MB not found in config.rs"
    assert int(match.group(1)) == resource_run.DEFAULT_RING_BUFFER_MB


def test_missing_ring_buffer_resolves_to_the_agent_default():
    config = {"runtime_limits": {}}
    resource_run.apply_runtime_limits(config, _args())
    assert config["runtime_limits"]["ring_buffer_mb"] == resource_run.DEFAULT_RING_BUFFER_MB
    assert config["runtime_limits"]["connection_capacity"] == 2
    assert config["runtime_limits"]["cpu_budget_percent"] == 25


def test_explicit_ring_buffer_in_config_is_preserved():
    config = {"runtime_limits": {"ring_buffer_mb": 32, "cpu_budget_percent": 50}}
    resource_run.apply_runtime_limits(config, _args())
    assert config["runtime_limits"]["ring_buffer_mb"] == 32
    assert config["runtime_limits"]["cpu_budget_percent"] == 50


def test_cli_ring_buffer_overrides_the_config():
    config = {"runtime_limits": {"ring_buffer_mb": 32}}
    resource_run.apply_runtime_limits(config, _args(ring_buffer_mb=16))
    assert config["runtime_limits"]["ring_buffer_mb"] == 16


def test_missing_runtime_limits_section_is_created():
    config = {}
    resource_run.apply_runtime_limits(config, _args(connection_capacity=4))
    assert config["runtime_limits"] == {
        "connection_capacity": 4,
        "ring_buffer_mb": resource_run.DEFAULT_RING_BUFFER_MB,
        "cpu_budget_percent": 25,
    }
