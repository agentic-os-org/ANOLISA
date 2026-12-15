"""One authenticated application loop consumes cooperative control intents."""

import asyncio
import logging
import os
from pathlib import Path
import re
from uuid import uuid4
from typing import TYPE_CHECKING

from aw_sdk.transport import AwError, rpc, same_identity

if TYPE_CHECKING:
    from aw_sdk.client import Instance

VERSION = "aw-sdk-control/v1"


class Controller:
    def __init__(self, instance: "Instance", automatic: bool) -> None:
        self.instance = instance
        self.enabled = automatic
        self.stopped = False
        self.finished = False
        self.poll_failed = False
        self.identity = None
        self.active = None
        self.wake = asyncio.Event()
        self.stopping = None
        self.running = asyncio.create_task(self.loop())

    async def stop(self) -> None:
        if self.stopping is None:
            self.stopping = asyncio.create_task(self.finish())
        await asyncio.shield(self.stopping)

    async def finish(self) -> None:
        try:
            self.stopped = True
            self.wake.set()
            await self.running
            if self.identity and self.instance.control_key:
                try:
                    await self.call({"action": "withdraw", "key": self.instance.control_key})
                except AwError as error:
                    if not error.unavailable and error.code != "stale_service":
                        raise
        finally:
            self.finished = True

    async def loop(self) -> None:
        while not self.stopped:
            connection = self.instance.connection
            try:
                await self.cycle()
            except Exception as error:
                unavailable = isinstance(error, AwError) and error.unavailable
                if unavailable and connection is not None and self.instance.connection is connection:
                    self.instance.lost(connection, error)
                if not unavailable and not (
                    isinstance(error, AwError) and error.code == "stale_service"
                ):
                    self.instance.last_error = error
                    self.enabled = False
                    if isinstance(error, AwError) and error.code == "sdk_control_unsupported":
                        self.stopped = True
            if not self.stopped:
                try:
                    await asyncio.wait_for(
                        self.wake.wait(), min(self.instance.reconnect_ms, 1000) / 1000
                    )
                except TimeoutError:
                    pass

    async def call(self, command: dict) -> dict:
        response = await rpc(
            self.instance.endpoint,
            self.identity,
            {"method": "sdk_control", "command": command},
            self.instance.timeout_ms,
        )
        return response["result"]

    async def poll(self) -> dict:
        instance = self.instance
        discovery = await rpc(instance.endpoint, None, {"method": "status"}, instance.timeout_ms)
        if discovery["result"].get("sdk_control_protocol") != VERSION:
            raise AwError("sdk_control_unsupported")
        if not same_identity(self.identity, discovery["identity"]):
            if instance.connection and not same_identity(
                instance.connection["identity"], discovery["identity"]
            ):
                instance.lost(instance.connection)
            self.active = None
            self.identity = discovery["identity"]
        if instance.control_key is None:
            ticks = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
            instance.control_key = {
                "request_id": str(uuid4()),
                "owner": {"pid": os.getpid(), "start_ticks": ticks},
            }
        connection = instance.connection
        poll = {
            "action": "poll",
            "key": instance.control_key,
            "target": instance.target,
            "availability": instance.availability,
            "handle": connection["handle"] if connection else None,
        }
        try:
            return await self.call(poll)
        except AwError as error:
            if not connection or error.code != "sdk_control_not_ready":
                raise
            # A closing registration can still own work. Only retire a confirmed terminal handle.
            snapshot = await instance._registration(
                connection["identity"], {"action": "query", "key": connection["handle"]["key"]}
            )
            if (
                instance.connection is not connection
                or snapshot.get("handle") != connection["handle"]
                or snapshot.get("state") not in ("released", "expired")
            ):
                raise
            connection["released"] = True
            instance.lost(connection, AwError(error.code))
            # Read any pending detach before the normal reconnect path runs.
            return await self.call({**poll, "handle": None})

    async def cycle(self) -> None:
        instance = self.instance
        try:
            snapshot = await self.poll()
        except AwError as error:
            if error.unavailable or error.code in {"stale_service", "sdk_control_unsupported"}:
                raise
            # A failed poll cannot invalidate an installed policy or cancel reconnect.
            if not self.poll_failed:
                logging.getLogger(__name__).warning("AW control poll failed")
            self.poll_failed = True
            return
        self.poll_failed = False
        instance.application_id = snapshot["application_id"]
        request = snapshot.get("request")
        if self.stopped:
            return
        if self.active and self.active["request_id"] != (request or {}).get("request_id"):
            if not self.active["was_ready"]:
                await instance.detach_control()
            self.enabled = self.active["was_enabled"]
            self.active = None
        if request and (
            request["state"] == "pending"
            or (
                self.active
                and self.active["request_id"] == request["request_id"]
                and request["state"] == "completed"
            )
        ):
            if self.active is None:
                self.active = {
                    **request,
                    "was_ready": instance.state == "ready",
                    "was_enabled": self.enabled,
                }
            await self.apply(self.active)
        elif self.active:
            if not self.active["was_ready"]:
                await instance.detach_control()
            self.enabled = self.active["was_enabled"]
            self.active = None
        elif self.enabled:
            await instance.connect()

    async def acknowledge(
        self, request: dict, handle: dict | None = None, error: str | None = None
    ) -> dict:
        return await self.call(
            {
                "action": "acknowledge",
                "key": self.instance.control_key,
                "request_id": request["request_id"],
                "handle": handle,
                "error": error,
            }
        )

    async def apply(self, request: dict) -> None:
        instance = self.instance
        try:
            if request["intent"] == "attach":

                async def confirm(connection: dict) -> None:
                    await self.acknowledge(request, connection["handle"])

                instance.confirm_control = confirm
                if instance.state == "ready":
                    if instance.profile_digests:
                        await instance.installed(instance.connection["routes"])
                    await self.acknowledge(request, instance.connection["handle"])
                elif not await instance.connect():
                    return
                self.enabled = True
            else:
                if any(not task.closed and not task.fallback for task in instance.tasks):
                    raise AwError("sdk_control_busy")
                await instance.detach_control()
                await self.acknowledge(request)
                self.enabled = False
            self.active = None
        except Exception as error:
            if isinstance(error, AwError) and (error.unavailable or error.code == "stale_service"):
                return
            if not request["was_ready"]:
                await instance.detach_control()
            code = error.code if isinstance(error, AwError) else "sdk_control_failed"
            if not code.startswith("sdk_control_"):
                instance.last_error = error
            self.enabled = request["was_enabled"]
            try:
                await self.acknowledge(
                    request,
                    error=(
                        code
                        if re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", code)
                        else "sdk_control_failed"
                    ),
                )
            except AwError as failure:
                if failure.unavailable or failure.code not in {
                    "sdk_control_request_expired",
                    "sdk_control_request_unknown",
                }:
                    raise
            self.active = None
        finally:
            instance.confirm_control = None
