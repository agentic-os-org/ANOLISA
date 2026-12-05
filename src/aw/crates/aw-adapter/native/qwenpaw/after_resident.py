"""Bind the existing resident guard at the first tool using SDK-owned RPCs."""

import asyncio
import logging
import os
from copy import deepcopy

from agentscope.tool import ToolChunk
from aw_sdk import Admission, AwError
from .aw_resident import ResidentMiddleware
from .aw_private import public_execution
from .aw_submission import SubmissionDenied
from .plugin import unavailable_tool, withheld_response


class DeferredScope:
    """Keep local reply ownership until a first tool fixes the immutable policy."""

    def __init__(self, owner, plugin):
        self.owner, self.plugin = owner, plugin
        self.pid = os.getpid()
        self.task = None
        self.admission = None
        self.closed = False
        self.environment = None
        self.cwd = None
        self.invocation_limit = 0
        self.policy_revision = None
        self.watch = None
        self.preparing = None
        self.unavailable = False
        self.probe = None
        self.on_failure = None

    def check(self, *, cleanup=False):
        if self.pid != os.getpid() or self.closed or self.environment is None:
            raise AwError("after_scope_unavailable")
        if not cleanup and self.probe is not None:
            self.probe()

    async def open(self, cwd, environment):
        if self.environment is not None or self.closed:
            raise AwError("after_scope_reopened")
        self.cwd = os.path.realpath(cwd)
        self.environment = dict(environment)
        self.admission = Admission(
            self.plugin.instance,
            events=list(self.plugin.instance.capabilities["events"]),
            timeout_ms=self.plugin.attach_timeout_ms,
            cwd=self.cwd,
            environment=self.environment,
        )
        first_reply = (
            "session.start" in self.plugin.instance.capabilities["events"]
            and self.owner.session not in self.owner.started_sessions
        )
        if self.plugin.input_enabled or first_reply:
            try:
                await self.ensure()
            except Exception as error:
                self.degrade("admission", error)
                if self.plugin.input_enabled:
                    raise SubmissionDenied("AW could not check the submission") from None
                return
            # An enabled event can have no steps in this Task's routes.
            if first_reply and not any(hook["event"] == "session.start" for hook in self.task.routes["hooks"]):
                self.owner.started_sessions.add(self.owner.session)

    async def ensure(self):
        if self.preparing is None:
            self.preparing = asyncio.create_task(self.prepare())
        await asyncio.shield(self.preparing)
        self.check()

    def degrade(self, stage, error):
        if self.owner.private:
            raise error
        if not self.unavailable:
            logging.getLogger(__name__).warning(
                "AW attachment unavailable stage=%s error=%s", stage, type(error).__name__
            )
        self.unavailable = True

    async def prepare(self):
        await self.admission.prepare_attached()
        async with asyncio.timeout(self.plugin.attach_timeout_ms / 1000):
            self.check()
            self.task = self.admission.task
            self.plugin.ready(self.task.routes)
            self.owner.config = {
                **self.owner.root_config,
                "hooks": deepcopy(self.task.routes["hooks"]),
                "policy_revision": self.task.routes["policy_revision"],
            }
            activation = await self.call("enable_invocations")
            self.invocation_limit = activation["invocations_per_binding"]
            self.watch = await self.task.watch_scope(probe=self.probe, on_failure=self.on_failure)
            self.policy_revision = self.watch.policy_revision

    async def call(self, method, **fields):
        if self.task is None:
            raise AwError("after_scope_not_admitted")
        return await self.task.call(
            {
                "method": method,
                "instance_id": self.task.binding["instance_id"],
                **fields,
            }
        )

    async def validate(self):
        self.check()
        if self.task is None:
            raise AwError("after_scope_not_admitted")
        if not self.unavailable:
            try:
                await self.watch.validate()
            except Exception as error:
                self.degrade("watch", error)

    async def register(self, sequence, call_id, name, arguments):
        await self.validate()
        if not self.unavailable:
            try:
                await self.call("register_invocation", sequence=sequence, call_id=call_id,
                                tool_name=name, input=arguments)
                return True
            except Exception as error:
                self.degrade("register", error)
        return False

    async def finish(self, sequence, call_id):
        self.check(cleanup=True)
        try:
            await self.call("finish_invocation", sequence=sequence, call_id=call_id)
        except Exception as error:
            self.degrade("finish", error)

    async def invoke_native(self, hook, payload):
        await self.validate()
        if self.unavailable:
            raise AwError("attachment_unavailable")
        return await self.task.invoke_native(hook, payload)

    async def close(self):
        if self.closed:
            return
        if self.preparing is not None:
            if not self.preparing.done():
                self.preparing.cancel()
            await asyncio.gather(self.preparing, return_exceptions=True)
        if self.admission is not None:
            await self.admission.close(attachment=not self.owner.private)
        self.closed = True
        if self.environment is not None:
            self.environment.clear()


class DeferredResident(ResidentMiddleware):
    """Reuse native drain, stream withholding and checked event publication."""

    def create_scope(self, config):
        return DeferredScope(self, config["deferred_plugin"])

    @property
    def isolated_attachment(self):
        return getattr(self.context, "aw_execution_factory", public_execution) is public_execution

    def bridge_failed(self, error):
        if self.private:
            super().bridge_failed(error)
        else:
            self.scope.degrade("watch", error)

    async def hooks(self, invocation, event, response=None):
        invocation.check()
        try:
            return await super().hooks(invocation, event, response)
        except Exception as error:
            invocation.check()
            self.scope.degrade(event, error)
            if event == "tool.after" and self.withhold(invocation.call):
                return withheld_response(invocation.call.id)
            if event == "tool.before" and self.checks_input(invocation.call):
                return unavailable_tool(invocation.call.id)
            return response

    async def observe_turn_stop(self, value):
        # Tool-free replies can reach the terminal boundary before the lazy Scope opens.
        if "turn.stop" in self.scope.plugin.instance.capabilities["events"]:
            from agentscope.event import ReplyEndEvent

            if isinstance(value, ReplyEndEvent) and self.scope.task is None:
                if self.scope.plugin.instance.state != "ready":
                    return
                try:
                    await self.scope.ensure()
                except Exception as error:
                    # The terminal event already exists. A report failure cannot
                    # replace the framework's own terminal result.
                    self.scope.degrade("turn.stop", error)
                    return
        await super().observe_turn_stop(value)

    async def on_acting(self, agent, input_kwargs, next_handler):
        try:
            await self.scope.ensure()
        except Exception as error:
            self.check()
            self.scope.degrade("admission", error)
            denied = unavailable_tool(input_kwargs["tool_call"].id)
            yield ToolChunk.model_validate({**denied.model_dump(mode="json"), "is_last": True})
            yield denied
            return
        stream = super().on_acting(agent, input_kwargs, next_handler)
        try:
            async for item in stream:
                yield item
        finally:
            await stream.aclose()
