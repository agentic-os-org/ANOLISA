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

"""Offline regression tests ensuring Docker clients are closed on sandbox failure and teardown."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from ce_runner import sandbox_helpers


@dataclass(frozen=True)
class _FrozenContainerHandle:
    container: object
    host_port: int
    run_id: str
    sandbox_url: str


def _wire_sandbox(
    monkeypatch: pytest.MonkeyPatch,
    *,
    attach_container_client: bool = True,
    handle_factory=None,
    client_close_attr: object = "callable",
) -> SimpleNamespace:
    events: list[tuple[str, tuple[object, ...], dict[str, object]]] = []
    failures: dict[str, BaseException] = {}
    warnings: list[str] = []

    def action(name: str, result: object = None):
        def called(*args: object, **kwargs: object) -> object:
            events.append((name, args, kwargs))
            if name in failures:
                raise failures[name]
            return result

        return called

    container_attrs: dict[str, object] = {
        "stop": action("stop"),
        "remove": action("remove"),
    }
    container = SimpleNamespace(**container_attrs)

    client_attrs: dict[str, object] = {
        "containers": SimpleNamespace(run=action("create", container)),
    }
    if client_close_attr == "callable":
        client_attrs["close"] = action("close")
    elif client_close_attr != "omit":
        client_attrs["close"] = client_close_attr
    client = SimpleNamespace(**client_attrs)

    if attach_container_client:
        container.client = client

    def make_handle(**kwargs: object) -> object:
        events.append(("handle", (), kwargs))
        if "handle" in failures:
            raise failures["handle"]
        if handle_factory is not None:
            return handle_factory(**kwargs)
        return SimpleNamespace(**kwargs)

    docker_mod = ModuleType("docker")
    docker_mod.from_env = lambda: client
    claw_eval_pkg = ModuleType("claw_eval")
    claw_eval_pkg.__path__ = []
    claw_runner_pkg = ModuleType("claw_eval.runner")
    claw_runner_pkg.__path__ = []
    sandbox_runner_mod = ModuleType("claw_eval.runner.sandbox_runner")
    sandbox_runner_mod.ContainerHandle = make_handle

    monkeypatch.setitem(sys.modules, "docker", docker_mod)
    monkeypatch.setitem(sys.modules, "claw_eval", claw_eval_pkg)
    monkeypatch.setitem(sys.modules, "claw_eval.runner", claw_runner_pkg)
    monkeypatch.setitem(
        sys.modules, "claw_eval.runner.sandbox_runner", sandbox_runner_mod
    )
    monkeypatch.setattr(sandbox_helpers, "log", warnings.append)
    monkeypatch.setattr(sandbox_helpers, "_wait_healthy", action("health"))
    monkeypatch.setattr(sandbox_helpers, "_probe_exec", action("probe"))
    monkeypatch.setattr(sandbox_helpers.time, "sleep", action("sleep"))

    return SimpleNamespace(
        client=client,
        container=container,
        events=events,
        failures=failures,
        warnings=warnings,
    )


@pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt])
def test_containers_run_failure_closes_client_and_propagates_error(
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[BaseException],
) -> None:
    env = _wire_sandbox(monkeypatch)
    failure = error_type("docker run failed")
    env.failures["create"] = failure

    with pytest.raises(error_type) as raised:
        sandbox_helpers.start_sandbox_container("claw-eval-agent:latest", "trial-1", 9200)

    assert raised.value is failure
    assert [name for name, _, _ in env.events] == ["create", "close"]


@pytest.mark.parametrize(
    "close_error",
    [OSError("socket already closed"), KeyboardInterrupt("interrupted during close")],
)
def test_containers_run_failure_close_error_never_masks_primary_error(
    monkeypatch: pytest.MonkeyPatch,
    close_error: BaseException,
) -> None:
    env = _wire_sandbox(monkeypatch)
    primary = RuntimeError("image pull failed")
    env.failures["create"] = primary
    env.failures["close"] = close_error

    with pytest.raises(RuntimeError) as raised:
        sandbox_helpers.start_sandbox_container("claw-eval-agent:latest", "trial-2", 9200)

    assert raised.value is primary
    assert [name for name, _, _ in env.events] == ["create", "close"]
    assert any(str(close_error) in msg for msg in env.warnings)


@pytest.mark.parametrize("stage", ["health", "probe", "handle"])
@pytest.mark.parametrize("error_type", [TimeoutError, KeyboardInterrupt])
def test_post_start_failure_stops_removes_and_closes_client(
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    error_type: type[BaseException],
) -> None:
    # Stub container intentionally omits `.client` so start_sandbox_container
    # must pass `client=client` explicitly into `_release_container`.
    env = _wire_sandbox(monkeypatch, attach_container_client=False)
    failure = error_type(f"{stage} failed")
    env.failures[stage] = failure

    with pytest.raises(error_type) as raised:
        sandbox_helpers.start_sandbox_container("claw-eval-agent:latest", "trial-3", 9200)

    assert raised.value is failure
    names = [name for name, _, _ in env.events]
    assert names[-4:] == ["stop", "remove", "sleep", "close"]


@pytest.mark.parametrize("cleanup_error_type", [RuntimeError, KeyboardInterrupt])
def test_post_start_failure_closes_client_even_when_stop_and_remove_fail(
    monkeypatch: pytest.MonkeyPatch,
    cleanup_error_type: type[BaseException],
) -> None:
    env = _wire_sandbox(monkeypatch, attach_container_client=False)
    primary = TimeoutError("health timed out")
    env.failures["health"] = primary
    env.failures["stop"] = cleanup_error_type("stop exploded")
    env.failures["remove"] = cleanup_error_type("remove exploded")

    with pytest.raises(TimeoutError) as raised:
        sandbox_helpers.start_sandbox_container("claw-eval-agent:latest", "trial-4", 9200)

    assert raised.value is primary
    assert [name for name, _, _ in env.events] == [
        "create",
        "health",
        "stop",
        "remove",
        "close",
    ]
    assert any("stop exploded" in msg for msg in env.warnings)
    assert any("remove exploded" in msg for msg in env.warnings)


def test_stop_sandbox_container_closes_client_for_frozen_handle_and_container_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _wire_sandbox(
        monkeypatch,
        attach_container_client=True,
        handle_factory=_FrozenContainerHandle,
    )

    handle = sandbox_helpers.start_sandbox_container(
        "claw-eval-agent:latest", "trial-frozen", 9200
    )
    assert isinstance(handle, _FrozenContainerHandle)
    assert [name for name, _, _ in env.events] == ["create", "health", "probe", "handle"]

    sandbox_helpers.stop_sandbox_container(handle)

    assert [name for name, _, _ in env.events] == [
        "create",
        "health",
        "probe",
        "handle",
        "stop",
        "remove",
        "sleep",
        "close",
    ]


def test_stop_sandbox_container_closes_client_across_handle_and_stub_shapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Start + stop where stub container lacks `.client` (mutable handle).
    env = _wire_sandbox(monkeypatch, attach_container_client=False)
    handle = sandbox_helpers.start_sandbox_container(
        "claw-eval-agent:latest", "trial-mutable", 9200
    )
    sandbox_helpers.stop_sandbox_container(handle)
    assert [name for name, _, _ in env.events][-4:] == ["stop", "remove", "sleep", "close"]

    # 2. Direct stop with container.client only.
    env_container_ref = _wire_sandbox(monkeypatch, attach_container_client=True)
    sandbox_helpers.stop_sandbox_container(
        SimpleNamespace(container=env_container_ref.container, run_id="trial-c")
    )
    assert [name for name, _, _ in env_container_ref.events] == [
        "stop",
        "remove",
        "sleep",
        "close",
    ]

    # 3. Direct stop with explicit handle.client and no container.client.
    env_handle_ref = _wire_sandbox(monkeypatch, attach_container_client=False)
    sandbox_helpers.stop_sandbox_container(
        SimpleNamespace(
            container=env_handle_ref.container,
            run_id="trial-h",
            client=env_handle_ref.client,
        )
    )
    assert [name for name, _, _ in env_handle_ref.events] == [
        "stop",
        "remove",
        "sleep",
        "close",
    ]

    # 4. Direct stop with a Mock handle wrapping a real/stub container.client.
    env_mock_handle = _wire_sandbox(monkeypatch, attach_container_client=True)
    mock_handle = Mock(container=env_mock_handle.container, run_id="trial-mock")
    sandbox_helpers.stop_sandbox_container(mock_handle)
    assert [name for name, _, _ in env_mock_handle.events] == [
        "stop",
        "remove",
        "sleep",
        "close",
    ]


@pytest.mark.parametrize("stage", ["stop", "remove", "sleep"])
@pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt])
def test_stop_sandbox_container_always_closes_client_on_teardown_errors(
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    error_type: type[BaseException],
) -> None:
    env = _wire_sandbox(monkeypatch, attach_container_client=True)
    failure = error_type(f"{stage} failed")
    env.failures[stage] = failure
    handle = SimpleNamespace(container=env.container, run_id="trial-err")

    if error_type is KeyboardInterrupt or stage == "sleep":
        with pytest.raises(error_type) as raised:
            sandbox_helpers.stop_sandbox_container(handle)
        assert raised.value is failure
    else:
        sandbox_helpers.stop_sandbox_container(handle)

    names = [name for name, _, _ in env.events]
    assert names[-1] == "close"
    assert names.count("close") == 1
    assert "stop" in names and "remove" in names


def test_close_exception_is_logged_without_crashing_teardown_or_masking_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Normal teardown where client.close() raises Exception -> logged, no crash.
    env_ok = _wire_sandbox(monkeypatch, attach_container_client=True)
    env_ok.failures["close"] = RuntimeError("close pool error")
    sandbox_helpers.stop_sandbox_container(
        SimpleNamespace(container=env_ok.container, run_id="trial-close-warn")
    )
    assert [name for name, _, _ in env_ok.events] == ["stop", "remove", "sleep", "close"]
    assert any(
        "close_docker_client(trial-close-warn)" in msg and "close pool error" in msg
        for msg in env_ok.warnings
    )

    # 2. Teardown interrupted by KeyboardInterrupt AND client.close() also raises.
    for close_err in (RuntimeError("close secondary"), KeyboardInterrupt("close kb")):
        env_kb = _wire_sandbox(monkeypatch, attach_container_client=True)
        primary_kb = KeyboardInterrupt("stop interrupted")
        env_kb.failures["stop"] = primary_kb
        env_kb.failures["close"] = close_err
        with pytest.raises(KeyboardInterrupt) as raised:
            sandbox_helpers.stop_sandbox_container(
                SimpleNamespace(container=env_kb.container, run_id="trial-kb")
            )
        assert raised.value is primary_kb
        assert [name for name, _, _ in env_kb.events][-1] == "close"
        assert any(str(close_err) in msg for msg in env_kb.warnings)

    # 3. Startup failure where client.close() raises -> startup error remains primary.
    env_start = _wire_sandbox(monkeypatch, attach_container_client=True)
    primary_start = TimeoutError("probe failed")
    env_start.failures["probe"] = primary_start
    env_start.failures["close"] = RuntimeError("close failed on startup cleanup")
    with pytest.raises(TimeoutError) as raised:
        sandbox_helpers.start_sandbox_container(
            "claw-eval-agent:latest", "trial-start-close", 9200
        )
    assert raised.value is primary_start
    assert [name for name, _, _ in env_start.events][-1] == "close"
    assert any("close failed on startup cleanup" in msg for msg in env_start.warnings)


@pytest.mark.parametrize("close_attr", ["omit", None, "not-callable"])
def test_stub_clients_without_callable_close_remain_compatible(
    monkeypatch: pytest.MonkeyPatch,
    close_attr: object,
) -> None:
    env = _wire_sandbox(
        monkeypatch,
        attach_container_client=False,
        client_close_attr=close_attr,
    )
    # Helper directly accepts None and stubs without callable `.close`.
    sandbox_helpers._close_docker_client(None, "trial-stub")
    sandbox_helpers._close_docker_client(env.client, "trial-stub")

    # Full start + stop succeeds without errors or warnings.
    handle = sandbox_helpers.start_sandbox_container(
        "claw-eval-agent:latest", "trial-stub", 9200
    )
    sandbox_helpers.stop_sandbox_container(handle)
    assert [name for name, _, _ in env.events] == [
        "create",
        "health",
        "probe",
        "handle",
        "stop",
        "remove",
        "sleep",
    ]
    assert not any("close_docker_client" in msg for msg in env.warnings)

    # Creation failure and post-start failure remain clean with non-closable stubs.
    env_fail = _wire_sandbox(
        monkeypatch,
        attach_container_client=False,
        client_close_attr=close_attr,
    )
    env_fail.failures["create"] = RuntimeError("create boom")
    with pytest.raises(RuntimeError, match="create boom"):
        sandbox_helpers.start_sandbox_container(
            "claw-eval-agent:latest", "trial-stub-fail", 9200
        )
    assert [name for name, _, _ in env_fail.events] == ["create"]
