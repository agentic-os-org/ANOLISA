"""Capabilities and route confirmation helpers for aw_sdk.sources."""

from __future__ import annotations

from copy import deepcopy
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping

from aw_sdk.transport import AwError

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
    if events is DEFAULT_EVENTS and on_approval_requested:
        selected.append("permission.request")
    if not selected or any(
        not isinstance(event, str) or event not in SUPPORTED_EVENTS for event in selected
    ):
        raise AwError("semantic_event_unavailable")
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
    caps: dict[str, Any] = {
        "adapter": "sdk",
        "version": SOURCE_PROTOCOL,
        "entrypoint": "application",
        "events": declared,
    }
    if withhold_result:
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


def verify_route_coverage(capabilities: dict, routes: dict, events: tuple[str, ...]) -> None:
    """Ensure narrowed session events never skip an admitted Task route."""
    for hook in routes.get("hooks", []):
        if hook.get("event") not in events:
            raise AwError("source_route_coverage_incomplete")
        if not confirm_source_routes(capabilities, {"hooks": [hook]}):
            raise AwError("source_route_effect_unsupported")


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
        if hook.get("replace_input") and "replace_input" not in allowed_effects:
            return False
        if hook.get("replace_result") and "replace_result" not in allowed_effects:
            return False
        if hook.get("on_error") == "withhold_result" and "withhold_result" not in (
            failure_actions.get(event) or ()
        ):
            return False
    return True


def route_has_strict_after(routes: Mapping[str, Any] | None) -> bool:
    """Return whether admitted tool.after routes require replacement or withholding."""
    hooks = routes.get("hooks") if isinstance(routes, Mapping) else None
    if not isinstance(hooks, list):
        return False
    return any(
        isinstance(hook, Mapping)
        and hook.get("event") == "tool.after"
        and (
            hook.get("on_error") == "withhold_result"
            or (hook.get("replace_result") and hook.get("assurance") != "best_effort")
        )
        for hook in hooks
    )


def profile_capabilities(hooks: dict, on_approval_requested: Callable | None) -> dict:
    """Project verified profile effects onto the installed presentation surface."""
    capabilities: dict[str, Any] = {
        "adapter": "sdk",
        "version": SOURCE_PROTOCOL,
        "entrypoint": "application",
        "events": {
            event: [
                effect
                for effect in cap["effects"]
                if effect != "ask" or on_approval_requested
            ]
            for event, cap in hooks.items()
        },
    }
    if (
        "permission.request" in hooks
        and "ask" not in capabilities["events"]["permission.request"]
    ):
        raise AwError("approval_presenter_required")
    if "withhold_result" in hooks.get("tool.after", {}).get(
        "failure_actions", ()
    ):
        capabilities["failure_actions"] = {"tool.after": ["withhold_result"]}
    return capabilities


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
