"""Per-Agent admission and native invocation ownership over the shared AW ledger."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
import os
import re
from typing import Any
from uuid import uuid4

from agentscope.message import TextBlock, ToolResultState
from agentscope.middleware import MiddlewareBase
from agentscope._utils._common import _json_loads_with_repair
from agentscope.tool import ToolResponse, _toolkit

from .aw_private import clear_execution, current_execution, public_execution, validate_execution
from .aw_scope import Scope
from .aw_submission import SubmissionDenied, check_submission
from .aw_skill import skill_context
from .plugin import enforces_tool, final_chunk, unavailable_tool, withheld_response


class ResidentFailure(RuntimeError):
    """Fail closed at the verified native dispatch and delivery boundaries."""


class DispatchRejected(ResidentFailure):
    """A fixed refusal can be delivered because native dispatch has not started."""

    message = "Tool arguments changed after authorization. The tool was not executed."


current_call: ContextVar[Any] = ContextVar("aw_qwenpaw_invocation", default=None)


def frozen(value: Any) -> str:
    """Preserve Python integers exactly before the shared binary64 wire digest."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


CLEANUP_TIMEOUT = 60
CANCEL_TIMEOUT = 1
pending_cleanup: set[asyncio.Future] = set()
cleanup_failed = False
cleanup_deadline: ContextVar[Any] = ContextVar("aw_qwenpaw_cleanup_deadline", default=None)


def check_cleanup():
    if cleanup_failed:
        raise ResidentFailure("AW native cleanup failed; worker restart required")


def retain_cleanup(task):
    """Retain timed-out original work and retrieve its eventual exception."""
    pending_cleanup.add(task)
    def finished(done):
        pending_cleanup.discard(done)
        if not done.cancelled():
            done.exception()
    task.add_done_callback(finished)


def fence_cleanup(stage: str, error_type: type[BaseException]):
    """Prevent another Agent from inheriting uncertain process cleanup state."""
    global cleanup_failed
    if cleanup_failed:
        return
    cleanup_failed = True
    # Exception messages and tracebacks may contain private tool or lease data.
    logging.getLogger(__name__).error(
        "AW native cleanup failed; worker restart required stage=%s error=%s",
        stage, error_type.__name__,
    )


async def settle(
    operation: Any, timeout: float | None = None, *, stage: str = "settle", fence_on_failure: bool = False
) -> Any:
    """Join owned work within one inherited budget, including cancellation drain."""
    loop = asyncio.get_running_loop()
    budget = CLEANUP_TIMEOUT if timeout is None else timeout
    deadline = loop.time() + budget
    inherited = cleanup_deadline.get()
    if inherited is not None:
        deadline = min(deadline, inherited)
    token = cleanup_deadline.set(deadline)
    task = asyncio.ensure_future(operation)
    cleanup_deadline.reset(token)
    cancelled = False
    cancel_budget = min(CANCEL_TIMEOUT, max(0, deadline - loop.time()) / 10)
    while not task.done() and loop.time() < deadline - cancel_budget:
        try:
            await asyncio.wait({task}, timeout=max(0, deadline - cancel_budget - loop.time()))
        except asyncio.CancelledError:
            cancelled = True
    if not task.done():
        fence_cleanup(stage, TimeoutError)
        retain_cleanup(task)
        task.cancel()
        # Retain cancellation-resistant original work until its actual exit.
        # All nested cleanup and this join share the caller's absolute deadline.
        while not task.done() and loop.time() < deadline:
            try:
                await asyncio.wait({task}, timeout=max(0, deadline - loop.time()))
            except asyncio.CancelledError:
                cancelled = True
        raise ResidentFailure("AW native cleanup deadline exceeded; worker restart required")
    # A cancelled child leaves cleanup unconfirmed. A cancelled waiter can
    # propagate cancellation once the child has confirmed successful cleanup.
    try:
        result = task.result()
    except BaseException as error:
        if fence_on_failure:
            fence_cleanup(stage, type(error))
        raise
    if cancelled:
        raise asyncio.CancelledError()
    return result


@dataclass(eq=False)
class Invocation:
    owner: Any
    call: Any
    sequence: int | None
    arguments: str
    identity: str = field(default_factory=lambda: str(uuid4()))
    hooks: set[asyncio.Task] = field(default_factory=set)
    native_done: bool = False
    skip_registration: bool = False
    local_only: bool = False
    native_input_checked: bool = False
    rejection: str | None = None
    offloaded: bool = False
    foreground_done: bool = False
    background_done: bool = False
    failure: bool = False
    entry: Any = None
    supervisor: Any = None
    coordinator_stream: Any = None
    coordinator_closing: Any = field(default_factory=asyncio.Lock)
    coordinator_closed: bool = False
    retirement: Any = None
    retired: bool = False
    updated_input: dict | None = None

    def drained(self):
        task = self.entry.background_task if self.entry is not None else None
        return (self.native_done and (task is None or task.done())
                and all(hook.done() for hook in self.hooks)
                and (self.coordinator_stream is None or self.coordinator_closed)
                and (not self.offloaded or self.background_done))

    async def close_coordinator(self):
        async with self.coordinator_closing:
            if self.coordinator_stream is not None:
                try:
                    await self.coordinator_stream.aclose()
                    self.coordinator_closed = True
                except ResidentFailure:
                    # Native parent cancellation attempts final delivery again.
                    # Once cleanup is confirmed, keep the failed owner fenced
                    # while allowing that already-rejected generator to close.
                    if not self.native_done or not (self.failure or self.owner.failed):
                        raise
                except BaseException as error:
                    self.failure = self.owner.failed = True
                    fence_cleanup("coordinator_close", type(error))
                    raise
                finally:
                    # A raising async-generator finalizer may still have exited.
                    # Unknown streams retain their lease until closure is proven.
                    if getattr(self.coordinator_stream, "ag_frame", False) is None:
                        self.coordinator_closed = True

    def reject_dispatch(self, reason=DispatchRejected.message):
        # Keep the invocation denied even if native middleware catches the error.
        self.rejection = self.rejection or reason
        raise DispatchRejected(self.rejection)

    def check(self, call: Any = None, *, dispatch: bool = False, expected: str | None = None) -> str | None:
        self.owner.check()
        if self.failure or self.owner.active.get(self.identity) is not self:
            raise ResidentFailure("AW invocation is failed or retired")
        if call is None:
            return
        if call.id == self.call.id and call.name == self.call.name:
            if self.rejection:
                self.reject_dispatch()
            try:
                effective = frozen(json.loads(call.input))
            except (TypeError, ValueError, RecursionError):
                effective = None
            if effective == (self.arguments if expected is None else expected):
                return effective
            if dispatch and not self.native_input_checked:
                if effective is not None and self.owner.accepts_native_input(self):
                    return effective
                self.reject_dispatch()
        self.failure = True
        self.owner.failed = True
        raise ResidentFailure("AW native invocation identity or arguments changed")

    def payload(self, event: str, response: Any = None) -> dict[str, Any]:
        result = {
            "event": event, "session_id": self.owner.session,
            "aw_invocation_id": self.identity,
            "tool_call": self.call.model_dump(mode="json"),
        }
        if getattr(self, "mcp_dispatch", None) is not None:
            result["aw_mcp_context"] = self.mcp_dispatch.payload()
        if response is not None:
            result["tool_response"] = response.model_dump(mode="json")
        # Redaction is mandatory before crossing any external Hook boundary.
        visible_call = dict(result["tool_call"])
        if frozen(self.owner.lease.redact(json.loads(visible_call["input"]))) != self.arguments:
            raise ResidentFailure("AW credentials must stay outside authorization-bearing tool input")
        result["tool_call"] = visible_call
        if response is not None:
            result["tool_response"] = self.owner.lease.redact(result["tool_response"])
        return result


class ResidentMiddleware(MiddlewareBase):
    """One request scope survives until all its Coordinator work has drained."""

    def __init__(self, config: dict, evaluate: Any, context: Any) -> None:
        self.started_sessions = config.setdefault("started_sessions", set())
        self.root_config = {**config, "adapter": "qwenpaw"}
        self.config = dict(self.root_config)
        self.evaluate = evaluate
        self.context = context
        self.scope = self.create_scope(self.config)
        self.scope.probe = self.check_seams
        self.scope.on_failure = self.bridge_failed
        self.active: dict[str, Invocation] = {}
        self.sequence = 0
        self.failed = False
        self.request_done = False
        self.opened = False
        self.issuing = asyncio.Lock()
        self.closing = asyncio.Lock()
        self.lease = None
        self.private = False
        self.lease_context = None
        self.lease_entered = False
        self.acquisition_finished = True
        self.request_released = False
        self.session = None
        self.agent = None
        self.reply_stream = None
        self.reply_task = None

    def create_scope(self, config):
        return Scope(config)

    isolated_attachment = False

    def check_worker(self):
        if not self.isolated_attachment:
            check_cleanup()

    def check(self) -> None:
        self.check_worker()
        self.scope.check()
        if self.failed or self.agent is None:
            raise ResidentFailure("AW Agent admission or native execution failed")
    def bridge_failed(self, error):
        self.failed = True

    def check_seams(self):
        if self.failed:
            raise ResidentFailure("AW Agent native execution failed")
        if self.agent is None:
            raise ResidentFailure("AW Agent admission is incomplete")
        # Native HTTP readiness can precede the plugin's assembly acknowledgement.
        if not all(hasattr(self.agent, name) for name in (
                "_aw_managed_acting_impl", "_aw_managed_parser",
                "_aw_managed_toolkit", "_aw_managed_toolkit_call")):
            self.failed = True
            raise ResidentFailure("AW Agent native assembly is incomplete")
        if (self not in self.agent._reply_middlewares
                or self not in self.agent._acting_middlewares
                or self.agent._acting_impl is not self.agent._aw_managed_acting_impl
                or _toolkit._json_loads_with_repair is not self.agent._aw_managed_parser
                or self.agent.toolkit is not self.agent._aw_managed_toolkit
                or getattr(self.agent.toolkit, "call_tool", None) is not self.agent._aw_managed_toolkit_call):
            self.failed = True
            raise ResidentFailure("AW required Agent middleware was removed")

    def on_reply(self, agent, input_kwargs, next_handler):
        if self.reply_stream is not None and self.reply_stream.ag_frame is not None:
            raise ResidentFailure("AW concurrent replies require separate Agent instances")
        stream = self._on_reply(agent, input_kwargs, next_handler)
        self.reply_stream = stream
        return stream

    async def _on_reply(self, agent, input_kwargs, next_handler):
        self.check_worker()
        self.reply_task = asyncio.current_task()
        if self.opened:
            if not self.request_released or (self.failed and (not self.isolated_attachment or self.active)):
                raise ResidentFailure("AW previous request has not completed cleanup")
            reply_stream = self.reply_stream
            self.__init__(self.root_config, self.evaluate, self.context)
            self.reply_stream = reply_stream
            self.reply_task = asyncio.current_task()
        self.opened = True
        self.agent = agent
        self.session = agent.state.session_id
        factory = getattr(self.context, "aw_execution_factory", public_execution)
        if factory is not public_execution and getattr(self.context, "aw_environment_version", None) != 1:
            raise ResidentFailure("AW task credentials require the native environment extension")
        self.private = factory is not public_execution
        stream = None
        try:
            cwd = str(getattr(self.context, "workspace_dir", os.getcwd()))
            if self.root_config.get("resident_policy_reload"):
                await settle(self.scope.reserve(), stage="scope_reserve")
            self.lease_context = factory()
            self.acquisition_finished = False
            await settle(self.acquire_lease(), stage="lease_acquire")
            if self.root_config.get("resident_policy_reload"):
                await self.scope.open(cwd, self.lease.hook_environment, acknowledge=False)
                from .plugin import validate_hooks
                policy = await self.scope.policy()
                if not isinstance(policy, dict) or not isinstance(policy.get("policy_revision"), str) or not re.fullmatch(r"[a-f0-9]{64}", policy["policy_revision"]):
                    raise ResidentFailure("AW resident policy handoff is malformed")
                validate_hooks(policy)
                # Keep launch identity and executable fields outside the snapshot.
                self.config = {**self.root_config, "policy_revision": policy["policy_revision"],
                               "hooks": json.loads(json.dumps(policy["hooks"]))}
                await self.scope.acknowledge()
            else:
                await self.scope.open(cwd, self.lease.hook_environment)
            self.check()
            from .plugin import observe_session_start
            await observe_session_start(
                self.started_sessions, self.session, self.config["hooks"], self.scope
            )
            await check_submission(self, input_kwargs)
            self.check()
            stream = next_handler(**input_kwargs)
            while True:
                self.reply_task = asyncio.current_task()
                try:
                    value = await anext(stream)
                except StopAsyncIteration:
                    break
                self.check()
                await self.observe_turn_stop(value)
                yield value
        except SubmissionDenied:
            raise
        except BaseException:
            self.failed = True
            raise
        finally:
            try:
                if stream is not None:
                    async def close_stream():
                        await stream.aclose()

                    await settle(close_stream(), stage="reply_close", fence_on_failure=True)
            except BaseException:
                self.failed = True
                raise
            finally:
                self.request_done = True
                try:
                    await settle(self.drain_foreground(), stage="foreground_drain", fence_on_failure=True)
                except BaseException:
                    self.failed = True
                    raise
                finally:
                    await settle(self.close_if_drained(), stage="request_close")

    async def observe_turn_stop(self, value):
        hooks = [hook for hook in self.config["hooks"] if hook["event"] == "turn.stop"]
        if not hooks:
            return
        from agentscope.event import ReplyEndEvent

        if not isinstance(value, ReplyEndEvent) or value.session_id != self.session:
            return
        payload = {"event": "turn.stop", "session_id": value.session_id,
                   "turn_id": value.reply_id, "reason": str(value.finished_reason)}
        for hook in hooks:
            try:
                middleware = self.evaluate(self.config, hook)
                middleware.scope = self.scope
                code, stdout, _stderr = await middleware._invoke(payload)
                if code != 0 or stdout.strip():
                    raise ResidentFailure("invalid_turn_stop_response")
            except (OSError, TimeoutError, ValueError, RuntimeError) as error:
                logging.getLogger(__name__).error(
                    "AW turn.stop step %s failed: %s", hook["step"], type(error).__name__
                )

    async def acquire_lease(self):
        # Keep the original acquisition owned when a cancelled caller stops
        # waiting. A late lease is retired without entering native execution.
        try:
            self.lease = await self.lease_context.__aenter__()
            self.lease_entered = True
            validate_execution(self.lease)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise ResidentFailure("AW private execution acquisition failed") from None
        finally:
            self.acquisition_finished = True
            if self.request_done:
                await self.close_if_drained()

    async def drain_foreground(self):
        # Closing an outer AgentScope generator does not close its nested
        # children. Join the exact Coordinator tasks before retiring leases.
        async with self.issuing:
            # Foreground failures invalidate previously healthy offloads too.
            # Defer them until foreground cleanup settles, regardless of insertion order.
            calls = sorted(self.active.values(), key=lambda call: call.offloaded)
        failure = None
        for call in calls:
            if call.offloaded and not self.failed:
                continue
            try:
                call.foreground_done = True
                task = call.entry.background_task if call.entry is not None else None
                if task is not None:
                    if not task.done():
                        task.cancel()
                    await settle(asyncio.gather(task, return_exceptions=True), stage="native_join")
                else:
                    call.native_done = True
                if call.coordinator_stream is not None:
                    await settle(self.owned(call, call.close_coordinator()), stage="coordinator_close")
                if call.supervisor is not None:
                    await settle(asyncio.gather(call.supervisor, return_exceptions=True), stage="supervisor_join")
                if self.active.get(call.identity) is call and call.native_done:
                    await self.retire(call)
            except BaseException as error:
                # One failed acknowledgement must not strand another invocation's
                # original task. Every join retains the inherited cleanup deadline.
                self.failed = True
                fence_cleanup("invocation_drain", type(error))
                if failure is None:
                    failure = error
        if failure is not None:
            raise failure

    async def owned(self, invocation, operation):
        token = current_call.set(invocation)
        private_token = current_execution.set(self.lease)
        try:
            return await operation
        finally:
            current_execution.reset(private_token)
            current_call.reset(token)

    async def close_if_drained(self):
        async with self.closing:
            if not self.request_done or not self.acquisition_finished or self.request_released:
                return
            if self.active and not (self.failed and all(call.drained() for call in self.active.values())):
                return
            try:
                await self.scope.close()
            except BaseException as error:
                self.failed = True
                fence_cleanup("scope_close", type(error))
                raise
            finally:
                try:
                    if self.lease is not None or self.lease_entered:
                        await self.lease_context.__aexit__(None, None, None)
                except asyncio.CancelledError as error:
                    self.failed = True
                    fence_cleanup("lease_release", type(error))
                    raise
                except Exception as error:
                    self.failed = True
                    fence_cleanup("lease_release", type(error))
                    raise ResidentFailure("AW private cleanup failed; worker restart required") from None
                finally:
                    clear_execution(self.lease)
                    self.lease = None
                    self.lease_entered = False
            # The task stays busy until both the child scope and application-owned
            # credential finalizer have acknowledged their complete cleanup.
            if self.root_config.get("resident_policy_reload"):
                check_cleanup()
                try:
                    await self.scope.release()
                except BaseException as error:
                    self.failed = True
                    fence_cleanup("scope_release", type(error))
                    raise
            self.request_released = True

    def reserve(self, invocation, tool):
        return len(self.active) < self.scope.invocation_limit

    def checks_input(self, call):
        return any(h["event"] == "tool.before" and h.get("assurance") != "best_effort" and enforces_tool(h, call.name) for h in self.config["hooks"])

    def accepts_native_input(self, invocation):
        # Private execution and MCP keep their independent argument bindings.
        if self.private or getattr(invocation, "mcp_dispatch", None) is not None:
            return False
        return (invocation.sequence is None and not invocation.local_only
                and (self.isolated_attachment or any(h["event"] == "tool.after" for h in self.config["hooks"]))
                and not self.checks_input(invocation.call))

    async def register(self, invocation, arguments, tool=None):
        # Serialize issuance, including deferred registration after native staging.
        # Publish the sequence only on acknowledgement so cancellation can retire it.
        async with self.issuing:
            self.check()
            sequence = self.sequence + 1
            if tool is not None and getattr(tool, "is_mcp", False):
                from .aw_mcp import bind_mcp_invocation
                bind_mcp_invocation(tool, invocation, sequence)
            invocation.payload("tool.before")
            # Registration bounds the compact JSON input, including field names.
            if len(json.dumps(arguments, ensure_ascii=False, separators=(",", ":")).encode()) > 1024 * 1024:
                logging.getLogger(__name__).warning("AW invocation input exceeds the registration limit")
                invocation.local_only = True
            else:
                registered = await self.scope.register(sequence, invocation.identity, invocation.call.name, arguments)
                invocation.local_only = registered is False
            if invocation.local_only:
                return
            self.sequence = invocation.sequence = sequence

    async def prepare_dispatch(self, invocation, effective):
        if invocation.sequence is not None or invocation.local_only:
            return
        # No selected precondition was evaluated. Bind the actual execution copy
        # before dispatch, keeping the Coordinator's original request unchanged.
        invocation.call.input = invocation.arguments = effective
        await settle(self.register(invocation, json.loads(effective)), stage="invocation_register")
        denied = await self.hooks(invocation, "tool.before")
        if denied is not None and invocation.local_only:
            invocation.reject_dispatch("AW could not verify the required check. The tool was not executed.")
        if denied is not None or invocation.updated_input is not None:
            raise ResidentFailure("Unexpected decision on an unselected native input")

    def withhold(self, call):
        # A task-private redactor may need adjacent chunks to recognize a secret.
        # Withhold native/UI chunks and redact the accumulated response instead.
        return self.private or any(h["event"] == "tool.after"
                                   and h.get("assurance") != "best_effort"
                                   and (h["on_error"] == "withhold_result" or h.get("replace_result", False))
                                   and enforces_tool(h, call.name)
                                   for h in self.config["hooks"])

    async def hooks(self, invocation, event, response=None):
        invocation.check()
        hooks = [h for h in self.config["hooks"] if h["event"] == event]
        if invocation.local_only:
            legacy_strict = any("assurance" not in h and h["event"] == "tool.after" and h["on_error"] == "withhold_result"
                                and enforces_tool(h, invocation.call.name) for h in self.config["hooks"])
            if legacy_strict and not self.isolated_attachment:
                raise ResidentFailure("AW cannot register a required result check")
            if event == "tool.before" and (
                legacy_strict or self.private or getattr(invocation, "mcp_dispatch", None) is not None
                or self.checks_input(invocation.call)
            ):
                return ToolResponse(id=invocation.call.id, state=ToolResultState.DENIED,
                                    content=[TextBlock(text="AW could not check the input. The tool was not executed.")])
            if event == "tool.after" and not invocation.rejection and self.withhold(invocation.call):
                return withheld_response(invocation.call.id)
            return response
        if event == "tool.after":
            hooks.reverse()
        for hook in hooks:
            middleware = self.evaluate(self.config, hook)
            middleware.scope = self.scope
            replacement = await middleware._run(invocation.payload(event, response))
            if isinstance(replacement, dict) and "aw_updated_input" in replacement:
                invocation.updated_input = replacement["aw_updated_input"]
                continue
            if replacement is not None:
                if event == "tool.before":
                    return replacement
                response = replacement
        return response

    async def retire(self, invocation):
        # Foreground close, background supervision and request drain can race.
        # Share the one acknowledgement; never retry an uncertain finish RPC.
        if invocation.retirement is None:
            invocation.retirement = asyncio.create_task(self._retire(invocation))
            retain_cleanup(invocation.retirement)
        await asyncio.shield(invocation.retirement)

    async def _retire(self, invocation):
        if invocation.retired:
            return
        if self.active.get(invocation.identity) is not invocation:
            raise ResidentFailure("AW native invocation ownership lost")
        try:
            await invocation.close_coordinator()
            if not invocation.drained():
                raise ResidentFailure("AW retirement preceded confirmed native drain")
            if invocation.sequence is not None:
                await self.scope.finish(invocation.sequence, invocation.identity)
            invocation.retired = True
            del self.active[invocation.identity]
        except BaseException as error:
            invocation.failure = self.failed = True
            fence_cleanup("invocation_retire", type(error))
            raise
        finally:
            await self.close_if_drained()

    @skill_context
    async def on_acting(self, agent, input_kwargs, next_handler):
        self.check()
        call = input_kwargs["tool_call"]
        tool = await agent.toolkit.check_tool_available(call.name, agent.state.tool_context.activated_groups)
        arguments = _json_loads_with_repair(call.input, tool.input_schema)
        # Freeze the native parser's effective input before policy/registration.
        # Native dispatch reparses this canonical input under an exact guard.
        call.input = frozen(arguments)
        self.check()
        invocation = Invocation(self, call.model_copy(deep=True), None, frozen(arguments))
        if not self.reserve(invocation, tool):
            if self.isolated_attachment:
                denied = unavailable_tool(call.id)
                yield final_chunk(denied)
                yield denied
                return
            raise ResidentFailure("AW active invocation capacity exceeded")
        self.active[invocation.identity] = invocation
        stream = None
        terminal = None
        try:
            deferred = not getattr(tool, "is_mcp", False) and self.accepts_native_input(invocation)
            denied = None
            if deferred:
                invocation.payload("tool.before")
            else:
                await settle(self.register(invocation, arguments, tool), stage="invocation_register")
                denied = await self.hooks(invocation, "tool.before")
            updated = invocation.updated_input
            if denied is None and updated is not None:
                call.input = frozen(updated)
                invocation.call.input = call.input
                invocation.arguments = frozen(updated)
            if denied is not None:
                terminal = denied if invocation.local_only else await self.hooks(invocation, "tool.after", denied)
                invocation.native_done = True
            else:
                stream = next_handler(**input_kwargs)
                while True:
                    try:
                        value = await self.owned(invocation, anext(stream))
                    except StopAsyncIteration:
                        break
                    invocation.check()
                    if terminal is not None:
                        raise ResidentFailure("AW native output followed a terminal response")
                    if isinstance(value, ToolResponse):
                        if not invocation.offloaded and not invocation.native_done:
                            raise ResidentFailure("AW result preceded native cleanup")
                        terminal = value
                    elif not self.withhold(call):
                        yield value
        except BaseException:
            if invocation.entry is None:
                invocation.native_done = True
            invocation.failure = True
            self.failed = True
            raise
        finally:
            try:
                if stream is not None:
                    await settle(self.owned(invocation, stream.aclose()), stage="tool_stream_close")
            finally:
                invocation.foreground_done = True
                if (self.active.get(invocation.identity) is invocation and invocation.native_done
                        and (not invocation.offloaded or invocation.background_done)):
                    try:
                        await settle(self.owned(invocation, invocation.close_coordinator()), stage="coordinator_close")
                    finally:
                        if invocation.drained():
                            await settle(self.retire(invocation), stage="invocation_retire")
        if terminal is not None:
            if invocation.failure or self.failed:
                raise ResidentFailure("AW rejected unverified native delivery")
            if not invocation.offloaded and (invocation.rejection or self.withhold(call)):
                yield final_chunk(terminal)
            yield terminal
