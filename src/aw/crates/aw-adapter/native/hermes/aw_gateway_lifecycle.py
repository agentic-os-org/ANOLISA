"""Observe owned Gateway sessions and retire their registrations after native settlement."""

from contextlib import nullcontext
from contextvars import ContextVar
from functools import partial
import json
import logging
import subprocess
import time
from pathlib import Path
from typing import Any


LIFECYCLE_EVENTS = {
    "session.start": "on_session_start",
    "turn.stop": "on_session_end",
    "session.end": "on_session_finalize",
}

COMPACTION_TRIGGERS = {
    "manual": "manual",
    "auto": "automatic",
    "idle": "automatic",
    "turn_start_threshold": "automatic",
    "engine_preflight": "automatic",
    "pre_api": "automatic",
    "post_tool": "automatic",
    "overflow": "automatic",
    "gateway_hygiene": "automatic",
}


def payload(event, session, cwd, values):
    if not isinstance(session, str) or not session:
        return None
    result = {"hook_event_name": LIFECYCLE_EVENTS[event], "session_id": session, "cwd": cwd}
    if event == "turn.stop":
        turn, reason = values.get("turn_id"), values.get("turn_exit_reason")
        # CLI interruption cleanup can also emit on_session_end without a completed turn.
        if not isinstance(turn, str) or not turn or not isinstance(reason, str) or not reason:
            return None
        result.update(turn_id=turn, reason=reason.partition("(")[0])
    elif event == "session.end":
        result["reason"] = values.get("reason") or "unknown"
    return result


# Hermes copies the calling context into its bounded callback worker.
_callback_deadline = ContextVar("aw_hermes_callback_deadline", default=None)


def remaining(seconds, *, reserve=0):
    deadline = _callback_deadline.get()
    if deadline is None:
        return seconds
    left = deadline - time.monotonic() - reserve
    if left <= 0:
        raise TimeoutError("AW Hermes lifecycle callback deadline expired")
    return min(seconds, left)


def observe_command(command, native, timeout):
    try:
        subprocess.run(command, input=json.dumps(native).encode(), stdout=subprocess.DEVNULL,
                       timeout=remaining(timeout), check=True)
    except (OSError, subprocess.SubprocessError) as error:
        logging.getLogger(__name__).error("AW Hermes %s observation failed: %s",
                                          native["hook_event_name"], type(error).__name__)


def managed_tool_plans(launch):
    """A primed Gateway executes the admitted CLI request in a separate process."""
    if not launch.get("reloadable"):
        return {}
    reply = subprocess.run([launch["binary"], "bridge", "--adapter", "hermes",
                            "--binding", launch["binding"], "--gateway-scope", "tool-plans"],
                           capture_output=True, check=True, timeout=5)
    plans = json.loads(reply.stdout)
    return {"before_plan": plans["before_plan"], "result_plan": plans["result_plan"]}


class GatewayLifecycle:
    """Map physical session callbacks to the launch or workspace that admitted the turn."""

    def __init__(self):
        self.started = set()
        self.closes = {}
        self.finalizing = set()

    def pending_end(self, root):
        return root in self.finalizing or any(entry[0] == root for entry in self.closes.values())

    @staticmethod
    def callbacks_active(manager, bridge_hooks):
        # The step count alone cannot prove the native callbacks are installed.
        registered = getattr(manager, "_hooks", None)
        return isinstance(registered, dict) and all(
            manager.has_hook(name) and any(active is cb for active in registered.get(name, ()))
            for name, cb in bridge_hooks)

    @staticmethod
    def install_compaction(binding) -> None:
        if "compact.before" not in binding.observers:
            return
        from agent import conversation_compression as compression
        from agent.context_compressor import ContextCompressor
        from . import aw_gateway as gateway

        name = "_run_summary_dispatch"
        if any(module is compression and attr == name for module, attr, _, _ in gateway._restores):
            return
        original = compression._run_summary_dispatch
        scan = ContextCompressor._scan_window_handoffs
        dispatch_owner = ContextVar("aw_summary_owner", default=None)

        def dispatch(agent, *args, **kwargs):
            # The compressor runs in this calling context. Retain ownership
            # through native cancellation checks and the selection pass.
            token = dispatch_owner.set((agent, getattr(agent, "_inflight_turn_id", None)))
            try:
                return original(agent, *args, **kwargs)
            finally:
                dispatch_owner.reset(token)

        def selected(compressor, *args, **kwargs):
            window = scan(compressor, *args, **kwargs)
            owner = dispatch_owner.get()
            if owner is None or not window.turns_to_summarize:
                return window
            agent, turn = owner
            try:
                telemetry = compressor._active_compression_telemetry
                session = telemetry["session_id"]
                if agent.context_compressor is not compressor or session != agent.session_id:
                    return window
                with gateway._lock:
                    binding = gateway._bindings.get(session)
                if binding and "compact.before" in binding.observers:
                    # Hermes scans once after removing previous handoff rows,
                    # before choosing a summary or a deterministic fallback.
                    trigger = COMPACTION_TRIGGERS.get(telemetry["trigger_source"], "unknown")
                    report = {
                        "hook_event_name": "summary_dispatch", "session_id": session,
                        "cwd": binding.cwd,
                        "compaction": {"id": telemetry["attempt_id"], "trigger": trigger},
                    }
                    # Hermes retains _current_turn_id after the turn is persisted.
                    # Never attribute a delayed selection to a newer turn.
                    if (isinstance(turn, str) and turn and turn == getattr(agent, "_current_turn_id", None)
                            and turn == getattr(agent, "_inflight_turn_id", None)):
                        report["turn_id"] = turn
                    binding.observe("compact.before", report)
            except Exception as error:
                logging.getLogger(__name__).warning("AW compact.before failed: %s", type(error).__name__)
            return window

        ContextCompressor._scan_window_handoffs = selected
        compression._run_summary_dispatch = dispatch
        gateway._restores.extend([
            (ContextCompressor, "_scan_window_handoffs", scan, selected),
            (compression, name, original, dispatch),
        ])

    def hooks(self):
        return [(name, partial(self.observe, event)) for event, name in LIFECYCLE_EVENTS.items()]

    def forget(self, root):
        self.started.discard(root)
        for session, entry in list(self.closes.items()):
            if entry[0] == root:
                del self.closes[session]

    def compact(self, old, new):
        if old in self.closes:
            self.closes[new] = self.closes[old]

    def observe(self, event, session_id="", **values):
        from . import aw_gateway as gateway

        if not isinstance(session_id, str) or not session_id:
            return
        if event == "session.end":
            with gateway._lock:
                closing = self.closes.get(session_id)
                if closing is None:
                    self.started.discard(session_id)
                    return
                root, cwd, finish = closing
                self.forget(root)
                self.finalizing.add(root)
            try:
                finish(event, payload(event, session_id, cwd, values))
            finally:
                with gateway._lock:
                    self.finalizing.discard(root)
            return
        with gateway._lock:
            turn = gateway._deferred.get(session_id)
            binding = gateway._bindings.get(session_id)
            if turn is None and binding is None:
                return
            root = turn.session if turn else binding.identity
            if event == "session.start" and root in self.started:
                return
        # Preserve the workspace while Hermes still has a turn-local session context.
        # A finalizer can follow an interrupted first turn or an idle policy update.
        if turn:
            cwd = turn.workspace()
            finish = partial(turn.observe_close, turn.owner, root, cwd)
        else:
            if event not in binding.observers and "session.end" not in binding.observers:
                return
            binding.check()
            cwd, finish = binding.cwd, binding.observe
        if turn or "session.end" in binding.observers:
            with gateway._lock:
                self.closes[session_id] = (root, cwd, finish)
        native = payload(event, session_id, cwd, values)
        if native is None:
            return
        if turn:
            enabled = turn.owner.lifecycle_events() if turn.binding is None else turn.binding.observers
            if event not in enabled:
                return
            binding = turn.resolve(gateway.Binding)
            binding.check()
        if event not in binding.observers:
            return
        if event == "session.start":
            with gateway._lock:
                if root in self.started:
                    return
                self.started.add(root)
        binding.observe(event, native)


def install_hook_identity(restores, attached):
    from hermes_cli import plugins_dispatch

    original = plugins_dispatch._hook_call_identity

    lifecycle_call = ContextVar("aw_hermes_lifecycle_call", default=None)
    dispatcher = plugins_dispatch.PluginDispatchMixin
    bounded = dispatcher._run_hook_callback_bounded

    def run_bounded(manager, event, callback, values, timeout):
        method = getattr(callback, "func", None)
        if getattr(method, "__func__", None) is not GatewayLifecycle.observe:
            return bounded(manager, event, callback, values, timeout)
        # Hermes gives all session starts a single in-flight key. Only qualify our own
        # observer; native suppression, deadlines and other plugins keep their semantics.
        token = lifecycle_call.set(values)
        # Leave time for the worker to return its result to the Hermes dispatcher.
        deadline = _callback_deadline.set(time.monotonic() + timeout - 1 if attached else None)
        try:
            return bounded(manager, event, callback, values, timeout)
        finally:
            _callback_deadline.reset(deadline)
            lifecycle_call.reset(token)

    def scoped_identity(values, hook_name=""):
        call = original(values, hook_name)
        session = values.get("session_id")
        if isinstance(session, str) and session:
            if hook_name == "on_session_start" and lifecycle_call.get() is values:
                return session
            if attached and hook_name in ("pre_tool_call", "post_tool_call", "transform_tool_result"):
                request = values.get("api_request_id")
                if call and isinstance(request, str):
                    return session, request, call
        return call

    dispatcher._run_hook_callback_bounded = run_bounded
    restores.append((dispatcher, "_run_hook_callback_bounded", bounded, run_bounded))
    plugins_dispatch._hook_call_identity = scoped_identity
    restores.append((plugins_dispatch, "_hook_call_identity", original, scoped_identity))


def _authority() -> Any:
    from gateway.run_api import _ACTIVE_RUNNER
    from gateway.session_authorities import active_authority

    return active_authority(_ACTIVE_RUNNER) if _ACTIVE_RUNNER is not None else None


def admission_terminal(session_id: str, admission_id: str, authority: Any = None) -> bool:
    """Confirm a previous admission's terminal status in the native ledger."""
    from hermes_state_runtime import get_session_admission

    owner = authority if authority is not None else _authority()
    if owner is None or getattr(owner, "db", None) is None:
        return False
    row = get_session_admission(owner.db, admission_id=admission_id)
    return (row is not None and row.get("target_session_id") == session_id
            and row.get("status") == "terminal")


def _closed_and_idle(session_id: str) -> bool:
    from hermes_state_runtime import list_session_admissions

    authority = _authority()
    if authority is None:
        return False
    row = authority.db.get_session(session_id)
    return ((row is None or row.get("ended_at") is not None)
            and not list_session_admissions(authority.db, session_id=session_id))


def register_retirement(ctx: Any, known: dict, active: dict, release: Any,
                        lock: Any, load: Any, lifecycle: GatewayLifecycle) -> None:
    """Register the idempotent retirement RPC for an AW-owned Gateway session."""

    def retire(params: dict, *, session_id: str | None = None) -> dict:
        if (not isinstance(params, dict)
                or set(params) != {"target_session_id", "launch_path", "token"}
                or session_id is not None
                or not isinstance(params["target_session_id"], str)
                or not 1 <= len(params["target_session_id"]) <= 512
                or not isinstance(params["launch_path"], str)
                or not isinstance(params["token"], str)):
            raise ValueError("invalid AW Hermes Gateway session retirement")
        from .aw_identity import runtime_revision
        from hermes_constants import get_hermes_home

        path = params["launch_path"]
        launch = load(path)
        if (launch["token"] != params["token"]
                or runtime_revision() != launch["revision"]
                or get_hermes_home().resolve() != Path(launch["profile"])):
            raise ValueError("AW Hermes Gateway launch identity differs")
        target = params["target_session_id"]
        manager = getattr(ctx, "_manager", None)
        discovery = getattr(manager, "_discovery_lock", None)
        with discovery if discovery is not None else nullcontext(), lock:
            registration = known.get(target)
            if registration is None or registration[0] != path:
                return {"retired": True}
            if registration[1] != launch:
                raise ValueError("AW Hermes Gateway launch snapshot differs")
            binding = active.get(target)
            if binding is not None:
                if not admission_terminal(target, binding.admission_id):
                    return {"retired": False}
                release(binding)
            if not _closed_and_idle(target) or lifecycle.pending_end(target):
                return {"retired": False}
            known.pop(target)
            lifecycle.forget(target)
        return {"retired": True}

    ctx.register_rpc("retire", retire)
