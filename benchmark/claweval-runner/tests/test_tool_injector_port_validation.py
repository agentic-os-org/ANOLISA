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

"""Offline regression tests for ToolInjector port/URL validation and rollback."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

from ce_runner.tool_injector import ToolInjector


def _write_openclaw_config(path: Path) -> str:
    payload = json.dumps({"agents": {"defaults": {"maxConcurrent": 4}, "list": []}, "mcp": {"servers": {}}})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")
    return payload


def _write_task_yaml(path: Path, task_id: str, services: list[dict[str, object]] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"task_id: {task_id}"]
    if services is not None:
        lines.append("services:")
        for svc in services:
            lines.append(f"  - name: {svc['name']}")
            if "port" in svc:
                lines.append(f"    port: {svc['port']}")
    lines.extend(["tools:", "  - name: demo_tool"])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _install_fake_claw_eval(monkeypatch: pytest.MonkeyPatch, runner_cls: type) -> None:
    modules = {
        "claw_eval": {},
        "claw_eval.config": {"SandboxConfig": lambda image="claw-eval-agent:latest": SimpleNamespace(image=image)},
        "claw_eval.models": {},
        "claw_eval.models.task": {"TaskDefinition": SimpleNamespace(from_yaml=lambda p: SimpleNamespace(path=p))},
        "claw_eval.runner": {},
        "claw_eval.runner.sandbox_runner": {"SandboxRunner": runner_cls},
    }
    for name, attrs in modules.items():
        mod = ModuleType(name)
        mod.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, mod)


@pytest.mark.parametrize("bad_offset", [-1, -50, True, False, "0", 1.5, None, 65535, 70000])
def test_configure_rejects_invalid_port_offset_before_side_effects(
    tmp_path: Path, bad_offset: object
) -> None:
    cfg = tmp_path / "openclaw.json"
    original = _write_openclaw_config(cfg)
    task = _write_task_yaml(tmp_path / "task.yaml", "T001_offset", [{"name": "cal", "port": 5001}])

    with (
        patch("ce_runner.tool_injector.subprocess.run") as mock_run,
        patch("ce_runner.tool_injector.init_config_defaults") as mock_defaults,
    ):
        with pytest.raises(ValueError, match="port_offset"):
            ToolInjector(cfg).configure(str(task), port_offset=bad_offset)  # type: ignore[arg-type]

    mock_run.assert_not_called()
    mock_defaults.assert_not_called()
    assert cfg.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    ("raw_port", "offset", "match"),
    [
        (65500, 50, "outside 1..65535"),
        (65536, 0, "outside 1..65535"),
        (0, 0, "outside 1..65535"),
        (-10, 50, "outside 1..65535"),
        ("true", 0, "integer 'port'"),
        ('"5001"', 0, "integer 'port'"),
    ],
)
def test_configure_rejects_invalid_or_overflowing_mock_service_port(
    tmp_path: Path, raw_port: object, offset: int, match: str
) -> None:
    cfg = tmp_path / "openclaw.json"
    original = _write_openclaw_config(cfg)
    task = _write_task_yaml(tmp_path / "task.yaml", "T002_mock_port", [{"name": "calendar", "port": raw_port}])

    with (
        patch("ce_runner.tool_injector.subprocess.run") as mock_run,
        patch("ce_runner.tool_injector.init_config_defaults") as mock_defaults,
    ):
        with pytest.raises(ValueError, match=match):
            ToolInjector(cfg).configure(str(task), port_offset=offset)

    mock_run.assert_not_called()
    mock_defaults.assert_not_called()
    assert cfg.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    "bad_url",
    [
        "", "   ", "http://localhost:20000\n--injected", "http://localhost:20000\r\nX-Test: 1",
        "http://localhost:20000\x00", "http://localhost:20000\t", " http://localhost:20000",
        "http://localhost:20000 ", "http://local host:20000", "ftp://localhost:20000",
        "file:///etc/passwd", "localhost:20000", "http://", "http://:20000",
        "http://localhost:0", "http://localhost:65536", "http://localhost:abc",
        "http://localhost:", "http://[::1]:", "http://[not-ipv6]:20000",
        "http://user:pass@localhost:20000", "http://localhost:20000?k=v",
        "http://localhost:20000#frag", "http://localhost\\evil:20000", 20000,
    ],
)
def test_configure_rejects_malformed_or_injected_sandbox_url(
    tmp_path: Path, bad_url: object
) -> None:
    cfg = tmp_path / "openclaw.json"
    original = _write_openclaw_config(cfg)
    task = _write_task_yaml(tmp_path / "task.yaml", "T003_url")

    with (
        patch("ce_runner.tool_injector.subprocess.run") as mock_run,
        patch("ce_runner.tool_injector.init_config_defaults") as mock_defaults,
    ):
        with pytest.raises(ValueError, match="sandbox_url"):
            ToolInjector(cfg).configure(str(task), sandbox_url=bad_url)  # type: ignore[arg-type]

    mock_run.assert_not_called()
    mock_defaults.assert_not_called()
    assert cfg.read_text(encoding="utf-8") == original


def test_configure_accepts_valid_http_https_ipv6_urls_and_rejects_newline_sibling(tmp_path: Path) -> None:
    cfg = tmp_path / "openclaw.json"
    _write_openclaw_config(cfg)
    task = _write_task_yaml(tmp_path / "task.yaml", "T004_valid_urls")

    injector = ToolInjector(cfg)
    with patch("ce_runner.tool_injector.subprocess.run"), patch("ce_runner.tool_injector.init_config_defaults"):
        for good_url in (
            "http://localhost:20000", "https://127.0.0.1:20443", "http://[::1]:20050", "http://localhost",
        ):
            assert injector.configure(str(task), port_offset=0, sandbox_url=good_url).sandbox_url == good_url
        with pytest.raises(ValueError, match="sandbox_url"):
            injector.configure(str(task), port_offset=0, sandbox_url="http://[::1]:20050\n")


def test_setup_parallel_workers_rejects_sandbox_host_port_overflow_above_65535(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[object] = []
    _install_fake_claw_eval(monkeypatch, type("_R", (), {"__init__": lambda self, _c: created.append(self)}))
    cfg = tmp_path / "openclaw.json"
    original = _write_openclaw_config(cfg)

    # 912 slots -> slot 911 gets sandbox_host_port = 20000 + 911 * 50 = 65550 > 65535.
    task_dir = tmp_path / "tasks"
    task_dir.mkdir()
    yamls = []
    for idx in range(912):
        p = task_dir / f"T{idx:04d}.yaml"
        p.write_text(f"task_id: T{idx:04d}\ntools: []\n", encoding="utf-8")
        yamls.append(str(p))

    with patch("ce_runner.tool_injector.init_config_defaults") as mock_defaults:
        with pytest.raises(ValueError, match="65550.*1\\.\\.65535"):
            ToolInjector(cfg).setup_parallel_workers(yamls, parallel=4)

    assert created == []
    mock_defaults.assert_not_called()
    assert cfg.read_text(encoding="utf-8") == original


def test_setup_parallel_workers_rejects_shifted_mock_service_port_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[object] = []
    _install_fake_claw_eval(monkeypatch, type("_R", (), {"__init__": lambda self, _c: created.append(self)}))
    cfg = tmp_path / "openclaw.json"
    original = _write_openclaw_config(cfg)
    t0 = _write_task_yaml(tmp_path / "t0.yaml", "T010_ok", [{"name": "cal", "port": 5001}])
    t1 = _write_task_yaml(tmp_path / "t1.yaml", "T011_overflow", [{"name": "mail", "port": 65500}])

    with patch("ce_runner.tool_injector.init_config_defaults") as mock_defaults:
        with pytest.raises(ValueError, match="65550.*1\\.\\.65535"):
            ToolInjector(cfg).setup_parallel_workers([str(t0), str(t1)], parallel=2)

    assert created == []
    mock_defaults.assert_not_called()
    assert cfg.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    ("slot0_port", "slot1_port", "expected_port"),
    [
        (20000, 5001, "20000"),  # slot 0 mock collides with slot 0 sandbox (20000)
        (5001, 19950, "20000"),  # slot 1 shifted mock (19950+50) collides with slot 0 sandbox (20000)
        (20050, 5001, "20050"),  # slot 0 mock (20050) collides with slot 1 sandbox (20050)
    ],
)
def test_setup_parallel_workers_rejects_mock_vs_sandbox_port_collisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slot0_port: int, slot1_port: int, expected_port: str
) -> None:
    created: list[object] = []
    _install_fake_claw_eval(monkeypatch, type("_R", (), {"__init__": lambda self, _c: created.append(self)}))
    cfg = tmp_path / "openclaw.json"
    original = _write_openclaw_config(cfg)
    t0 = _write_task_yaml(tmp_path / "t0.yaml", "T020_a", [{"name": "svc_a", "port": slot0_port}])
    t1 = _write_task_yaml(tmp_path / "t1.yaml", "T021_b", [{"name": "svc_b", "port": slot1_port}])

    with patch("ce_runner.tool_injector.init_config_defaults") as mock_defaults:
        with pytest.raises(ValueError, match=f"Port collision on {expected_port}"):
            ToolInjector(cfg).setup_parallel_workers([str(t0), str(t1)], parallel=2)

    assert created == []
    mock_defaults.assert_not_called()
    assert cfg.read_text(encoding="utf-8") == original


def test_setup_parallel_workers_rejects_cross_slot_and_same_slot_mock_collisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[object] = []
    _install_fake_claw_eval(monkeypatch, type("_R", (), {"__init__": lambda self, _c: created.append(self)}))
    cfg = tmp_path / "openclaw.json"
    original = _write_openclaw_config(cfg)

    t0 = _write_task_yaml(tmp_path / "t0.yaml", "T030_a", [{"name": "svc_a", "port": 5050}])
    t1 = _write_task_yaml(tmp_path / "t1.yaml", "T031_b", [{"name": "svc_b", "port": 5000}])
    t_dup = _write_task_yaml(
        tmp_path / "t_dup.yaml", "T032_same", [{"name": "svc_1", "port": 8100}, {"name": "svc_2", "port": 8100}]
    )

    injector = ToolInjector(cfg)
    with patch("ce_runner.tool_injector.init_config_defaults") as mock_defaults:
        with pytest.raises(ValueError, match="Port collision on 5050"):
            injector.setup_parallel_workers([str(t0), str(t1)], parallel=2)
        with pytest.raises(ValueError, match="Port collision on 8100"):
            injector.setup_parallel_workers([str(t_dup)], parallel=1)

    assert created == []
    mock_defaults.assert_not_called()
    assert cfg.read_text(encoding="utf-8") == original


def test_setup_parallel_workers_closes_runners_in_reverse_on_mid_setup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    attempt = {"count": 0}

    class _TrackedRunner:
        def __init__(self, _cfg: object) -> None:
            idx = attempt["count"]
            attempt["count"] += 1
            if idx == 2:
                raise RuntimeError("docker socket refused")
            self.idx = idx
            events.append(f"create:{idx}")

        def close(self) -> None:
            events.append(f"close:{self.idx}")

    _install_fake_claw_eval(monkeypatch, _TrackedRunner)
    cfg = tmp_path / "openclaw.json"
    original = _write_openclaw_config(cfg)
    tasks = [
        str(_write_task_yaml(tmp_path / f"t{i}.yaml", f"T04{i}", [{"name": f"s{i}", "port": 5001 + i}]))
        for i in range(3)
    ]

    with patch("ce_runner.tool_injector.init_config_defaults") as mock_defaults:
        with pytest.raises(RuntimeError, match="docker socket refused"):
            ToolInjector(cfg).setup_parallel_workers(tasks, parallel=3)

    assert events == ["create:0", "create:1", "close:1", "close:0"]
    mock_defaults.assert_not_called()
    assert cfg.read_text(encoding="utf-8") == original


def test_setup_parallel_workers_closes_runners_on_write_error_and_keyboard_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[str] = []
    logs: list[str] = []

    class _CloseFailOnSecond:
        counter = 0

        def __init__(self, _cfg: object) -> None:
            self.idx = _CloseFailOnSecond.counter
            _CloseFailOnSecond.counter += 1

        def close(self) -> None:
            closed.append(f"close:{self.idx}")
            if self.idx == 1:
                raise RuntimeError("close-error-must-not-mask")

    _install_fake_claw_eval(monkeypatch, _CloseFailOnSecond)
    cfg = tmp_path / "openclaw.json"
    original = _write_openclaw_config(cfg)
    t0 = _write_task_yaml(tmp_path / "t0.yaml", "T050_a", [{"name": "a", "port": 5101}])
    t1 = _write_task_yaml(tmp_path / "t1.yaml", "T051_b", [{"name": "b", "port": 5102}])

    injector = ToolInjector(cfg)
    with (
        patch("ce_runner.tool_injector.init_config_defaults"),
        patch("ce_runner.tool_injector.log", side_effect=logs.append),
        patch("ce_runner.tool_injector.atomic_write_config", side_effect=OSError("disk full")),
    ):
        with pytest.raises(OSError, match="disk full"):
            injector.setup_parallel_workers([str(t0), str(t1)], parallel=2)

    assert closed == ["close:1", "close:0"]
    assert any("close-error-must-not-mask" in line for line in logs)
    assert cfg.read_text(encoding="utf-8") == original

    client_closed: list[int] = []

    class _ClientOnlyRunner:
        counter = 0

        def __init__(self, _cfg: object) -> None:
            idx = _ClientOnlyRunner.counter
            _ClientOnlyRunner.counter += 1
            self._client = SimpleNamespace(close=lambda i=idx: client_closed.append(i))

    _install_fake_claw_eval(monkeypatch, _ClientOnlyRunner)
    with patch("ce_runner.tool_injector.init_config_defaults", side_effect=KeyboardInterrupt("ctrl-c")):
        with pytest.raises(KeyboardInterrupt, match="ctrl-c"):
            injector.setup_parallel_workers([str(t0), str(t1)], parallel=2)
    assert client_closed == [1, 0]
    assert cfg.read_text(encoding="utf-8") == original

    client_closed.clear()
    with patch("ce_runner.tool_injector.init_config_defaults"):
        setup = injector.setup_parallel_workers([str(t0), str(t1)], parallel=2)
    assert client_closed == []
    assert setup["task_slots"][str(t0)]["sandbox_host_port"] == 20000
    assert setup["task_slots"][str(t1)]["sandbox_host_port"] == 20050
