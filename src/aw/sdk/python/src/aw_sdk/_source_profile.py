"""Capabilities and route confirmation helpers for aw_sdk.sources."""

from __future__ import annotations

from copy import deepcopy
import json
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping
from uuid import uuid4

from aw_sdk._source_helpers import (
    is_plain_json, matches_tool, snapshot_tool_input, validate_identity,
)
from aw_sdk.transport import AwError

if TYPE_CHECKING:
    from aw_sdk.sources import SourceSession

SOURCE_PROTOCOL = "aw-hook-source/v1"
DEFAULT_MAX_STREAM_BYTES = 1024 * 1024
SUPPORTED_EVENTS: dict[str, tuple[str, ...]] = {
    "compact.before": ("observe",),
    "session.start": ("observe",),
    "turn.stop": ("observe", "block"),
    "session.end": ("observe",),
    "model.before_request": ("observe", "block"),
    "input.submit": ("observe", "block"),
    "permission.request": ("observe", "block"),
    "tool.before": ("observe", "block"),
    "tool.after": ("observe",),
}
# Method calls alone cannot prove a model send or compaction selection.
PROFILE_EVENTS = SUPPORTED_EVENTS.keys() - {"model.before_request", "compact.before"}
DEFAULT_EVENTS: tuple[str, ...] = ("input.submit", "tool.before", "tool.after")


class SourceDenied(AwError):
    """Raised when AW returns a block decision before native work starts."""

    def __init__(
        self,
        event: str,
        *,
        session_id: str,
        call_id: str | None = None,
        turn_id: str | None = None,
        tool_name: str | None = None,
    ) -> None:
        super().__init__("source_denied", unavailable=False)
        self.event = event
        self.session_id = session_id
        self.call_id = call_id
        self.turn_id = turn_id
        self.tool_name = tool_name


class SourceResultWithheld(AwError):
    """Raised when tool.after fails with on_error: withhold_result."""

    def __init__(
        self,
        event: str = "tool.after",
        *,
        session_id: str,
        call_id: str | None = None,
        tool_name: str | None = None,
    ) -> None:
        super().__init__("source_result_withheld", unavailable=False)
        self.event = event
        self.session_id = session_id
        self.call_id = call_id
        self.tool_name = tool_name
        self.tool_executed = True


def source_capabilities(
    events: Iterable[str] = DEFAULT_EVENTS,
    *,
    on_approval_requested: Callable | None = None,
    replace_input: bool = False,
    replace_result: bool = False,
    withhold_result: bool = False,
) -> dict[str, Any]:
    """Build canonical aw-hook-source/v1 capabilities for the selected events."""
    selected = list(dict.fromkeys(events))
    if not selected or any(
        not isinstance(event, str) or event not in SUPPORTED_EVENTS for event in selected
    ):
        raise AwError("semantic_event_unavailable")
    if on_approval_requested and set(selected) == set(DEFAULT_EVENTS):
        selected.append("permission.request")
    if replace_input and "tool.before" not in selected:
        raise AwError("semantic_event_unavailable")
    if (replace_result or withhold_result) and "tool.after" not in selected:
        raise AwError("semantic_event_unavailable")
    declared: dict[str, list[str]] = {event: list(SUPPORTED_EVENTS[event]) for event in selected}
    if on_approval_requested:
        for event in ("tool.before", "permission.request"):
            if event in declared:
                declared[event].append("ask")
    if replace_input:
        declared["tool.before"].append("replace_input")
    if replace_result:
        declared["tool.after"].append("replace_result")
    return _capabilities(declared, withhold_result)


def _capabilities(events: dict[str, list[str]], withhold: bool) -> dict[str, Any]:
    caps: dict[str, Any] = {
        "adapter": "sdk",
        "version": SOURCE_PROTOCOL,
        "entrypoint": "application",
        "events": events,
    }
    if withhold:
        caps["failure_actions"] = {"tool.after": ["withhold_result"]}
    return caps


def tool_sources(capabilities: dict, native: dict) -> list[dict]:
    """Describe both callbacks without selecting an owner in the client."""
    hooks = {
        event: {
            "mode": "control",
            "effects": effects,
            "failure_actions": capabilities.get("failure_actions", {}).get(event, []),
        }
        for event, effects in capabilities["events"].items()
        if event in ("tool.before", "tool.after")
    }
    return [
        {
            "version": "aw-source-capability/v1alpha1",
            "source_id": kind,
            "kind": kind,
            "adapter": capabilities["adapter"],
            "contract": capabilities["version"],
            "entrypoint": capabilities["entrypoint"],
            "hooks": declared,
        }
        for kind, declared in (("native", deepcopy(native)), ("python", hooks))
    ]


def confirm_tool_owners(routes: dict, sources: list[dict]) -> Mapping[str, str]:
    """Require a declared owner for each installed tool phase before acknowledgement."""
    owners = routes.get("tool_owners")
    hooks = routes.get("hooks")
    if not isinstance(owners, dict) or not isinstance(hooks, list):
        raise AwError("sdk_tool_source_incomplete")
    phases = {
        hook["event"] for hook in hooks
        if isinstance(hook, dict) and hook.get("event") in ("tool.before", "tool.after")
    }
    if owners.keys() != phases or any(
        not any(owner == s["source_id"] and event in s["hooks"] for s in sources)
        for event, owner in owners.items()
    ):
        raise AwError("sdk_tool_source_incomplete")
    return MappingProxyType(owners.copy())


def _names(selectors: list[str]) -> set[str]:
    if not isinstance(selectors, list) or any(not isinstance(s, str) for s in selectors):
        raise AwError("source_route_coverage_incomplete")
    # The semantic SDK uses one name for both native and normalized selectors.
    return {
        s.removeprefix("native:sdk:") for s in selectors
        if not s.startswith("native:") or s.startswith("native:sdk:")
    }


def _selected_names(route: dict) -> set[str]:
    events = _names(route.get("event_tools", ["*"]))
    steps = _names(route.get("step_tools", ["*"]))
    if "*" in events:
        return steps
    return events if "*" in steps else events & steps


class ToolRoutes:
    """Index the admitted snapshot once. A match opens the whole ordered phase."""

    def __init__(self, capabilities: dict, hooks: list[dict], events: tuple[str, ...]) -> None:
        self.hooks = hooks
        self.count = len(hooks)
        self.phases: set[str] = set()
        self._before: set[str] = set()
        self._after: set[str] = set()
        self._strict: set[str] = set()
        for hook in hooks:
            event = hook.get("event")
            if event not in events:
                raise AwError("source_route_coverage_incomplete")
            if not confirm_source_routes(capabilities, {"hooks": [hook]}):
                raise AwError("source_route_effect_unsupported")
            if event not in ("tool.before", "tool.after"):
                continue
            self.phases.add(event)
            index = self._before if event == "tool.before" else self._after
            if shadow := hook.get("shadow"):
                index.update(_selected_names(shadow))
                if shadow.get("only"):
                    continue
            names = _selected_names(hook)
            index.update(names)
            if event == "tool.after" and (
                hook.get("on_error") == "withhold_result"
                or hook.get("protects_result") is True
                or (hook.get("replace_result") and hook.get("assurance") != "best_effort")
            ):
                self._strict.update(names)

    def before(self, name: str) -> bool:
        return "*" in self._before or name in self._before

    def after(self, name: str | None = None) -> bool:
        return bool(self._after) if name is None else "*" in self._after or name in self._after

    def strict(self, name: str | None = None) -> bool:
        return bool(self._strict) if name is None else "*" in self._strict or name in self._strict


def confirm_source_routes(capabilities: Mapping[str, Any], routes: Mapping[str, Any]) -> bool:
    """Confirm that every route matches declared semantic events, effects and failure actions."""
    events = capabilities.get("events")
    failure_actions = capabilities.get("failure_actions") or {}
    hooks = routes.get("hooks") if isinstance(routes, Mapping) else None
    if (
        not isinstance(events, Mapping)
        or not isinstance(failure_actions, Mapping)
        or not isinstance(hooks, list)
    ):
        return False
    for hook in hooks:
        if not isinstance(hook, Mapping) or hook.get("skill_check"):
            return False
        event = hook.get("event")
        if event not in events:
            return False
        allowed_effects = events.get(event) or ()
        on_error = hook.get("on_error", "report")
        if not isinstance(on_error, str) or on_error not in (
            "report",
            "block",
            "withhold_result",
        ):
            return False
        for effect in ("ask", "block", "replace_input", "replace_result"):
            if hook.get(effect) and effect not in allowed_effects:
                return False
        if on_error == "block" and "block" not in allowed_effects:
            return False
        if on_error == "withhold_result" and "withhold_result" not in (
            failure_actions.get(event) or ()
        ):
            return False
    return True


def profile_capabilities(hooks: dict, on_approval_requested: Callable | None) -> dict:
    """Project verified profile effects onto the installed presentation surface."""
    events = {
        event: [effect for effect in cap["effects"] if effect != "ask" or on_approval_requested]
        for event, cap in hooks.items()
    }
    if "permission.request" in hooks and "ask" not in events["permission.request"]:
        raise AwError("approval_presenter_required")
    actions = hooks.get("tool.after", {}).get("failure_actions", ())
    return _capabilities(events, "withhold_result" in actions)


def confirm_profile_routes(capabilities: dict, hooks: dict, routes: dict) -> bool:
    # The reserved observation step has no configured provider failure action.
    return confirm_source_routes(capabilities, routes) and all(
        (
            route.get("step") == "$aw.permission"
            and "ask" in capabilities["events"].get("permission.request", ())
        )
        or (
            route.get("step") == "$aw.observe" and route.get("on_error") == "report"
        )
        or route.get("on_error", "report")
        in hooks[route["event"]]["failure_actions"]
        for route in routes["hooks"]
    )


def check_source_capabilities(capabilities: dict, declared: dict) -> None:
    # A route describes mutation and failure handling, but may omit a
    # provider's block effect. Verify the registration ceiling as well.
    for key in ("events", "failure_actions"):
        expected = capabilities.get(key, {})
        offered = declared.get(key, {})
        if key == "events" and offered.keys() != expected.keys():
            raise AwError("source_capabilities_mismatch")
        if any(
            not set(effects) <= set(expected.get(event, ()))
            for event, effects in offered.items()
        ):
            raise AwError("source_capabilities_mismatch")


def check_profile_binding(binding: dict, capabilities: dict) -> None:
    """Require the exact deployment ceiling before installing any wrappers."""
    for key in ("events", "failure_actions"):
        if {event: set(effects) for event, effects in binding[key].items()} != {
            event: set(effects) for event, effects in capabilities.get(key, {}).items()
        }:
            raise AwError("source_profile_binding_mismatch")


def approval_snapshot(
    native: dict, payload: dict, cwd: str, verify_native: Callable | None
) -> Callable[[], None]:
    """Bind each approval poll to the original callback input."""
    def encode(value: Any) -> str:
        return json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )

    if not is_plain_json(native["input"], wire_integers=True):
        raise AwError("approval_input_not_lossless")
    logical = encode(native["input"])
    native.setdefault("raw_input_json", logical)
    native.setdefault("cwd", cwd)

    def check_snapshot() -> None:
        if verify_native:
            verify_native()
        if (
            payload.get("cwd", cwd) != native["cwd"]
            or encode(payload.get("input")) != logical
            or any(
                payload.get(key) != native.get(key)
                for key in ("name", "call_id", "session_id")
            )
            or payload.get("raw_input_json", logical)
            != native["raw_input_json"]
        ):
            raise AwError("approval_snapshot_changed")

    return check_snapshot


def prepare_semantic_emission(
    capabilities: Mapping[str, Any],
    routes: Mapping[str, Any],
    tool_owners: Mapping[str, str] | None,
    cwd: str | None,
    event: str,
    payload: dict,
    verify_native: Callable | None,
) -> tuple[dict[str, Any], list[dict[str, Any]], Any, Callable[[], None] | None] | dict[str, Any]:
    """Validate capabilities, tool ownership and snapshot before Task dispatches hooks."""
    if capabilities.get("adapter") != "sdk":
        raise AwError("semantic_profile_required")
    if event not in capabilities["events"]:
        raise AwError("semantic_event_unavailable")
    if (
        tool_owners and event in tool_owners
        and payload.get("aw_tool_source") != tool_owners[event]
    ):
        raise AwError("sdk_tool_source_mismatch")
    native = {**deepcopy(payload), "api_version": SOURCE_PROTOCOL, "event": event}
    interactive = routes.get("events", {}).get(event, {}).get("approval_timeout_ms")
    if event == "permission.request" and not interactive:
        raise AwError("approval_unavailable")
    hooks = [hook for hook in routes["hooks"] if hook["event"] == event]
    if event == "permission.request" and not any(
        matches_tool(h.get("event_tools", ["*"]), native["name"], native.get("native_name"))
        for h in hooks
    ):
        return {"decision": "continue", "coverage": "not_configured"}
    check_snapshot = (
        approval_snapshot(native, payload, cwd, verify_native) if interactive else None
    )
    return native, hooks, interactive, check_snapshot


def skipped_tool_decision(session: SourceSession, event: str, source: str | None) -> dict[str, str]:
    """A configured phase checks the selector locally even when no step matches."""
    if session.fallback:
        return {"decision": "continue", "coverage": "unavailable"}
    owners = session.tool_owners
    checked = (
        session._tools is not None and event in session._tools.phases
        and (owners is None or owners.get(event) == source)
    )
    return {"decision": "continue", "coverage": "checked" if checked else "not_configured"}


async def emit_tool_gate(
    session: SourceSession,
    event: str,
    name: str,
    tool_input: Mapping[str, Any],
    *,
    call_id: str | None = None,
    session_id: str | None = None,
    raw_input_json: str | None = None,
    verify_native: Callable | None = None,
    tool_source: str | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Adopt a pre-execution decision for a native prompt or tool check."""
    session._require_open()
    resolved_session = session._session_identity(session_id)
    tool_name = validate_identity(name)
    resolved_call = validate_identity(str(uuid4()) if call_id is None else call_id)

    def skip_before() -> bool:
        return event == "tool.before" and session._tools is not None and not session._tools.before(tool_name)

    # An after-only observer also needs the input as it was at entry.
    snapshot_error = None
    if not skip_before() or session._observe_after(tool_name):
        try:
            snapshot = snapshot_tool_input(tool_input)
        except Exception as error:
            snapshot_error = error
    await session.prepare()
    skipped = skip_before()
    if skipped and not session._observe_after(tool_name):
        snapshot = tool_input
    elif snapshot_error is not None:
        raise snapshot_error
    if skipped:
        return resolved_call, snapshot, skipped_tool_decision(session, event, tool_source)
    if event in session.events:

        async def emit() -> tuple[str, dict[str, Any], dict[str, Any]]:
            assert session.task is not None
            decision = await session.task.emit(
                event,
                {
                    "session_id": resolved_session,
                    "call_id": resolved_call,
                    "name": tool_name,
                    "input": snapshot,
                    **({"aw_tool_source": tool_source} if tool_source is not None else {}),
                    **({"raw_input_json": raw_input_json} if raw_input_json is not None else {}),
                },
                **({"verify_native": verify_native} if verify_native else {}),
                **({"string_binding": True} if raw_input_json is not None else {}),
            )
            if decision["decision"] == "block":
                raise SourceDenied(
                    event,
                    session_id=resolved_session,
                    call_id=resolved_call,
                    tool_name=tool_name,
                )
            session._require_open()
            effective = snapshot
            if "updated_input" in decision:
                effective = snapshot_tool_input(decision["updated_input"])
                decision = {**decision, "updated_input": effective}
            return resolved_call, effective, decision

        return await session._run_admitted_call(emit)
    session._require_open()
    if event == "permission.request":
        raise AwError("approval_unavailable")
    return resolved_call, snapshot, {"decision": "continue", "coverage": "not_configured"}


def source_presenter(capabilities: dict, presenter: Callable | None) -> Callable | None:
    # Instance infers approval events when a presenter has no declared ask.
    if callable(presenter) and not any(
        "ask" in effects for effects in capabilities["events"].values()
    ):
        return None
    return presenter


def session_events(capabilities: dict, events: Iterable[str] | None) -> tuple[str, ...]:
    declared = capabilities["events"]
    selected = tuple(declared if events is None else dict.fromkeys(events))
    if not selected or any(event not in declared for event in selected):
        raise AwError("admission_event_unavailable")
    return selected
