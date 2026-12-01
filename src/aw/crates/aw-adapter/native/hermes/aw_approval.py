"""Single-use approvals for the verified local foreground terminal in Hermes 0.23.1."""

import asyncio
from contextvars import ContextVar
from decimal import Decimal
import json
from pathlib import Path
from threading import Lock

from aw_sdk.deployment import object_fields

_active = ContextVar("aw_hermes_approval_call", default=None)
_command_guard = ContextVar("aw_hermes_command_guard", default=False)
_TERMINAL = {"terminal", "native:hermes:terminal"}


def interactive(hook):
    return hook.get("ask", False) or hook["event"] == "permission.request"


def valid_routes(routes, callback_timeout):
    # Several providers may request a fresh decision in one native pre callback.
    from tools.approval_context import _get_approval_timeout, _get_approval_transport_config

    permission = routes["events"].get("permission.request")
    if permission:
        needed = (permission["budget_ms"] + permission["approval_timeout_ms"]) / 1000 + 5
        if _get_approval_transport_config()[0] != "builtin" or _get_approval_timeout() < needed:
            return False
    wait = 0
    for hook in routes["hooks"]:
        if not interactive(hook):
            continue
        if not any(selectors and set(selectors) <= _TERMINAL for selectors in
                   (hook.get("event_tools"), hook.get("step_tools"))):
            return False
        if hook["event"] == "tool.before":
            wait += routes["events"]["tool.before"]["approval_timeout_ms"]
    budget = routes["events"].get("tool.before", {}).get("budget_ms", 0)
    return not callback_timeout or callback_timeout >= (budget + wait) / 1000 + 5


def _snapshot(raw, args):
    if not isinstance(raw, str):
        raise ValueError("Hermes approval requires native argument text")
    def integer(token):
        if token == "-0":
            raise ValueError("Hermes integer input loses the negative zero sign")
        return int(token)

    def number(token):
        value = float(token)
        if Decimal.from_float(value) != Decimal(token):
            raise ValueError("Hermes approval input loses numeric precision")
        return value
    decoded = json.loads(raw, parse_int=integer, parse_float=number, object_pairs_hook=object_fields)
    # Canonical native encoding also distinguishes bool/int and signed zero.
    def encode(value):
        return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    if not isinstance(decoded, dict) or encode(decoded) != encode(args):
        raise ValueError("Hermes approval input changed before execution")


class Call:
    def __init__(self, binding, agent, native, args, ids):
        self.binding, self.agent, self.native, self.ids = binding, agent, native, ids
        self.name, self.raw = native.function.name, native.function.arguments
        self.args = args
        self.cwd = self.directory()
        self.used = False
        self.native_granted = False
        self.check()

    def directory(self):
        from tools import terminal_tool as terminal
        from tools.approval import get_current_session_key

        args = self.args
        if (args.get("background") or not isinstance(args.get("command"), str)
                or terminal.trailing_amp_background_command(args["command"])):
            raise ValueError("Hermes approvals require a foreground terminal")
        plan = terminal._plan_execution(args["command"], task_id=self.ids["task_id"],
                                        timeout=args.get("timeout"), background=False, _host_local=False)
        if plan.env_type != "local" or plan.promoted_from_foreground_timeout is not None:
            raise ValueError("Hermes approvals require a local foreground terminal")
        cwd = terminal._resolve_command_cwd(workdir=args.get("workdir"), default_cwd=plan.cwd,
                                            session_key=get_current_session_key(default="") or self.ids["task_id"],
                                            env_type="local")
        if not isinstance(cwd, str) or not Path(cwd).is_absolute() or not Path(cwd).is_dir():
            raise ValueError("Hermes terminal working directory is unavailable")
        return str(Path(cwd).resolve(strict=True))

    def check(self):
        from agent.inline_tool_executors import tool_hook_ids
        self.binding.check()
        if (self.native.function.name != self.name or self.native.function.arguments != self.raw
                or self.native.id != self.ids["tool_call_id"]
                or tool_hook_ids(self.agent, self.ids["task_id"], self.native.id) != self.ids
                or self.cwd != self.directory()):
            raise ValueError("Hermes approval binding changed")
        _snapshot(self.raw, self.args)

    def payload(self, event, values):
        self.check()
        if (values["tool_name"] != self.name or any(values.get(k) != self.ids[k]
                for k in ("session_id", "api_request_id", "tool_call_id"))):
            raise ValueError("Hermes approval call identity changed")
        _snapshot(self.raw, values["args"])
        return {"hook_event_name": event, "tool_name": self.name, "tool_input": values["args"],
                "session_id": self.ids["session_id"], "extra": self.ids, "workspace": self.binding.cwd,
                "cwd": self.cwd, "raw_input_json": self.raw}


def selected_payload(binding, event, values):
    call = _active.get()
    if call is None or call.binding is not binding:
        raise ValueError("Hermes terminal has no live model call")
    return call.payload(event, values)


def install(bound):
    from agent import tool_executor
    from agent.inline_tool_executors import tool_hook_ids
    from tools import approval, approval_context, terminal_tool
    from . import aw_gateway

    parse = tool_executor._parse_tool_call
    execute = tool_executor._run_agent_tool_execution_middleware
    guard = terminal_tool._check_all_guards
    wait = approval._await_gateway_decision
    foreground = terminal_tool._run_foreground

    def parse_call(agent, tool_call, **kw):
        # Hermes also parses calls while grouping terminal batches. Only the same
        # native object may be seen again under that exact session/request/call.
        raw = tool_call.function.arguments
        parsed = parse(agent, tool_call, **kw)
        if tool_call.function.name == "terminal" and raw == tool_call.function.arguments:
            with aw_gateway._lock:
                turn = aw_gateway._deferred.get(agent.session_id)
                if turn is not None:
                    key = (agent._current_api_request_id, tool_call.id)
                    previous = turn.calls.get(key)
                    if key in turn.calls and (previous is None or previous[0] is not tool_call or previous[1] != raw):
                        turn.calls[key] = None
                    elif key not in turn.calls and len(turn.calls) < 512:
                        turn.calls[key] = tool_call, raw
        return parsed

    def execute_call(agent, **kw):
        if kw["function_name"] != "terminal":
            return execute(agent, **kw)
        ids = tool_hook_ids(agent, kw["effective_task_id"], kw["tool_call_id"])
        binding = bound(ids)
        if not binding or not binding.interactive:
            return execute(agent, **kw)
        with aw_gateway._lock:
            turn = aw_gateway._deferred.get(ids["session_id"])
            key = (ids["api_request_id"], ids["tool_call_id"])
            saved = turn.calls.get(key) if turn else None
            if turn and key in turn.calls:
                turn.calls[key] = None  # a second execution cannot consume this model call
        call = None
        if saved and saved[0].function.arguments == saved[1]:
            try:
                call = Call(binding, agent, saved[0], kw["function_args"], ids)
            except (ValueError, TypeError, OSError, ArithmeticError):
                pass  # the native pre callback returns the block result
        token = _active.set(call)
        try:
            return execute(agent, **kw)
        finally:
            _active.reset(token)

    def command_guard(command, env_type, *args, **kw):
        call = _active.get()
        if call is None or not call.binding.permission:
            return guard(command, env_type, *args, **kw)
        if (env_type != "local" or command != call.args["command"]
                or approval_context._get_approval_transport_config()[0] != "builtin"):
            return {"approved": False, "message": "Hermes terminal approval binding changed"}
        token = _command_guard.set(True)
        try:
            verdict = guard(command, env_type, *args, **kw)
            if verdict.get("user_approved") and not call.native_granted:
                return {"approved": False, "message": "Hermes approval did not resolve the pending call"}
            return verdict
        finally:
            _command_guard.reset(token)

    def gateway_wait(session, notify, data, **kw):
        call = _active.get()
        if not _command_guard.get() or call is None:
            return wait(session, notify, data, **kw)
        denied = {"resolved": True, "choice": "deny", "reason": "AW approval unavailable"}
        if (session != approval.get_current_session_key() or
                approval_context._approval_tool_call_id.get() != call.ids["tool_call_id"] or
                approval_context._approval_session_id.get() != call.ids["session_id"]):
            return denied
        allowed = False
        future = None
        lock = Lock()

        def present(entry):
            nonlocal future
            request_id = entry["request_id"]

            async def answer():
                nonlocal allowed
                values = {**call.ids, "tool_name": call.name, "args": call.args}
                choice = "deny"
                try:
                    payload = call.payload("gateway_approval", values)
                    payload["reason"] = data["description"]
                    for hook in call.binding.permission:
                        code, _, _ = await call.binding.task.invoke_native(hook, payload, verify_native=call.check)
                        if code:
                            break
                    else:
                        call.check()
                        choice = "once"
                finally:
                    with lock:
                        applied = approval.resolve_gateway_approval(session, choice, request_id=request_id)
                        allowed = choice == "once" and applied == 1
            future = asyncio.run_coroutine_threadsafe(answer(), call.binding.owner.loop)

        try:
            decision = wait(session, present, data, **kw)
            with lock:
                if decision.get("choice") == "once" and allowed:
                    call.check()
                    call.native_granted = True
                    return decision
            return decision if decision.get("choice") in (None, "deny") else denied
        finally:
            if future and not future.done():
                future.cancel()

    def run_foreground(command, env, plan, **kw):
        call = _active.get()
        if call is None:
            return foreground(command, env, plan, **kw)
        call.check()
        if command != call.args["command"] or plan.env_type != "local":
            raise ValueError("Hermes foreground execution differs from approval")

        class CheckedEnvironment:
            def __getattr__(self, name):
                return getattr(env, name)

            def execute(self, command, **opts):
                call.check()
                if (call.used or command != call.args["command"]
                        or str(Path(opts["cwd"]).resolve(strict=True)) != call.cwd):
                    raise ValueError("Hermes approval no longer covers this execution")
                call.used = True
                return env.execute(command, **{**opts, "cwd": call.cwd})

        return foreground(command, CheckedEnvironment(), plan, **kw)

    replacements = [(tool_executor, "_parse_tool_call", parse, parse_call),
                    (tool_executor, "_run_agent_tool_execution_middleware", execute, execute_call),
                    (terminal_tool, "_check_all_guards", guard, command_guard),
                    (approval, "_await_gateway_decision", wait, gateway_wait),
                    (terminal_tool, "_run_foreground", foreground, run_foreground)]
    for module, name, _, installed in replacements:
        setattr(module, name, installed)
    aw_gateway._restores.extend(replacements)
