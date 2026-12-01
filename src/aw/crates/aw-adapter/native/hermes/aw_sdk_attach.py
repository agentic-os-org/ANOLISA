"""Cooperative SDK control for an application-owned, in-process Hermes Gateway."""

import asyncio
import json
import logging
from pathlib import Path
from threading import Event, get_ident

from aw_sdk import Admission, Instance
from aw_sdk.deployment import load_descriptor
from . import aw_result
from .aw_gateway_attach import Turn, install_turns
from .aw_identity import verified_revision


def _callback_timeout(hook):
    return hook["budget_ms"] / 1000 + 5


def create_attachment(ctx, verify_hooks, bridge_hooks, config_file, descriptor_file, target, timeout_ms,
                      on_approval_requested=None):
    from . import aw_gateway

    attachment = SdkAttachment(ctx, verify_hooks, config_file, descriptor_file, target, timeout_ms,
                               on_approval_requested)
    if "session.start" in attachment.instance.capabilities["events"]:
        started_sessions = set()

        def session_start(session_id, **_):
            with aw_gateway._lock:
                turn = aw_gateway._deferred.get(session_id)
                if turn is None or session_id in started_sessions:
                    return
            binding = turn.resolve(aw_gateway.Binding)
            binding.check()
            # Admission can overlap. Claim the session before invoking any observer.
            with aw_gateway._lock:
                if session_id in started_sessions:
                    return
                started_sessions.add(session_id)
            binding.observe_start(session_id)

        ctx.register_hook("on_session_start", session_start)
        bridge_hooks.append(("on_session_start", session_start))
    return attachment


class SdkAttachment:
    def __init__(self, ctx, verify_hooks, config_file, descriptor_file, target, timeout_ms, on_approval_requested=None):
        profile = {"adapter": "hermes", "version": "installed-native-hooks/v1", "entrypoint": "sdk-worker"}
        self.interactive = on_approval_requested is not None
        if self.interactive:
            profile["version"] = "0.23.1"
        wiring = load_descriptor(config_file, descriptor_file, profile, target, requires_service=True)
        self.ctx, self.verify_hooks = ctx, verify_hooks
        self.wait_ms = timeout_ms
        self.loop = asyncio.get_running_loop()
        self.thread = get_ident()
        self.failed = Event()
        events = {"tool.before": ["observe", "block"], "tool.after": ["observe", "replace_result"]}
        if self.interactive:
            events["tool.before"].append("ask")
            events["permission.request"] = ["observe", "block", "ask"]
        if wiring.get("session_start_enabled"):
            from hermes_cli.plugins import _resolve_hook_callback_timeout

            # Hermes 0.23.1's timed dispatcher gives concurrent session starts the same key.
            if _resolve_hook_callback_timeout() != 0:
                raise ValueError("Hermes SDK session.start requires plugins.hook_callback_timeout = 0")
            events["session.start"] = ["observe"]
        self.instance = Instance(
            endpoint=wiring["endpoint"], target=wiring["target"], availability="required",
            capabilities={**profile, "events": events,
                          "failure_actions": {"tool.after": ["withhold_result"]}},
            install=self.ready, reconnect_ms=100, on_approval_requested=on_approval_requested)

    async def ready(self, routes):
        from hermes_cli import version_info

        # Check the executing tree off the Gateway loop, including unstamped frozen images.
        await asyncio.to_thread(verified_revision, Path(version_info.__file__).resolve().parent.parent)
        return self.callbacks_installed(routes)

    def callbacks_installed(self, routes):
        from hermes_cli.plugins import _resolve_hook_callback_timeout

        self.verify_hooks()
        if not self.turns_installed():
            return False
        from . import aw_gateway
        if any(getattr(module, name) is not installed
               for module, name, _, installed in aw_gateway._restores if installed is not None):
            return False
        timeout = _resolve_hook_callback_timeout()
        if "session.start" in self.instance.capabilities["events"] and timeout != 0:
            return False
        if self.interactive:
            from .aw_approval import valid_routes
            if not valid_routes(routes, timeout):
                return False
        for hook in routes["hooks"]:
            if hook["event"] not in self.instance.capabilities["events"]:
                return False
            if hook["event"] == "tool.before" and not (timeout == 0 or _callback_timeout(hook) <= timeout):
                return False
        return True

    def install(self, guards, add_turn, remove_turn, idle):
        guards()
        if self.interactive:
            from . import aw_approval, aw_gateway
            aw_approval.install(aw_gateway._bound)
        self.idle = idle
        self.turns_installed = install_turns(lambda *ids: SdkTurn(self, *ids), add_turn, remove_turn)
        self.instance.listen()

    def call(self, async_fn, *args, timeout):
        if get_ident() == self.thread or self.loop.is_closed():
            raise RuntimeError("Hermes tool requires a live worker thread and Gateway loop")
        future = asyncio.run_coroutine_threadsafe(async_fn(*args), self.loop)
        try:
            return future.result(timeout)
        except TimeoutError:
            future.cancel()
            raise

    async def close(self):
        if not self.idle():
            raise RuntimeError("Hermes Gateway still has active turns")
        await self.instance.close()


class SdkTurn(Turn):
    def __init__(self, *args):
        super().__init__(*args)
        self.calls = {}

    def admit(self, make_binding):
        cwd = self.owner.ctx.session_cwd()
        if not cwd or not Path(cwd).is_absolute():
            raise ValueError("Hermes Gateway requires an absolute session workspace")
        wait_ms = self.owner.wait_ms
        self.scope = Admission(self.owner.instance, events=list(self.owner.instance.capabilities["events"]),
                               timeout_ms=wait_ms, cwd=str(Path(cwd).resolve(strict=True)),
                               install=self.owner.callbacks_installed)
        try:
            self.owner.call(self.scope.prepare, timeout=wait_ms / 1000 + 5)
        except Exception as error:
            raise RuntimeError("AW Hermes turn could not be admitted") from error
        self.binding = SdkBinding(self.owner, self.scope.task, self.session)

    def finish(self):
        with self.lock:
            self.finished = True
            if self.scope is not None:
                self.owner.call(self.scope.close, timeout=10)


class SdkBinding:
    final_result = True
    after = ()
    replacement = None

    def __init__(self, owner, task, session):
        self.owner, self.task, self.identity = owner, task, session
        self.cwd = task.cwd
        self.before = [(hook, None) for hook in task.routes["hooks"] if hook["event"] == "tool.before"]

        self.permission = [hook for hook in task.routes["hooks"] if hook["event"] == "permission.request"]
        self.interactive = bool(self.permission or any(hook.get("ask") for hook, _ in self.before))
        if self.interactive:
            # Freeze the original arguments even for a permission-only configuration.
            self.before.insert(0, ({"event": "approval_binding"}, None))

    def check(self):
        cwd = self.owner.ctx.session_cwd()
        if not cwd or not Path(cwd).is_absolute() or Path(cwd).resolve(strict=True) != Path(self.cwd):
            raise ValueError("Hermes Gateway session workspace changed")

    def observe_start(self, session_id):
        payload = {"hook_event_name": "on_session_start", "session_id": session_id, "cwd": self.cwd}
        for hook in self.task.routes["hooks"]:
            if hook["event"] == "session.start":
                try:
                    code, stdout, _ = self.owner.call(self.task.invoke_native, hook, payload,
                                                      timeout=_callback_timeout(hook))
                    if code or json.loads(stdout or b"{}") != {}:
                        raise ValueError("invalid lifecycle reply")
                except Exception as error:
                    logging.getLogger(__name__).error("AW session.start step %s failed: %s",
                                                      hook["step"], type(error).__name__)

    def invoke(self, hook, spec, event, values):
        from agent.shell_hooks import _parse_pre_tool_call

        if hook["event"] == "approval_binding":
            if values["tool_name"] == "terminal":
                from .aw_approval import selected_payload
                selected_payload(self, event, values)
            return None, {}
        native = {"hook_event_name": event, "cwd": self.cwd, "tool_name": values["tool_name"],
                  "session_id": values["session_id"], "tool_input": values["args"], "extra": values}
        timeout = _callback_timeout(hook)
        verify = None
        if self.interactive and values["tool_name"] == "terminal":
            from .aw_approval import selected_payload
            native = selected_payload(self, event, values)
            verify = lambda: selected_payload(self, event, values)
            if hook.get("ask"):
                timeout += self.task.routes["events"]["tool.before"]["approval_timeout_ms"] / 1000
        try:
            if verify:
                async def invoke():
                    return await self.task.invoke_native(hook, native, verify_native=verify)
                code, stdout, _ = self.owner.call(invoke, timeout=timeout)
            else:
                code, stdout, _ = self.owner.call(self.task.invoke_native, hook, native, timeout=timeout)
            try:
                reply = json.loads(stdout or b"{}")
            except (ValueError, RecursionError):
                reply = None
            directive = _parse_pre_tool_call(reply) if isinstance(reply, dict) else None
            if directive and (directive["action"] == "block" or
                              (code == 0 and directive["action"] == "approve")):
                return directive, {}
            if code == 2:
                return {"action": "block", "message": "AW policy blocked the tool"}, {}
            if code or reply != {}:
                raise ValueError("unexpected AW before-tool reply")
        except Exception:
            if hook["on_error"] == "block" or hook.get("ask"):
                raise
        finally:
            # Provider report failures may continue only with an intact binding.
            if verify:
                verify()
        return None, {}

    def evaluate(self, payload):
        def invoke(hook):
            code, stdout, _ = self.owner.call(self.task.invoke_native, hook, payload,
                                              timeout=_callback_timeout(hook))
            if code:
                raise ValueError("AW result callback failed")
            return stdout

        return aw_result.select_result(self.task.routes["hooks"], payload, invoke)
