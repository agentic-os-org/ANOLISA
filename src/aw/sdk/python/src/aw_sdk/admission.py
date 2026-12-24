"""Bounded readiness and an immutable Task at an installed protection boundary."""

import asyncio
import logging
import re
from copy import deepcopy
from typing import Callable

from aw_sdk._cleanup import fresh_error
from aw_sdk.client import Instance, Task
from aw_sdk.transport import AwError


_TRANSIENT = {"attachment_pending", "admission_closed", "instance_closed"}


def _check_attach_timeout(timeout_ms: int, *, minimum: int = 100) -> None:
    if type(timeout_ms) is not int or not minimum <= timeout_ms <= 60000:
        raise AwError("invalid_attach_timeout")


def report_attachment_fault(instance: Instance, error: BaseException) -> None:
    """Report one deployment fault by code only; payloads and credentials stay private."""
    code = getattr(error, "code", None)
    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", code):
        code = "attachment_failed"
    if getattr(instance, "_reported_fault", None) == code:
        return
    instance._reported_fault = code
    logging.getLogger(__name__).warning("AW attachment degraded cause=%s", code)


def startup_tool_hooks(policy: dict) -> list[dict]:
    """Local failure actions for a task whose Service routes are unavailable."""
    return [
        {"event": event, "step": mode, "step_tools": tools, "assurance": mode,
         "on_error": ("block" if event == "tool.before" else "withhold_result")
                     if mode == "enforce" else "report"}
        for event, modes in policy.items() for mode, tools in modes.items()
    ]


class Admission:
    """Sources call prepare before protected input or the first native tool."""

    def __init__(
        self,
        instance: Instance,
        *,
        events: list[str],
        timeout_ms: int = 5000,
        cwd: str | None = None,
        environment: dict[str, str] | None = None,
        install: Callable | None = None,
    ) -> None:
        _check_attach_timeout(timeout_ms)
        if not isinstance(events, list) or any(
            event not in instance.capabilities["events"] for event in events
        ):
            raise AwError("admission_event_unavailable")
        self.instance = instance
        self.events = list(dict.fromkeys(events))
        self.timeout_ms, self.cwd = timeout_ms, cwd
        self.environment = None if environment is None else dict(environment)
        self.install = install
        self.task: Task | None = None
        self.preparing: asyncio.Task | None = None
        self.closing: asyncio.Task | None = None
        self.cancelled = False
        self.initial = {
            "events": {},
            "hooks": [{"event": event, "budget_ms": 55000 + timeout_ms} for event in self.events],
        }

    @property
    def fallback(self) -> bool:
        return self.task.fallback if self.task else False

    @property
    def routes(self) -> dict:
        return self.task.routes if self.task else deepcopy(self.initial)

    def _check_readiness(self) -> None:
        if self.instance.closed:
            raise AwError("instance_closed")
        error = self.instance.last_error
        if error is not None and not (isinstance(error, AwError) and error.unavailable):
            raise fresh_error(error)

    async def prepare(self) -> None:
        if self.cancelled:
            raise AwError("admission_closed")
        if self.preparing is None:
            self.preparing = asyncio.create_task(self._open())
        await asyncio.shield(self.preparing)

    async def prepare_attached(self) -> None:
        """Allow one startup window, then leave recovery to the instance controller.

        Any failure leaves this Task's policy unknown. Callers keep native work
        running and refuse protected tools and configured input locally.
        """
        try:
            if self.preparing is None and not self.instance.wait_for_attach and self.instance.state != "ready":
                self.cancel()
                self._check_readiness()
                raise AwError("attachment_pending")
            try:
                await self.prepare()
            except TimeoutError:
                self.instance.wait_for_attach = False
                raise
            self.instance.wait_for_attach = False
        except Exception as error:
            if not isinstance(error, TimeoutError) and not (isinstance(error, AwError) and (
                    error.unavailable or error.code in _TRANSIENT)):
                report_attachment_fault(self.instance, error)
            raise

    async def _open(self) -> None:
        required = self.instance.availability == "required"
        if required or "input.submit" in self.events:
            deadline = asyncio.timeout(self.timeout_ms / 1000)
            try:
                async with deadline:
                    while self.instance.state != "ready":
                        self._check_readiness()
                        await asyncio.sleep(0.01)
            except TimeoutError:
                if required or not deadline.expired():
                    raise
        if self.cancelled:
            raise AwError("admission_closed")
        self.task = await self.instance.task(
            cwd=self.cwd, environment=self.environment, install=self.install
        )

    async def emit(self, event: str, payload: dict) -> dict[str, str]:
        await self.prepare()
        return await self.task.emit(event, payload)

    def cancel(self) -> None:
        self.cancelled = True
        if self.preparing and not self.preparing.done():
            self.preparing.cancel()

    async def close(self, *, attachment: bool = False) -> None:
        if self.closing is None:
            self.closing = asyncio.create_task(self._close(attachment))
        await asyncio.shield(self.closing)

    async def _close(self, attachment: bool) -> None:
        self.cancel()
        if self.preparing:
            await asyncio.gather(self.preparing, return_exceptions=True)
        if self.task:
            if attachment:
                await self.task.close_attachment()
            else:
                await self.task.close()
