"""Application-owned registration and immutable per-task availability."""

import asyncio
from copy import deepcopy
import inspect
import logging
import os
from pathlib import Path
from typing import Any, Callable, Mapping

from aw_sdk._cleanup import (
    close_task_event,
    detach_instance_control,
    drain,
    fresh_error,
    join_reconciliation,
    release_task,
    retry_pending_releases,
    schedule_release_retry,
    shutdown,
)
from aw_sdk._source_profile import SOURCE_PROTOCOL, approval_snapshot, confirm_tool_owners
from aw_sdk._source_helpers import matches_tool, parse_sdk_directive, reply_directive
from aw_sdk.approval import _present_approvals, _presenter_slots
from aw_sdk.approval import poll_approval, presenter_capabilities
from aw_sdk.transport import AwError, SDK, register_sdk_command, rpc, same_identity
from aw_sdk.scope_watch import ScopeWatch

_UNSET: Any = object()


class Instance:
    """Connect installed callbacks to AW without starting either process."""

    def __init__(
        self,
        *,
        endpoint: str,
        target: str,
        capabilities: dict,
        availability: str,
        install: Callable,
        on_approval_requested: Callable | None = None,
        reloadable: bool = False,
        callback_windows: dict | None = None,
        profile_digests: dict[str, str] | None = None,
        cwd: str | None = None,
        environment: dict[str, str] | None = None,
        config: str | None = None,
        timeout_ms: int = 1000,
        reconnect_ms: int = 1000,
        _prepare_timeout_ms: int | None = None,
    ) -> None:
        if availability not in {"required", "native_fallback"}:
            raise AwError("availability_required")
        if not callable(install):
            raise AwError("ready_confirmation_required")
        if type(reconnect_ms) is not int or not 100 <= reconnect_ms <= 60000:
            raise AwError("invalid_reconnect_interval")
        if type(reloadable) is not bool:
            raise AwError("invalid_reloadable")
        self.tool_sources: list[dict] | None = None
        self.reloadable = reloadable
        self.endpoint, self.target = endpoint, target
        self.capabilities = presenter_capabilities(capabilities, on_approval_requested)
        self.on_approval_requested = on_approval_requested
        self._presenter = None
        self._presenter_slots = _presenter_slots()
        self.callback_windows = deepcopy(callback_windows or {})
        self.profile_digests = profile_digests
        self._availability, self.install = availability, install
        self.cwd = str(Path(cwd or os.getcwd()).resolve(strict=True))
        self.environment = dict(os.environ if environment is None else environment)
        self.config, self.timeout_ms, self.reconnect_ms = config, timeout_ms, reconnect_ms
        # Registration and each new Scope can both run Provider discovery.
        self._prepare_timeout_ms = _prepare_timeout_ms
        self.state = "detached"
        self.wait_for_attach = True
        self._last_error: Exception | None = None
        self._reported_fault: str | None = None
        self.connection: dict | None = None
        self.pending: dict | None = None
        self.retired: dict | None = None
        self.tasks: set[Task] = set()
        self._releases: dict[Task, None] = {}
        self._connecting: asyncio.Task | None = None
        self._shutdown: asyncio.Task | None = None
        self._loop: asyncio.Task | None = None
        self._release_loop: asyncio.Task | None = None
        self._release_paused = False
        self._reconciling: asyncio.Task | None = None
        self.closed = False
        self.controller = None
        self.control_key = None
        self.confirm_control = None
        self.application_id: str | None = None
        self.detaching = False

    @property
    def availability(self) -> str:
        return self._availability

    @property
    def last_error(self) -> Exception | None:
        return self._last_error

    @last_error.setter
    def last_error(self, error: Exception | None) -> None:
        self._last_error = None if error is None else fresh_error(error)
        if error is None:
            self._reported_fault = None

    async def installed(self, routes: dict, install: Callable | None = None) -> None:
        ready = (self.install if install is None else install)(routes)
        if inspect.isawaitable(ready):
            ready = await ready
        if ready is not True:
            raise AwError("ready_not_confirmed")

    async def connect(self) -> bool:
        if self.closed:
            raise AwError("instance_closed")
        if self.state == "ready":
            return True
        if self._connecting is None:
            self._connecting = asyncio.create_task(self._prepare())
        pending = self._connecting
        try:
            return await asyncio.shield(pending)
        finally:
            if pending.done() and self._connecting is pending:
                self._connecting = None

    async def _prepare(self) -> bool:
        try:
            discovery = await rpc(self.endpoint, None, {"method": "status"}, self.timeout_ms)
            if discovery["result"].get("sdk_protocol") != SDK:
                raise AwError("sdk_protocol_version")
            identity = discovery["identity"]
            if self.retired and same_identity(self.retired["identity"], identity):
                await self._release_registration(self.retired)
            self.retired = None
            recovered = self.pending and same_identity(self.pending["identity"], identity)
            if recovered:
                command = {"action": "query", "key": self.pending["key"]}
            else:
                command = register_sdk_command(self)
                self.pending = {"identity": identity, "key": command["key"]}
            try:
                result = await self._registration(identity, command)
            except AwError as error:
                if recovered and error.code == "registration_unknown":
                    self.pending = None
                    return False
                raise
            state = result.get("state")
            if state == "preparing":
                return False
            if state in {"released", "expired"}:
                self.pending = None
                return False
            if state == "failed":
                raise AwError(result.get("error") or "registration_failed")
            if state not in {"pending_ready", "ready"}:
                raise AwError("registration_unavailable")
            self.pending["handle"] = result["handle"]
            await self.installed(result["routes"])
            if self.closed:
                raise AwError("instance_closed")
            ready = await self._registration(
                identity,
                {
                    "action": "ready",
                    "handle": result["handle"],
                    "policy_revision": result["policy_revision"],
                },
            )
            if ready.get("state") != "ready":
                raise AwError("ready_not_confirmed")
            connection = {
                "identity": identity,
                "handle": result["handle"],
                "routes": result["routes"],
            }
            if self.confirm_control:
                await self.confirm_control(connection)
            self.connection = connection
            self._start_presenter()
            self.pending = None
            self.state, self.last_error = "ready", None
            return True
        except Exception as error:
            self.state, self.last_error = "unavailable", error
            if (
                self.availability == "native_fallback"
                and isinstance(error, AwError)
                and error.unavailable
            ):
                return False
            raise

    async def registration_routes(self) -> dict:
        """Read the ready registration's active routes without opening a Task."""
        connection = self.connection
        if self.closed or connection is None:
            raise AwError("instance_not_ready")
        handle = connection["handle"]
        snapshot = await self._registration(
            connection["identity"], {"action": "query", "key": handle["key"]}
        )
        if (self.connection is not connection or snapshot["state"] != "ready"
                or snapshot["handle"] != handle):
            raise AwError("instance_not_ready")
        return snapshot["routes"]

    async def _registration(self, identity: dict, command: dict) -> dict:
        timeout_ms = self.timeout_ms
        if command["action"] == "register_sdk" and self._prepare_timeout_ms is not None:
            timeout_ms = self._prepare_timeout_ms
        response = await rpc(
            self.endpoint, identity, {"method": "registration", "command": command}, timeout_ms
        )
        return response["result"]

    def _registration_to_release(self) -> dict | None:
        return self.connection or self.retired or (
            self.pending if self.pending and "handle" in self.pending else None
        )

    async def _release_registration(self, connection: dict) -> None:
        reply = await self._registration(
            connection["identity"], {"action": "release", "handle": connection["handle"]}
        )
        if reply.get("state") != "released" or reply.get("handle") != connection["handle"]:
            raise AwError("release_not_confirmed")
        connection["released"] = True

    def listen(self, *, automatic: bool = False) -> None:
        """Publish cooperative support; automatic attachment is explicitly selected."""
        from aw_sdk.control import Controller

        if self.closed:
            raise AwError("instance_closed")
        if self.controller and not self.controller.finished:
            raise AwError("sdk_control_already_listening")
        if self._connecting and not self._connecting.done():
            raise AwError("sdk_control_busy")
        if self._loop:
            self._loop.cancel()
        self._release_paused = False
        self.controller = Controller(self, automatic)
        schedule_release_retry(self, immediate=True)

    async def detach_control(self) -> None:
        await detach_instance_control(self)

    def _start_presenter(self) -> None:
        if not self.on_approval_requested or not self.connection:
            return
        if self._presenter and not self._presenter.done():
            return
        self._presenter = asyncio.create_task(self._run_presenter(self.connection))

    async def _run_presenter(self, connection: dict) -> None:
        try:
            await _present_approvals(
                self.endpoint,
                connection["identity"],
                connection["handle"]["binding"]["instance_id"],
                self.on_approval_requested,
                self._presenter_slots,
            )
        except Exception as error:
            if self.connection is connection:
                self.last_error = error
                self.lost(connection, error)

    def start(self) -> None:
        if self.controller and not self.controller.finished:
            raise AwError("sdk_control_already_listening")
        if self.closed:
            raise AwError("instance_closed")
        self._release_paused = False
        schedule_release_retry(self, immediate=True)
        self._start_presenter()
        if self._loop is None or self._loop.done():
            self._loop = asyncio.create_task(self._reconnect())

    async def retry_release(self) -> None:
        await retry_pending_releases(self, allow_paused=self._release_paused)

    async def _reconnect(self) -> None:
        while not self.closed:
            try:
                await self.connect()
            except Exception as error:
                self.last_error = error
                if not isinstance(error, AwError) or not error.unavailable:
                    return
            await asyncio.sleep(self.reconnect_ms / 1000)

    async def stop(self) -> None:
        self._release_paused = True
        if self._presenter is not None:
            self._presenter.cancel()
            await asyncio.gather(self._presenter, return_exceptions=True)
            self._presenter = None
        try:
            if self.controller:
                await self.controller.stop()
        finally:
            for attr in ("_loop", "_release_loop"):
                task = getattr(self, attr, None)
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    setattr(self, attr, None)
            await join_reconciliation(self)

    def lost(self, connection: dict, error: AwError | None = None) -> None:
        error = error or AwError("ECONNRESET", unavailable=True)
        if self.connection is connection:
            if self._presenter and self._presenter is not asyncio.current_task():
                self._presenter.cancel()
            self.state = "unavailable"
            self.retired = None if connection.get("released") else connection
            self.connection = None
        for task in self.tasks:
            if task.connection is connection:
                task.connection_error = error
                task.fallback = self.availability == "native_fallback"

    async def task(
        self,
        *,
        cwd: str | None = None,
        environment: dict[str, str] | None = None,
        install: Callable | None = None,
    ) -> "Task":
        """Open a Scope after optional task-specific native installation confirms its routes."""
        if self.detaching:
            raise AwError("sdk_control_busy")
        if self.closed:
            raise AwError("instance_closed")
        if self.state != "ready" and self.availability == "required":
            raise AwError("instance_not_ready")
        if self.last_error and not (
            isinstance(self.last_error, AwError) and self.last_error.unavailable
        ):
            raise fresh_error(self.last_error)
        task = Task(self, self.connection, cwd=cwd, environment=environment)
        self.tasks.add(task)
        try:
            await task.open(install=install)
            if self.closed or task.closed or task._closing:
                raise AwError("instance_closed" if self.closed else "task_closed")
            return task
        except BaseException:
            await task.close_attachment()
            raise

    async def close(self) -> None:
        self.closed = True
        if self._shutdown is None:
            self._shutdown = asyncio.create_task(shutdown(self))
        closing = self._shutdown
        try:
            await drain(closing)
        finally:
            if closing.done() and self._shutdown is closing:
                self._shutdown = None

    async def __aenter__(self) -> "Instance":
        await self.connect()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()


class Task:
    """A fixed policy snapshot; a fallback task never rejoins a recovered service."""

    def __init__(
        self,
        instance: Instance,
        connection: dict | None,
        *,
        cwd: str | None = None,
        environment: dict[str, str] | None = None,
    ) -> None:
        self.instance, self.connection = instance, connection
        self.cwd = str(Path(instance.cwd if cwd is None else cwd).resolve(strict=True))
        self.environment = dict(instance.environment if environment is None else environment)
        self.fallback = connection is None
        self.routes: dict = {"events": {}, "hooks": []}
        self.tool_owners: Mapping[str, str] | None = None
        self.binding: dict | None = None
        self._acknowledged = False
        self.closed = False
        self._closing: asyncio.Task | None = None
        self._uncertain_release: tuple[dict, str] | None = None
        self._connection_error: Exception | None = None
        self.watch: ScopeWatch | None = None

    @property
    def connection_error(self) -> Exception | None:
        return self._connection_error

    @connection_error.setter
    def connection_error(self, error: BaseException | None) -> None:
        self._connection_error = None if error is None else fresh_error(error)

    @connection_error.deleter
    def connection_error(self) -> None:
        self._connection_error = None

    def _check_open(self) -> None:
        if self.instance.closed or self.closed or self._closing or self in self.instance._releases:
            raise AwError("task_closed")
        if self.connection_error and not self.fallback:
            raise fresh_error(self.connection_error)

    async def call(self, operation: dict, timeout_ms: int | None = None) -> dict | None:
        self._check_open()
        if self.fallback:
            return None
        try:
            response = await rpc(
                self.instance.endpoint,
                self.connection["identity"],
                operation,
                self.instance.timeout_ms if timeout_ms is None else timeout_ms,
            )
            if self.connection_error and not self.fallback:
                raise fresh_error(self.connection_error)
            return None if self.fallback else response["result"]
        except AwError as error:
            if error.unavailable or error.code == "stale_service":
                self.instance.lost(self.connection, error)
                if self.fallback and error.unavailable:
                    return None
            elif operation.get("method") == "sdk_callback" and error.code in (
                "event_size_limit",
                "native_input_limit",
            ):
                raise AwError("input_limit") from error
            raise

    async def open(self, *, install: Callable | None = None) -> None:
        self._acknowledged = False
        if self.fallback:
            return
        self.binding = await self.call(
            {
                "method": "open_scope",
                "parent_id": self.connection["handle"]["binding"]["instance_id"],
                "pid": os.getpid(),
                "cwd": self.cwd,
                "environment": self.environment,
            },
            timeout_ms=self.instance._prepare_timeout_ms,
        )
        if self.binding is None:
            return
        instance_id = self.binding["instance_id"]
        routes = await self.call({"method": "scope_policy", "instance_id": instance_id})
        if not self.fallback:
            if not routes and self.instance.capabilities.get("version") == SOURCE_PROTOCOL:
                raise AwError("scope_policy_unavailable")
            self.routes = routes or self.routes
            if self.instance.tool_sources is not None:
                self.tool_owners = confirm_tool_owners(self.routes, self.instance.tool_sources)
            await self.instance.installed(self.routes, install=install)
            await self.call({"method": "acknowledge_scope", "instance_id": instance_id})
            self._acknowledged = not self.fallback

    def _active_scope(self) -> bool:
        """Check local Scope validity before admitting work without an RPC."""
        return bool(
            self._acknowledged
            and self.binding
            and not (self.closed or self._closing or self.fallback or self.connection_error)
            and not (self.watch and (self.watch.error or self.watch.closed))
            and self.instance.state == "ready"
            and not (self.instance.closed or self.instance.detaching)
            and self in self.instance.tasks
            and self.connection is not None
            and self.connection is self.instance.connection
            and not self.connection.get("released")
        )

    async def watch_scope(
        self,
        *,
        probe: Callable | None = None,
        on_failure: Callable | None = None,
    ) -> ScopeWatch:
        """Renew native bridge validity until this Task closes after native drain."""
        if (
            self.fallback
            or self.binding is None
            or self.watch is not None
        ):
            raise AwError("scope_watch_unavailable")
        self.watch = ScopeWatch(self, probe, on_failure)
        await self.watch.start()
        return self.watch

    async def invoke_native(self, hook: dict, payload: dict, *, verify_native: Callable | None = None) -> tuple[int, bytes, bytes]:
        try:
            return await self._invoke_step(hook, payload, verify_native)
        except BaseException as error:
            await self.abort_event(hook, payload, error)
            raise

    async def abort_event(self, hook: dict, payload: dict, cause: BaseException | None = None) -> None:
        if isinstance(cause, AwError) and cause.code in (
            "sdk_tool_source_mismatch", "sdk_tool_unassigned"
        ):
            return
        await drain(self._abort_event(hook, payload, cause))

    async def _abort_event(self, hook: dict, payload: dict, cause: BaseException | None) -> None:
        try:
            await self.close_event(hook, payload, cause)
        except (Exception, asyncio.CancelledError) as failure:
            # Normalization rejects invalid input before the Service opens an event.
            if isinstance(failure, AwError) and failure.code == "sdk_input_invalid":
                return
            if self.connection_error is None:
                self.connection_error = AwError("event_cleanup_failed")
            logging.getLogger(__name__).warning("AW event cleanup failed error=%s", type(failure).__name__)

    async def close_event(self, hook: dict, payload: dict, _cause: BaseException | None = None) -> None:
        """Drain an interrupted event using its original Scope and correlation."""
        await close_task_event(self, hook, payload, rpc, _cause)

    async def _invoke_step_raw(
        self, hook: dict, payload: dict, check_snapshot: Callable | None = None
    ) -> tuple[int, bytes, bytes, Any]:
        self._check_open()
        if self.fallback:
            return 0, b"", b"", None
        result = await self.call(
            {
                "method": "sdk_callback",
                "instance_id": self.binding["instance_id"],
                "event": hook["event"],
                "step_id": hook["step"],
                "native_input": payload,
                "close": False,
            },
            max(self.instance.timeout_ms, hook.get("budget_ms", 0) + 1000),
        )
        if result and "approval_pending" in result:
            return await poll_approval(
                self.call, self.binding["instance_id"], result, payload, check_snapshot
            )
        if result is None:
            return 0, b"", b"", None
        if type(result.get("code")) is not int or result["code"] not in (0, 2):
            raise AwError("invalid_callback_response")
        outputs = []
        for key in ("stdout", "stderr"):
            value = result.get(key)
            if (
                not isinstance(value, list)
                or len(value) > 1024 * 1024
                or any(type(n) is not int or not 0 <= n <= 255 for n in value)
            ):
                raise AwError("invalid_callback_response")
            outputs.append(bytes(value))
        return result["code"], outputs[0], outputs[1], reply_directive(result)

    async def _invoke_step(self, hook: dict, payload: dict, check_snapshot: Callable | None = None) -> tuple[int, bytes, bytes]:
        code, stdout, stderr, _ = await self._invoke_step_raw(hook, payload, check_snapshot)
        return code, stdout, stderr

    async def _invoke_semantic(
        self, hook: dict, payload: dict, check_snapshot: Callable | None = None
    ) -> tuple[int, Any]:
        try:
            code, _, _, directive = await self._invoke_step_raw(
                hook, payload, check_snapshot
            )
            return code, directive
        except BaseException as error:
            await self.abort_event(hook, payload, error)
            raise

    async def emit(self, event: str, payload: dict, *, verify_native: Callable | None = None, string_binding: bool = False) -> dict[str, Any]:
        """Emit at an installed boundary; caller adopts block, rewrites and withholding."""
        self._check_open()
        if self.instance.capabilities.get("adapter") != "sdk":
            raise AwError("semantic_profile_required")
        if event not in self.instance.capabilities["events"]:
            raise AwError("semantic_event_unavailable")
        if (self.tool_owners and event in self.tool_owners
                and payload.get("aw_tool_source") != self.tool_owners[event]):
            raise AwError("sdk_tool_source_mismatch")
        native = {**deepcopy(payload), "api_version": "aw-hook-source/v1", "event": event}
        check_snapshot = None
        interactive = (
            self.routes.get("events", {}).get(event, {}).get("approval_timeout_ms")
        )
        if event == "permission.request" and not interactive:
            raise AwError("approval_unavailable")
        hooks = [hook for hook in self.routes["hooks"] if hook["event"] == event]
        if event == "permission.request" and not any(
            matches_tool(h.get("event_tools", ["*"]), native["name"], native.get("native_name"))
            for h in hooks
        ):
            return {"decision": "continue", "coverage": "not_configured"}
        if interactive:
            check_snapshot = approval_snapshot(native, payload, self.cwd, verify_native)

        updated_input: dict[str, Any] | None = None
        replacement_json = None
        replaced_result: Any = _UNSET
        for hook in hooks:
            code, directive = await self._invoke_semantic(hook, native, check_snapshot)
            if code == 2:
                return {"decision": "block", "coverage": "checked", **(directive or {})}
            if self.fallback:
                break
            if directive is not None:
                kind, value = parse_sdk_directive(event, directive, string_binding)
                if kind == "withhold":
                    return {"decision": "withhold", "coverage": "checked"}
                if kind == "replace_input":
                    updated_input = value
                    if string_binding:
                        replacement_json = directive.get("input_json")
                elif kind == "replace_result":
                    replaced_result = value
        if interactive and self.fallback:
            raise AwError("approval_unavailable")
        reply: dict[str, Any] = {
            "decision": "continue",
            "coverage": (
                "unavailable" if self.fallback else "checked" if hooks else "not_configured"
            ),
        }
        if updated_input is not None:
            reply["updated_input"] = updated_input
        if replacement_json is not None:
            reply["updated_input_json"] = replacement_json
        if replaced_result is not _UNSET:
            reply["replaced_result"] = replaced_result
        return reply

    async def close(self) -> None:
        if self.closed:
            self.instance.tasks.discard(self)
            self.instance._releases.pop(self, None)
            return
        self._acknowledged = False
        if self._closing is None:
            self._closing = asyncio.create_task(self._release())
        closing = self._closing
        try:
            await asyncio.shield(closing)
        finally:
            if closing.done() and self._closing is closing:
                self._closing = None

    async def close_attachment(self) -> None:
        """Retire drained attachment work without overriding native completion."""
        first_failure = self not in self.instance._releases
        try:
            await self.close()
        except Exception as error:
            if first_failure:
                logging.getLogger(__name__).warning("AW release pending error=%s", type(error).__name__)
        finally:
            if not self.closed:
                self.environment.clear()
                if self.watch is not None and self.watch.closed:
                    self.watch = None
                # Rotate uncertain releases fairly. Only the original identity can retry.
                self.instance._releases.pop(self, None)
                self.instance._releases[self] = None
                schedule_release_retry(self.instance)

    async def _release(self) -> None:
        await release_task(self, rpc)

    async def __aenter__(self) -> "Task":
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()
