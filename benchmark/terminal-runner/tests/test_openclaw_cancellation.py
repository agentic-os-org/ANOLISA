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

"""Exercise Harbor cancellation with the real streaming worker and a local child."""

import asyncio
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest


def _agent(runner: Any) -> Any:
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "cancel"
    agent._harbor_container_id = "fixture"
    return agent


@pytest.mark.parametrize(
    ("retry", "cancel_again", "setup"),
    [(False, False, False), (True, False, False), (False, True, False), (False, False, True)],
    ids=["initial", "retry", "repeated-cancel", "setup"],
)
def test_cancellation_stops_openclaw_before_returning(
    runner: Any, tmp_path: Path, retry: bool, cancel_again: bool, setup: bool
) -> None:
    agent = _agent(runner)
    run = agent._sync_run_openclaw
    exited = threading.Event()
    calls = 0
    # Only the test can release the child after cancellation. The deadline
    # bounds the fixture even if the test itself fails.
    child = """
import sys, time
from pathlib import Path

root = Path(sys.argv[1])
print("working", flush=True)
(root / "ready").touch()
deadline = time.monotonic() + 6
while not (root / "released").exists() and time.monotonic() < deadline:
    time.sleep(0.01)
(root / "finished").touch()
"""

    def invoke(cmd: list[str], *args: Any, **kwargs: Any) -> tuple[int, str, str]:
        nonlocal calls
        calls += 1
        if setup:
            assert cmd == ["openclaw", "--version"]
        if retry and calls == 1:
            return -9, "", "no stdout for 1s (likely API hang)"
        try:
            return run([sys.executable, "-c", child, str(tmp_path)], *args, **kwargs)
        finally:
            exited.set()

    agent._sync_run_openclaw = invoke

    async def trial() -> None:
        if setup:
            agent._detect_harbor_container = AsyncMock(return_value="fixture")
            task = asyncio.create_task(agent.setup(SimpleNamespace(environment_name="fixture")))
        else:
            task = asyncio.create_task(agent.run("fixture", object(), SimpleNamespace()))
        try:
            for _ in range(400):
                if (tmp_path / "ready").exists():
                    break
                if task.done():
                    await task
                await asyncio.sleep(0.01)
            assert (tmp_path / "ready").exists()
            task.cancel()
            if cancel_again:
                await asyncio.sleep(0)  # A second cancellation during cleanup.
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert exited.is_set()
        finally:
            (tmp_path / "released").touch()

    asyncio.run(trial())
    assert calls == (2 if retry else 1)
    assert not (tmp_path / "finished").exists()


def test_cancel_queued_trial_does_not_wait_for_an_executor_slot(runner: Any) -> None:
    agent = _agent(runner)
    called = threading.Event()
    release = threading.Event()

    def invoke(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        called.set()
        return 1, "", "unexpected invocation"

    agent._sync_run_openclaw = invoke

    async def trial() -> None:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        busy = loop.run_in_executor(None, release.wait, 5)
        try:
            task = asyncio.create_task(
                agent.run("fixture", object(), SimpleNamespace())
            )
            await asyncio.sleep(0)  # Run up to the queued OpenClaw invocation.
            task.cancel()
            done, _ = await asyncio.wait([task], timeout=1)
            assert task in done and task.cancelled()
        finally:
            release.set()
            await busy

    asyncio.run(trial())
    assert not called.is_set()


def test_sync_run_openclaw_passes_owned_pgid_on_cancel(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cancel = threading.Event()
    cancel.set()
    captured: list[dict[str, Any]] = []

    def fake_kill(proc: Any, *, pgid: int | None = None) -> None:
        captured.append({"pid": proc.pid, "pgid": pgid})
        proc.kill()

    monkeypatch.setattr(runner, "_kill_process_tree", fake_kill)
    rc, _, _ = runner.OpenClawExternalAgent._sync_run_openclaw(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        cancelled=cancel,
    )
    assert rc != 0
    assert len(captured) == 1
    assert captured[0]["pgid"] == captured[0]["pid"]
