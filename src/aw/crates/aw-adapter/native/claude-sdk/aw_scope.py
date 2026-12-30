"""Bounded CLI transport and acknowledged, process-local SDK task handles."""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
import signal
import sys
from typing import Any
from uuid import uuid4

import anyio


class ScopeTransportFailure(RuntimeError):
    """Bounded payload or pipe failures, distinct from scope ownership failures."""


def _remaining(deadline: float) -> float:
    left = deadline - asyncio.get_running_loop().time()
    if left <= 0:
        raise TimeoutError
    return left


async def exchange(
    config: dict[str, Any],
    action: str,
    value: Any,
    timeout: float,
    hook: dict[str, Any] | None = None,
    environment: dict[str, str] | None = None,
) -> tuple[int, bytes, bytes]:
    """Keep service RPC and binding serialization inside AW's CLI boundary."""
    deadline = asyncio.get_running_loop().time() + timeout
    if timeout <= 0:
        raise TimeoutError
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, ValueError) as error:
        raise ScopeTransportFailure("SDK scope payload cannot be encoded") from error
    if len(encoded) > 1024 * 1024:
        raise ScopeTransportFailure("SDK scope input exceeds one MiB")
    args = [
        config["executable"],
        "scope",
        "--adapter",
        config.get("adapter", "claude-sdk"),
        "--binding",
        config["binding"],
        "--action",
        action,
    ]
    if hook is not None:
        args += ["--event", hook["event"], "--step", hook["step"], "--on-error", hook["on_error"]]
        if hook.get("close_event"):
            args += ["--close-event", "true"]
    left = _remaining(deadline)
    process = await asyncio.wait_for(asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
        env=environment,
    ), left)

    async def read(stream: asyncio.StreamReader, limit: int) -> bytes:
        result = bytearray()
        while chunk := await stream.read(65536):
            result.extend(chunk)
            if len(result) > limit:
                raise ScopeTransportFailure("SDK scope response exceeds its byte limit")
        return bytes(result)

    async def write() -> None:
        process.stdin.write(encoded)
        await process.stdin.drain()
        process.stdin.close()

    jobs = [
        asyncio.create_task(operation)
        for operation in (
            read(process.stdout, 1024 * 1024),
            read(process.stderr, 65536),
            write(),
            process.wait(),
        )
    ]
    joined = asyncio.gather(*jobs)
    try:
        stdout, stderr, _, code = await asyncio.wait_for(joined, _remaining(deadline))
    except BaseException:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        with anyio.CancelScope(shield=True):
            await process.wait()
        raise
    finally:
        with anyio.CancelScope(shield=True):
            for job in jobs:
                if not job.done():
                    job.cancel()
            await asyncio.gather(joined, *jobs, return_exceptions=True)
    return code, stdout, stderr


def diagnostics(stderr: bytes) -> None:
    if stderr:
        sys.stderr.buffer.write(stderr)
        sys.stderr.buffer.flush()


async def command(
    config: dict[str, Any], action: str, value: Any, timeout: float,
    hook: dict[str, Any] | None = None,
    environment: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    """Keep lifecycle callers' response contract while reporting diagnostics."""
    code, stdout, stderr = await exchange(config, action, value, timeout, hook, environment)
    diagnostics(stderr)
    return code, stdout


class Scope:
    """One task owns a handle from admission through acknowledged release."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.pid = os.getpid()
        self.handle: dict[str, Any] | None = None
        self.closed = False
        self.failed = False
        self.probe = None
        self.on_failure = None
        self.policy_revision = None
        self.monitor = None
        self.close_task = None
        self.opening = None
        self.release_error: BaseException | None = None
        self.environment: dict[str, str] = {}
        self.invocation_limit = 0
        self.reservation: str | None = None
        self.submission_sequence = None

    def check(self, *, cleanup: bool = False) -> None:
        if self.pid != os.getpid() or self.closed or self.handle is None:
            raise RuntimeError("SDK scope is closed, unbound or inherited across fork")
        if not cleanup:
            if self.failed:
                raise RuntimeError("AW scope bridge validity failed")
            try:
                if self.probe is not None:
                    self.probe()
            except Exception as error:
                self.invalidate(error)
                raise

    async def _checked_command(
        self, action: str, value: Any, failure: str, timeout: float = 6,
    ) -> bytes:
        code, stdout = await command(self.config, action, value, timeout)
        if code:
            raise RuntimeError(failure)
        return stdout

    async def ready(self) -> None:
        """Confirm managed startup without admitting an application task."""
        if self.reservation is not None or self.handle is not None or self.closed or self.pid != os.getpid():
            raise RuntimeError("AW worker readiness requires an unused scope")
        await self._checked_command("ready", {"pid": self.pid}, "AW worker readiness failed")

    async def reserve(self) -> None:
        """Retain root occupancy before application-owned task preparation starts."""
        if self.reservation is not None or self.closed or self.pid != os.getpid():
            raise RuntimeError("AW task reservation cannot be reused or inherited")
        # Keep the key even when the response is lost: only explicit confirmed
        # cleanup may release a reservation whose commit outcome is unknown.
        self.reservation = str(uuid4())
        await self._checked_command(
            "reserve", {"pid": self.pid, "key": self.reservation},
            "AW task reservation failed",
        )

    async def release(self) -> None:
        """Release occupancy only after child and application cleanup succeeds."""
        if self.reservation is None:
            return
        if self.pid != os.getpid() or not self.closed or self.release_error is not None:
            raise RuntimeError("AW task reservation still owns unconfirmed cleanup")
        await self._checked_command(
            "release", {"pid": self.pid, "key": self.reservation},
            "AW task reservation release failed; worker restart required",
        )
        self.reservation = None

    async def policy(self) -> dict[str, Any]:
        """Fetch this task's immutable routes before acknowledging native setup."""
        self.check()
        output = await self._checked_command("policy", self.handle, "AW task policy handoff failed")
        return json.loads(output)

    async def open(
        self, cwd: str, environment: dict[str, str], *, acknowledge: bool = True,
    ) -> None:
        if self.opening is not None or self.handle is not None or self.closed or self.failed or self.pid != os.getpid():
            raise RuntimeError("SDK scope cannot be reopened or inherited across fork")
        self.environment = dict(environment)

        async def admit():
            code, output = await command(self.config, "open", {
                "pid": self.pid, "cwd": str(Path(cwd).resolve()),
                "environment": environment,
            }, 33)
            if code:
                raise RuntimeError("AW task admission failed")
            self.handle = json.loads(output)

        self.opening = asyncio.create_task(admit())
        await asyncio.shield(self.opening)
        self.check()
        # The handle is retained before acknowledgement; cancellation can now release it.
        if acknowledge:
            await self.acknowledge()

    async def acknowledge(self) -> None:
        """Enable callbacks only after the native owner has installed its routes."""
        self.check()
        try:
            output = await self._checked_command("activate", self.handle, "AW task handoff acknowledgement failed")
            self.check()
            activation = json.loads(output)
            self.invocation_limit = activation["invocations"]["invocations_per_binding"]
            await self.watch(activation["watch"])
        except BaseException:
            # ACK may already have committed; release despite request cancellation.
            with anyio.CancelScope(shield=True):
                await self.close()
            raise

    def invalidate(self, error: BaseException) -> None:
        """Latch failure for this owner without releasing native resources."""
        if not self.failed:
            self.failed = True
            if self.on_failure is not None:
                self.on_failure(error)

    async def watch(self, watch: dict[str, Any]) -> None:
        """Monitor the existing task identity while idle as well as at dispatch."""
        self.check()
        if (not isinstance(watch, dict) or not isinstance(watch.get("policy_revision"), str)
                or re.fullmatch(r"[a-f0-9]{64}", watch["policy_revision"]) is None
                or watch.get("interval_ms") != 2000):
            raise RuntimeError("AW scope watch response is invalid")
        self.check()
        self.policy_revision = watch["policy_revision"]

        async def monitor():
            try:
                while not self.closed:
                    await asyncio.sleep(watch["interval_ms"] / 1000)
                    await self.validate()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass  # validate already latched the failure and notified the owner.

        self.monitor = asyncio.create_task(monitor())

    async def validate(self, deadline: float | None = None) -> None:
        """Recheck native seams and the service generation before a covered dispatch."""
        failure = None
        try:
            self.check()
        except Exception as error:
            if deadline is not None:
                self.invalidate(error)
                raise RuntimeError("AW scope bridge validity failed") from error
            if self.policy_revision is None:
                raise
            failure = error
        if self.policy_revision is None:
            return
        timeout = 6 if deadline is None else min(6, _remaining(deadline))
        try:
            await self._checked_command("check", {
                "scope": self.handle, "policy_revision": self.policy_revision,
                "valid": failure is None,
            }, "AW scope bridge validity failed", timeout)
            if failure is not None:
                raise failure
            self.check()
        except BaseException as error:
            # Expiry of a shorter send budget is local to this model step.
            if (deadline is not None and timeout < 6 and isinstance(error, TimeoutError)
                    and not self.failed and asyncio.get_running_loop().time() >= deadline):
                raise
            if not self.closed:
                self.invalidate(error)
            if deadline is not None and isinstance(error, Exception):
                raise RuntimeError("AW scope bridge validity failed") from error
            raise

    async def next_submission(self) -> str:
        """Opt in once, then issue a turn immediately before its checked dispatch."""
        self.check()
        if self.submission_sequence is None:
            await self._checked_command("enable-input", self.handle, "AW submission protocol admission failed")
            self.submission_sequence = 0
        if self.submission_sequence >= (1 << 64) - 1:
            raise RuntimeError("AW submission sequence exhausted")
        self.submission_sequence += 1
        return str(self.submission_sequence)

    async def invoke(self, hook: dict[str, Any], payload: dict[str, Any]) -> tuple[int, bytes]:
        code, stdout, stderr = await self.invoke_native(hook, payload)
        diagnostics(stderr)
        return code, stdout

    async def invoke_native(
        self, hook: dict[str, Any], payload: dict[str, Any],
        timeout: float | None = None,
    ) -> tuple[int, bytes, bytes]:
        """Retain native denial text separately from structured stdout directives."""
        deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
        await self.validate(deadline)
        try:
            native_input = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ScopeTransportFailure("SDK native payload cannot be encoded") from error
        return await exchange(
            self.config,
            "invoke",
            {
                "scope": self.handle,
                "native_input": native_input,
            },
            (hook["budget_ms"] + 3000) / 1000 if deadline is None else _remaining(deadline),
            hook,
            self.environment,
        )

    async def close(self) -> None:
        if self.pid != os.getpid():
            raise RuntimeError("A forked child cannot close its parent's SDK scope")
        if self.close_task is None:
            self.close_task = asyncio.create_task(self._close())
        await asyncio.shield(self.close_task)

    async def _close(self) -> None:
        if self.closed:
            if self.release_error is not None:
                raise RuntimeError(
                    "AW task release failed; worker restart required"
                ) from self.release_error
            return
        if self.pid != os.getpid():
            raise RuntimeError("A forked child cannot close its parent's SDK scope")
        self.closed = True
        if self.monitor is not None:
            self.monitor.cancel()
            await asyncio.gather(self.monitor, return_exceptions=True)
        if self.opening is not None:
            await asyncio.gather(self.opening, return_exceptions=True)
        if self.handle is not None:
            try:
                await self._checked_command("close", self.handle, "AW task release failed; worker restart required")
            except BaseException as error:
                self.release_error = error
                raise
            finally:
                self.environment.clear()

    async def register(self, sequence: int, call_id: str, name: str, arguments: Any) -> None:
        await self.validate()
        await self._checked_command("register", {
            "scope": self.handle, "sequence": sequence, "call_id": call_id,
            "tool_name": name, "input": arguments,
        }, "AW invocation registration rejected")

    async def finish(self, sequence: int, call_id: str) -> None:
        self.check(cleanup=True)
        await self._checked_command("finish", {
            "scope": self.handle, "sequence": sequence, "call_id": call_id,
        }, "AW invocation drain failed")
