"""Bind pinned resident Bash callbacks to the exact Messages stream and native cwd."""

from collections.abc import Awaitable, Callable
from copy import deepcopy
from decimal import Decimal
from importlib.metadata import version
import json
import os
from pathlib import Path
import subprocess
from typing import TYPE_CHECKING, Any

import claude_agent_sdk
from claude_agent_sdk import ClaudeAgentOptions, PermissionResultAllow, PermissionResultDeny, ToolPermissionContext

from .aw_invocations import Invocation, dispatch

if TYPE_CHECKING:
    from .aw_resident import ResidentBridge

Permission = Callable[[str, dict, ToolPermissionContext], Awaitable[PermissionResultAllow | PermissionResultDeny]]


def verify_release() -> None:
    cli = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    if version("claude-agent-sdk") != "0.2.88" or subprocess.check_output(
        [cli, "--version"], timeout=5, text=True
    ).strip() != "2.1.161 (Claude Code)":
        raise ValueError("Claude approvals require SDK 0.2.88 and bundled CLI 2.1.161")


def exact_input(raw: str | None, arguments: dict) -> bool:
    # Tag numbers so a JSON boolean never compares equal to 0 or 1.
    def number(token: str) -> tuple[Decimal]:
        return (Decimal(token),)

    def unique(pairs: list[tuple[str, Any]]) -> dict:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("ambiguous model tool input")
        return result

    def decode(text: str, *, native: bool = False) -> Any:
        # Compare the held binary64 value, including digits omitted by json.dumps.
        fraction = (lambda token: (Decimal.from_float(float(token)),)) if native else number
        return json.loads(text, parse_int=number, parse_float=fraction, object_pairs_hook=unique)

    try:
        return raw is not None and decode(raw) == decode(json.dumps(arguments, allow_nan=False), native=True)
    except (ValueError, RecursionError):
        return False


class BashApprovals:
    def __init__(self, bridge: "ResidentBridge", cwd: str) -> None:
        self.bridge = bridge
        bridge.invocations.capture_approval_input = True
        self.cwd = cwd
        self.directory = os.stat(cwd)
        self.wait_seconds = 0.0

    def bind(self, entry: Invocation, payload: dict) -> bool:
        if (entry.name != "Bash" or payload.get("cwd") != self.cwd
                or payload["tool_input"].get("run_in_background")
                or not exact_input(entry.raw_input_json, payload["tool_input"])
                or not self.current_directory()
                or any(other is not entry and other.phase in {"before", "allowed", "after"}
                       for other in self.bridge.invocations.active.values())):
            return False
        entry.session = payload.get("session_id")
        return bool(entry.session)

    def current_directory(self) -> bool:
        try:
            return os.path.samestat(self.directory, os.stat(self.cwd))
        except OSError:
            return False

    def validate_options(self, options: ClaudeAgentOptions) -> None:
        if (options.tools != ["Bash"] or options.mcp_servers or options.agents
                or options.setting_sources or options.hooks or options.plugins or options.permission_prompt_tool_name
                or options.permission_mode not in (None, "default")):
            raise ValueError("Claude approvals require the foreground Bash tool and default permission mode")

    def compose(self, native_permission: Permission | None) -> Permission:
        hooks = [hook for hook in self.bridge.config["hooks"] if hook["event"] == "permission.request"]
        prompt = next((hook for hook in hooks if "event_tools" in hook), None)
        selectors = {"*", "bash", "native:claude-sdk:*", "native:claude-sdk:Bash"}
        routed = prompt is not None and not selectors.isdisjoint(prompt["event_tools"])

        async def permission(name: str, arguments: dict, context: ToolPermissionContext) -> PermissionResultAllow | PermissionResultDeny:
            deny = PermissionResultDeny(message="AW could not authorize this Bash call")
            ticket = dispatch.get()
            entry = self.bridge.invocations.active.get(context.tool_use_id)
            if (entry is None or ticket is None or ticket.call_id != entry.call_id
                    or entry.phase != "allowed" or entry.name != name or not entry.session
                    or not exact_input(entry.raw_input_json, arguments) or not self.current_directory()):
                return deny
            if native_permission:
                result = await native_permission(name, deepcopy(arguments), context)
                if isinstance(result, PermissionResultDeny):
                    return result
                if (not isinstance(result, PermissionResultAllow) or result.updated_permissions
                        or (result.updated_input is not None
                            and not exact_input(entry.raw_input_json, result.updated_input))):
                    return deny
            elif not routed:
                return deny
            if routed:
                payload = {"hook_event_name": "PermissionRequest", "session_id": entry.session,
                           "tool_name": name, "tool_use_id": entry.call_id, "tool_input": arguments,
                           "raw_input_json": entry.raw_input_json, "cwd": self.cwd}
                if context.decision_reason:
                    payload["reason"] = context.decision_reason
                for hook in hooks:
                    if not self.current_directory():
                        return deny
                    code, output = await self.bridge.scope.invoke(hook, payload)
                    if code or output.strip() not in (b"", b"{}"):
                        return deny
            return PermissionResultAllow() if self.current_directory() else deny

        return permission
