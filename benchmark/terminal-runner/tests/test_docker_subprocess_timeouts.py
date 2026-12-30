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

"""Offline regression tests for bounded Docker setup subprocesses and cleanup."""

from __future__ import annotations

import asyncio
import gc
import logging
import os
import signal
import sys
import textwrap
import time
import types
import warnings
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

_POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix", reason="requires POSIX executable shims and signals"
)


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _wait_pid_reaped(pid: int, timeout: float = 1.5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_exists(pid):
            return True
        time.sleep(0.02)
    return not _pid_exists(pid)


def _cleanup_pids(pid_files: list[Path]) -> None:
    for path in pid_files:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line.isdigit():
                continue
            pid = int(line)
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _install_fake_docker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str
) -> Path:
    bin_dir = tmp_path / "fake-docker-bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "docker"
    script.write_text(
        f"#!{sys.executable}\n{textwrap.dedent(body).lstrip()}",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return script


def _read_pid(pid_file: Path) -> int:
    assert pid_file.is_file(), f"fake docker did not record PID at {pid_file}"
    raw = pid_file.read_text(encoding="utf-8").strip().splitlines()[0]
    return int(raw)


async def _wait_for_file(path: Path, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"timed out waiting for marker file {path}")


# ---------------------------------------------------------------------------
# 1. Bounded timeout & child reaping across all 5 Docker CLI call sites
# ---------------------------------------------------------------------------


@_POSIX_ONLY
def test_detect_harbor_container_ps_timeout_reaps_child(
    runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pid_file = tmp_path / "ps.pid"
    _install_fake_docker(
        monkeypatch,
        tmp_path,
        f"""
        import os, time
        with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()) + "\\n")
        time.sleep(15)
        """,
    )
    monkeypatch.setenv("DOCKER_INSPECT_TIMEOUT", "1")
    agent = runner.OpenClawExternalAgent()

    async def exercise() -> str | None:
        return await asyncio.wait_for(
            agent._detect_harbor_container(types.SimpleNamespace(session_id="trial-1")),
            timeout=2.5,
        )

    try:
        with caplog.at_level(logging.WARNING):
            try:
                result = asyncio.run(exercise())
            except TimeoutError:
                pytest.fail("_detect_harbor_container(docker ps) hung past DOCKER_INSPECT_TIMEOUT")
        assert result is None
        assert "timed out" in caplog.text.lower()
        assert not _pid_exists(_read_pid(pid_file))
    finally:
        _cleanup_pids([pid_file])


@_POSIX_ONLY
def test_detect_harbor_container_inspect_timeout_reaps_child(
    runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pid_file = tmp_path / "detect_inspect.pid"
    _install_fake_docker(
        monkeypatch,
        tmp_path,
        f"""
        import os, sys, time
        if sys.argv[1:2] == ["ps"]:
            sys.stdout.write("cid123 mytask__abc-main-1\\n")
            sys.stdout.flush()
            sys.exit(0)
        with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()) + "\\n")
        time.sleep(15)
        """,
    )
    monkeypatch.setenv("DOCKER_INSPECT_TIMEOUT", "1")
    agent = runner.OpenClawExternalAgent()
    agent._task_name = "mytask"

    async def exercise() -> str | None:
        return await asyncio.wait_for(
            agent._detect_harbor_container(
                types.SimpleNamespace(environment_name="mytask__abc")
            ),
            timeout=2.5,
        )

    try:
        with caplog.at_level(logging.WARNING):
            try:
                result = asyncio.run(exercise())
            except TimeoutError:
                pytest.fail(
                    "_detect_harbor_container(docker inspect) hung past DOCKER_INSPECT_TIMEOUT"
                )
        assert result is None
        assert "timed out" in caplog.text.lower()
        assert not _pid_exists(_read_pid(pid_file))
    finally:
        _cleanup_pids([pid_file])


@_POSIX_ONLY
def test_validate_docker_container_timeout_raises_and_reaps_child(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pid_file = tmp_path / "validate.pid"
    _install_fake_docker(
        monkeypatch,
        tmp_path,
        f"""
        import os, time
        with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()) + "\\n")
        time.sleep(15)
        """,
    )
    monkeypatch.setenv("DOCKER_INSPECT_TIMEOUT", "1")
    agent = runner.OpenClawExternalAgent()

    async def exercise() -> None:
        await asyncio.wait_for(agent._validate_docker_container("cid-validate"), timeout=2.5)

    try:
        with pytest.raises(
            RuntimeError,
            match=r"Timed out validating Docker container cid-validate after 1s",
        ) as exc_info:
            try:
                asyncio.run(exercise())
            except TimeoutError:
                pytest.fail("_validate_docker_container hung past DOCKER_INSPECT_TIMEOUT")
        assert isinstance(exc_info.value.__cause__, TimeoutError)
        assert not _pid_exists(_read_pid(pid_file))
    finally:
        _cleanup_pids([pid_file])


@_POSIX_ONLY
def test_setup_container_info_image_timeout_falls_back_and_reaps_child(
    runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pid_file = tmp_path / "inspect_image.pid"
    _install_fake_docker(
        monkeypatch,
        tmp_path,
        f"""
        import os, sys, time
        if "{{{{.Config.Image}}}}" in sys.argv:
            with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()) + "\\n")
            time.sleep(15)
        sys.stdout.write("/custom/workdir\\n")
        sys.stdout.flush()
        """,
    )
    monkeypatch.setenv("DOCKER_INSPECT_TIMEOUT", "1")
    agent = runner.OpenClawExternalAgent()

    async def exercise() -> None:
        await asyncio.wait_for(agent._setup_container_info("cid-img"), timeout=2.5)

    try:
        with caplog.at_level(logging.WARNING):
            try:
                asyncio.run(exercise())
            except TimeoutError:
                pytest.fail(
                    "_setup_container_info(Image) hung past DOCKER_INSPECT_TIMEOUT"
                )
        assert agent._harbor_image is None
        assert agent._harbor_workdir == "/custom/workdir"
        assert agent._harbor_container_id == "cid-img"
        assert "timed out" in caplog.text.lower()
        assert not _pid_exists(_read_pid(pid_file))
    finally:
        _cleanup_pids([pid_file])


@_POSIX_ONLY
def test_setup_container_info_workdir_timeout_falls_back_and_reaps_child(
    runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pid_file = tmp_path / "inspect_workdir.pid"
    _install_fake_docker(
        monkeypatch,
        tmp_path,
        f"""
        import os, sys, time
        if "{{{{.Config.WorkingDir}}}}" in sys.argv:
            with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()) + "\\n")
            time.sleep(15)
        sys.stdout.write("harbor-test:v1\\n")
        sys.stdout.flush()
        """,
    )
    monkeypatch.setenv("DOCKER_INSPECT_TIMEOUT", "1")
    agent = runner.OpenClawExternalAgent()

    async def exercise() -> None:
        await asyncio.wait_for(agent._setup_container_info("cid-wd"), timeout=2.5)

    try:
        with caplog.at_level(logging.WARNING):
            try:
                asyncio.run(exercise())
            except TimeoutError:
                pytest.fail(
                    "_setup_container_info(WorkingDir) hung past DOCKER_INSPECT_TIMEOUT"
                )
        assert agent._harbor_image == "harbor-test:v1"
        assert agent._harbor_workdir == "/app"
        assert agent._harbor_container_id == "cid-wd"
        assert "timed out" in caplog.text.lower()
        assert not _pid_exists(_read_pid(pid_file))
    finally:
        _cleanup_pids([pid_file])


@_POSIX_ONLY
def test_timeout_escalates_sigkill_and_reaps_descendant_group(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    parent_pid_file = tmp_path / "parent.pid"
    grandchild_pid_file = tmp_path / "grandchild.pid"
    _install_fake_docker(
        monkeypatch,
        tmp_path,
        f"""
        import os, signal, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if os.fork() == 0:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            with open({str(grandchild_pid_file)!r}, "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()) + "\\n")
            time.sleep(20)
            os._exit(0)
        with open({str(parent_pid_file)!r}, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()) + "\\n")
        time.sleep(20)
        """,
    )
    monkeypatch.setenv("DOCKER_INSPECT_TIMEOUT", "1")
    agent = runner.OpenClawExternalAgent()

    async def exercise() -> None:
        await asyncio.wait_for(agent._validate_docker_container("cid-stubborn"), timeout=3.0)

    try:
        with pytest.raises(
            RuntimeError,
            match=r"Timed out validating Docker container cid-stubborn after 1s",
        ):
            try:
                asyncio.run(exercise())
            except TimeoutError:
                pytest.fail("SIGTERM-ignoring docker subprocess hung past timeout")
        assert not _pid_exists(_read_pid(parent_pid_file))
        assert _wait_pid_reaped(_read_pid(grandchild_pid_file))
    finally:
        _cleanup_pids([parent_pid_file, grandchild_pid_file])


# ---------------------------------------------------------------------------
# 2. asyncio.CancelledError cleanup & propagation
# ---------------------------------------------------------------------------


@_POSIX_ONLY
@pytest.mark.parametrize(
    ("case", "ignore_sigterm", "cancel_twice"),
    [
        ("detect-ps", False, False),
        ("detect-inspect", False, False),
        ("validate", False, False),
        ("setup-image", False, False),
        ("setup-workdir", False, False),
        ("validate-repeated-cancel-sigterm-ign", True, True),
    ],
)
def test_cancellation_reaps_docker_subprocess_and_propagates(
    runner: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: str,
    ignore_sigterm: bool,
    cancel_twice: bool,
) -> None:
    pid_file = tmp_path / f"{case}.pid"
    ready_file = tmp_path / f"{case}.ready"
    _install_fake_docker(
        monkeypatch,
        tmp_path,
        f"""
        import os, signal, sys, time
        if {case == "detect-inspect"!r} and sys.argv[1:2] == ["ps"]:
            sys.stdout.write("cid123 mytask__abc-main-1\\n")
            sys.stdout.flush()
            sys.exit(0)
        if {case == "setup-workdir"!r} and "{{{{.Config.Image}}}}" in sys.argv:
            sys.stdout.write("harbor-img:latest\\n")
            sys.stdout.flush()
            sys.exit(0)
        if {ignore_sigterm!r}:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()) + "\\n")
        with open({str(ready_file)!r}, "w", encoding="utf-8") as fh:
            fh.write("ready\\n")
        time.sleep(15)
        """,
    )
    monkeypatch.setenv("DOCKER_INSPECT_TIMEOUT", "30")
    agent = runner.OpenClawExternalAgent()
    agent._task_name = "mytask"

    async def exercise() -> None:
        if case == "detect-ps":
            coro = agent._detect_harbor_container(types.SimpleNamespace(session_id="trial-1"))
        elif case == "detect-inspect":
            coro = agent._detect_harbor_container(
                types.SimpleNamespace(environment_name="mytask__abc")
            )
        elif case in ("validate", "validate-repeated-cancel-sigterm-ign"):
            coro = agent._validate_docker_container("cid-cancel")
        else:
            coro = agent._setup_container_info("cid-cancel")

        task = asyncio.create_task(coro)
        await _wait_for_file(ready_file)
        task.cancel()
        if cancel_twice:
            await asyncio.sleep(0.05)
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3.0)

    try:
        asyncio.run(exercise())
        assert not _pid_exists(_read_pid(pid_file))
    finally:
        _cleanup_pids([pid_file])


# ---------------------------------------------------------------------------
# 3. Non-UTF-8 stdout replacement decoding in _setup_container_info
# ---------------------------------------------------------------------------


def test_setup_container_info_decodes_non_utf8_with_replacement(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    image_proc = types.SimpleNamespace(
        returncode=0,
        communicate=AsyncMock(return_value=(b"registry/img-\xff\xfe:tag\n", b"")),
    )
    workdir_proc = types.SimpleNamespace(
        returncode=0,
        communicate=AsyncMock(return_value=(b"/workspace/\x80\xffdir\n", b"")),
    )
    monkeypatch.setattr(
        runner.asyncio,
        "create_subprocess_exec",
        AsyncMock(side_effect=[image_proc, workdir_proc]),
    )
    agent = runner.OpenClawExternalAgent()
    asyncio.run(agent._setup_container_info("cid-nonutf8"))
    assert agent._harbor_image == "registry/img-\ufffd\ufffd:tag"
    assert agent._harbor_workdir == "/workspace/\ufffd\ufffddir"
    assert agent._harbor_container_id == "cid-nonutf8"


# ---------------------------------------------------------------------------
# 4. DOCKER_INSPECT_TIMEOUT parsing & extra_env precedence + clean transports
# ---------------------------------------------------------------------------


@_POSIX_ONLY
def test_docker_inspect_timeout_extra_env_and_invalid_fallback(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert runner.OpenClawExternalAgent._DEFAULT_DOCKER_INSPECT_TIMEOUT == 30

    monkeypatch.setenv("DOCKER_INSPECT_TIMEOUT", "invalid")
    agent_default = runner.OpenClawExternalAgent()
    assert agent_default._docker_inspect_timeout() == 30

    monkeypatch.setenv("DOCKER_INSPECT_TIMEOUT", "25")
    agent_bad_override = runner.OpenClawExternalAgent(
        extra_env={"DOCKER_INSPECT_TIMEOUT": "0"}
    )
    assert agent_bad_override._docker_inspect_timeout() == 25

    pid_file = tmp_path / "extra_env.pid"
    _install_fake_docker(
        monkeypatch,
        tmp_path,
        f"""
        import os, time
        with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()) + "\\n")
        time.sleep(15)
        """,
    )
    agent_override = runner.OpenClawExternalAgent(
        extra_env={"DOCKER_INSPECT_TIMEOUT": "1"}
    )

    async def exercise() -> None:
        await asyncio.wait_for(
            agent_override._validate_docker_container("cid-env"), timeout=2.5
        )

    try:
        with pytest.raises(
            RuntimeError,
            match=r"Timed out validating Docker container cid-env after 1s",
        ):
            asyncio.run(exercise())
        assert not _pid_exists(_read_pid(pid_file))
    finally:
        _cleanup_pids([pid_file])


@_POSIX_ONLY
def test_no_unclosed_transport_warnings_on_timeout_and_cancel(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pid_file = tmp_path / "transport.pid"
    ready_file = tmp_path / "transport.ready"
    _install_fake_docker(
        monkeypatch,
        tmp_path,
        f"""
        import os, time
        with open({str(pid_file)!r}, "a", encoding="utf-8") as fh:
            fh.write(str(os.getpid()) + "\\n")
        with open({str(ready_file)!r}, "w", encoding="utf-8") as fh:
            fh.write("ready\\n")
        time.sleep(15)
        """,
    )
    monkeypatch.setenv("DOCKER_INSPECT_TIMEOUT", "1")
    agent = runner.OpenClawExternalAgent()

    async def exercise() -> None:
        with pytest.raises(RuntimeError, match=r"Timed out validating"):
            await asyncio.wait_for(
                agent._validate_docker_container("cid-warn-timeout"), timeout=2.5
            )
        ready_file.unlink(missing_ok=True)
        task = asyncio.create_task(agent._validate_docker_container("cid-warn-cancel"))
        await _wait_for_file(ready_file)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2.5)
        await asyncio.sleep(0)

    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            asyncio.run(exercise())
            gc.collect()
        resource_warnings = [
            str(w.message)
            for w in caught
            if issubclass(w.category, ResourceWarning)
        ]
        assert resource_warnings == [], f"unclosed transports: {resource_warnings}"
    finally:
        _cleanup_pids([pid_file])
