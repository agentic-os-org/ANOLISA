"""Share session admission and retain its authenticated Scope through uncertain replies."""

import asyncio
from dataclasses import dataclass, field
from uuid import uuid4

from aw_sdk import AwError, Task


@dataclass(eq=False)
class _Start:
    cwd: str
    epoch: str = field(default_factory=lambda: uuid4().hex)
    scope: Task | None = None
    pending: asyncio.Future | None = None
    owner: dict | None = None
    releasing: asyncio.Task | None = None
    acknowledged: set[str] = field(default_factory=set)
    uncertain: str | None = None
    witnessed_absence: bool = False
    rejected: bool = False

    async def release(self):
        if self.scope is None:
            return
        if self.releasing is None:
            self.releasing = asyncio.create_task(self.scope.close())
        release = self.releasing
        try:
            await asyncio.shield(release)
        except Exception:
            if self.releasing is release:
                self.releasing = None
            raise
        self.scope = self.releasing = None


class SessionAdmissions:
    def __init__(self, instance, carrier):
        self.instance = instance
        self.carrier = carrier
        self.connection = None
        self.starts = {}
        self.closed = False
        self.retiring = set()

    async def _retire(self, connection):
        if connection is not self.connection or self.closed:
            for start in self.starts.values():
                if start.scope is not None or start.pending is not None:
                    self.retiring.add(start)
            self.starts = {}
            self.connection = connection
        # A cancelled waiter leaves unfinished retirements for the next caller.
        for start in tuple(self.retiring):
            if start.pending is not None:
                await asyncio.shield(start.pending)
            await start.release()
            self.retiring.discard(start)

    async def close(self):
        self.closed = True
        await self._retire(None)

    async def _current(self):
        if self.closed:
            raise AwError("tid_carrier_session_unacknowledged")
        connection = self.instance.connection
        await self._retire(connection)
        if (
            self.closed
            or connection is None
            or connection is not self.instance.connection
        ):
            raise AwError("tid_carrier_session_unacknowledged")
        return connection

    async def owner(self, session):
        connection = await self._current()
        start = self.starts.get(session)
        if start is not None and start.pending is not None:
            await asyncio.shield(start.pending)
        if start is None or start.owner is None:
            raise AwError("tid_carrier_session_unacknowledged")
        await start.release()
        if self.closed or self.instance.connection is not connection:
            raise AwError("tid_carrier_session_unacknowledged")
        return start.owner

    async def observe(self, started, session, scope):
        if (
            not isinstance(session, str)
            or not session.strip()
            or len(session.encode()) > 512
        ):
            raise AwError("invalid_session_id")

        if hasattr(scope, "ensure"):
            # A later tool-free resident reply may have no open Scope.
            if scope.task is None:
                start = self.starts.get(session)
                if (
                    self.instance.connection is self.connection
                    and start is not None
                    and start.cwd == scope.cwd
                    and not start.rejected
                    and (start.owner or start.pending)
                ):
                    await self.owner(session)
                    started.add(session)
                    return
                await scope.ensure()
            await scope.validate()
            task = scope.task
        else:
            task = scope
        connection = await self._current()
        if task.fallback or task.connection is not connection:
            raise AwError("tid_carrier_session_unacknowledged")
        start = self.starts.get(session)
        if start is None:
            start = self.starts[session] = _Start(task.cwd)
        if start.rejected:
            await start.release()
            raise AwError("tid_carrier_binding_mismatch")
        if start.cwd != task.cwd:
            raise AwError("tid_carrier_binding_mismatch")
        if start.owner or start.pending:
            await self.owner(session)
            started.add(session)
            return

        pending = start.pending = asyncio.get_running_loop().create_future()
        try:
            if not any(h["event"] == "session.start" for h in task.routes["hooks"]):
                raise AwError("tid_carrier_session_start_required")
            # The reply owns and closes its own Scope. Keep a distinct lifecycle
            # Scope until this registration obtains proof, or retires.
            if start.scope is None:
                start.scope = await self.instance.task(
                    cwd=task.cwd, environment=task.environment
                )
            binding = start.scope
            if (
                binding.fallback
                or binding.connection is not connection
                or binding.routes != task.routes
            ):
                raise AwError("tid_carrier_session_unacknowledged")
            owner = {
                "instance_id": binding.connection["handle"]["binding"]["instance_id"],
                "session_epoch": start.epoch,
            }
            payload = {
                "event": "session.start",
                "seam": "on_reply",
                "session_id": session,
                # AW seals each callback correlation after one delivery.
                "session_epoch": uuid4().hex,
                "session_binding_epoch": start.epoch,
            }
            identity = dict(
                adapter="qwenpaw",
                binding_id=self.instance.target,
                cwd=task.cwd,
                **owner
            )
            try:
                await self._steps(start, binding, payload, identity)
            except Exception:
                # A conflicting reservation survives a failed or lost callback.
                self.carrier.resolver.has_binding(
                    session, **identity, reject_conflict=True
                )
                raise
            self.carrier.resolver.resolve(session, **identity)
            start.owner = owner
            await start.release()
            if self.closed or self.instance.connection is not connection:
                raise AwError("tid_carrier_session_unacknowledged")
            started.add(session)
        except AwError as error:
            if error.code == "tid_carrier_binding_mismatch":
                # This registry identity is permanently unavailable to the attempt.
                start.rejected = True
                await start.release()
            raise
        finally:
            start.pending = None
            pending.set_result(None)

    async def _steps(self, start, binding, payload, identity):
        session = payload["session_id"]
        for hook in binding.routes["hooks"]:
            if hook["event"] != "session.start" or hook["step"] in start.acknowledged:
                continue
            step = hook["step"]
            # The wire route exposes step IDs, not Provider operation names.
            # Only bind_session can create a reservation for this private Scope
            # and nonce. No sibling callback runs until this one is acknowledged.
            reserved = self.carrier.resolver.has_binding(session, **identity)
            if start.uncertain is None:
                start.witnessed_absence = not reserved
                start.uncertain = step
            elif start.uncertain != step or not (start.witnessed_absence and reserved):
                raise AwError("tid_carrier_session_step_uncertain")
            code, stdout, stderr = await binding.invoke_native(hook, payload)
            if code or stdout.strip() or stderr.strip() or binding.fallback:
                raise AwError("tid_carrier_session_unacknowledged")
            start.acknowledged.add(step)
            start.uncertain = None
