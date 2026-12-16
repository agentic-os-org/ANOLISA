"""Cooperative SDK control for an application-owned, in-process Hermes Gateway."""

import asyncio
import json
import logging
from decimal import Decimal
from pathlib import Path
from threading import get_ident

from aw_sdk import Admission, Instance
from aw_sdk.admission import startup_tool_hooks
from aw_sdk.deployment import load_descriptor
from . import aw_result
from .aw_gateway_attach import Turn, install_turns
from .aw_identity import verified_revision


_CALLBACK_GRACE_MS = 5000


def _callback_timeout(hook):
    return (hook["budget_ms"] + _CALLBACK_GRACE_MS) / 1000


def _callback_windows(timeout, wait_ms):
    if timeout == 0:
        return {}
    native_ms = int(Decimal(str(timeout)) * 1000)
    return {
        "tool.before": {"max_hook_budget_ms": max(0, native_ms - _CALLBACK_GRACE_MS)},
        "turn.stop": {"available_ms": max(0, native_ms - wait_ms - _CALLBACK_GRACE_MS),
                      "per_hook_overhead_ms": _CALLBACK_GRACE_MS},
    }


class SdkAttachment:
    def __init__(self, ctx, verify_hooks, config_file, descriptor_file, target, timeout_ms, on_approval_requested=None):
        from hermes_cli.plugins import _resolve_hook_callback_timeout

        profile = {"adapter": "hermes", "version": "installed-native-hooks/v1", "entrypoint": "sdk-worker"}
        self.interactive = on_approval_requested is not None
        if self.interactive:
            profile["version"] = "0.23.1"
        wiring = load_descriptor(config_file, descriptor_file, profile, target, requires_service=True)
        self.tool_policy = wiring.get("tool_policy")
        self.ctx, self.verify_hooks = ctx, verify_hooks
        self.wait_ms = timeout_ms
        self.loop = asyncio.get_running_loop()
        self.thread = get_ident()
        events = {"tool.before": ["observe", "block"], "tool.after": ["observe", "replace_result"]}
        if self.interactive:
            events["tool.before"].append("ask")
            events["permission.request"] = ["observe", "block", "ask"]
        events.update({"turn.stop": ["observe"], "session.end": ["observe"]})
        timeout = _resolve_hook_callback_timeout()
        if wiring.get("session_start_enabled"):
            # Startup may wait for PID attachment before the first task exists.
            if timeout != 0:
                raise ValueError("Hermes SDK session.start requires plugins.hook_callback_timeout = 0")
            events["session.start"] = ["observe"]
        self.instance = Instance(
            endpoint=wiring["endpoint"], target=wiring["target"], availability=wiring["availability"],
            capabilities={**profile, "events": events,
                          "failure_actions": {"tool.after": ["withhold_result"]}},
            callback_windows=_callback_windows(timeout, timeout_ms),
            install=self.ready, reconnect_ms=100, on_approval_requested=on_approval_requested)

    def lifecycle_events(self):
        if self.instance.connection is not None:
            routes = self.call(self.instance.registration_routes,
                               timeout=self.instance.timeout_ms / 1000 + 1)
            return {hook["event"] for hook in routes["hooks"]}
        # A descriptor with session.start waits for its first PID attachment.
        return {"session.start"} & self.instance.capabilities["events"].keys()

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
        windows = _callback_windows(timeout, self.wait_ms)
        stop_ms = 0
        for hook in routes["hooks"]:
            if hook["event"] not in self.instance.capabilities["events"]:
                return False
            if not windows:
                continue
            if hook["event"] == "tool.before" and hook["budget_ms"] > windows["tool.before"]["max_hook_budget_ms"]:
                return False
            if hook["event"] == "turn.stop":
                stop_ms += hook["budget_ms"] + _CALLBACK_GRACE_MS
        if stop_ms:
            return stop_ms <= windows["turn.stop"]["available_ms"]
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
        try:
            await self.instance.close()
        except Exception:
            logging.getLogger(__name__).warning("AW Hermes attachment shutdown was not confirmed")


class SdkTurn(Turn):
    def __init__(self, *args):
        super().__init__(*args)
        self.calls = {}

    def admit(self, make_binding, workspace=None):
        cwd = workspace or self.workspace()
        wait_ms = self.owner.wait_ms
        self.scope = Admission(self.owner.instance, events=list(self.owner.instance.capabilities["events"]),
                               timeout_ms=wait_ms, cwd=cwd,
                               install=self.owner.callbacks_installed)
        if self.owner.instance.availability == "native_fallback" and self.owner.instance.state != "ready":
            self.binding = SdkBinding(self.owner, None, self.session, cwd)
            return
        try:
            self.owner.call(self.scope.prepare_attached, timeout=(wait_ms + _CALLBACK_GRACE_MS) / 1000)
        except Exception:
            if (self.owner.tool_policy is None or self.owner.interactive or
                    "session.start" in self.owner.instance.capabilities["events"]):
                raise RuntimeError("AW Hermes turn could not be admitted") from None
            logging.getLogger(__name__).warning("AW Hermes turn attachment unavailable")
            self.binding = SdkBinding(self.owner, None, self.session, cwd)
            return
        self.binding = SdkBinding(self.owner, self.scope.task, self.session, cwd)

    def finish(self):
        self.seal()
        if self.scope is not None:
            async def close():
                await self.scope.close(attachment=True)

            self.owner.call(close, timeout=10)


class SdkBinding:
    final_result = True
    after = ()
    replacement = None

    def __init__(self, owner, task, session, cwd=None):
        self.owner, self.task, self.identity = owner, task, session
        self.cwd = task.cwd if task is not None else cwd
        self.hooks = task.routes["hooks"] if task is not None else startup_tool_hooks(owner.tool_policy)
        self.observers = {hook["event"] for hook in self.hooks}
        self.before = [(hook, None) for hook in self.hooks if hook["event"] == "tool.before"]

        self.permission = [hook for hook in self.hooks if hook["event"] == "permission.request"]
        self.interactive = bool(self.permission or any(hook.get("ask") for hook, _ in self.before))
        if self.interactive:
            # Freeze the original arguments even for a permission-only configuration.
            self.before.insert(0, ({"event": "approval_binding", "step_tools": ["terminal"]}, None))

    def check(self):
        cwd = self.owner.ctx.session_cwd()
        if not cwd or not Path(cwd).is_absolute() or Path(cwd).resolve(strict=True) != Path(self.cwd):
            raise ValueError("Hermes Gateway session workspace changed")

    def check_tool(self, name):
        if aw_result.protects_result([h for h in self.hooks if "assurance" not in h], name):
            if not self.task._active_scope():
                raise RuntimeError("AW Hermes tool result check is unavailable")
            aw_result.check_delivery()

    def observe(self, event, payload):
        for hook in self.hooks:
            if hook["event"] == event:
                try:
                    code, stdout, _ = self.owner.call(self.task.invoke_native, hook, payload,
                                                      timeout=_callback_timeout(hook))
                    if code or json.loads(stdout or b"{}") != {}:
                        raise ValueError("invalid lifecycle reply")
                except Exception as error:
                    logging.getLogger(__name__).error("AW Hermes %s step %s failed: %s",
                                                      event, hook["step"], type(error).__name__)

    def invoke(self, hook, spec, event, values):
        from agent.shell_hooks import _parse_pre_tool_call

        if self.task is None:
            if hook["on_error"] == "block" and aw_result.enforces(hook, values.get("tool_name")):
                return {"action": "block", "message": "AW tool check unavailable"}, {}
            return None, {}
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
            if (hook.get("ask") or hook["on_error"] == "block") and aw_result.enforces(hook, values["tool_name"]):
                raise
        finally:
            # Provider report failures may continue only with an intact binding.
            if verify:
                verify()
        return None, {}

    def evaluate(self, payload):
        if self.task is None:
            if aw_result.protects_result(self.hooks, payload.get("tool_name")):
                return aw_result.WITHHELD
            return payload["extra"]["result"]
        try:
            self.check()
        except (OSError, ValueError):
            if aw_result.protects_result(self.hooks, payload.get("tool_name")):
                raise
            logging.getLogger(__name__).warning("AW Hermes result observation unavailable")
            return payload["extra"]["result"]

        def invoke(hook):
            native = aw_result.project_input(payload, self.hooks)
            code, stdout, _ = self.owner.call(self.task.invoke_native, hook, native,
                                              timeout=_callback_timeout(hook))
            if code:
                raise ValueError("AW result callback failed")
            return stdout

        return aw_result.select_result(self.hooks, payload, invoke)
