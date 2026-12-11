"""Bind public SDK MCP handlers to one client without guessing native tool-use IDs."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import logging
import re
from typing import Any
import weakref

from claude_agent_sdk import SdkMcpTool, create_sdk_mcp_server as sdk_server
if __package__:
    from .aw_claude import CallbackFailure, _copy_json
else:
    from aw_claude import CallbackFailure, _copy_json

SOURCE = "claude-sdk-mcp/v1"
_servers = weakref.WeakKeyDictionary()


def identifier(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is None:
        raise ValueError(
            "AW MCP names require 1..128 ASCII letters, digits, underscores or hyphens"
        )
    return value


@dataclass(frozen=True)
class _Claim:
    key: str
    bridge: Any


def _reportable_fault(hook: dict[str, Any], payload: dict[str, Any], bridge: Any) -> bool:
    """Report-configured tool.after faults keep the checked result and continue.

    A latched scope validity failure already stopped this task; identity and
    lifecycle faults must not be downgraded to a skipped observation step.
    """
    return (
        payload["event"] == "tool.after"
        and hook.get("on_error") == "report"
        and bridge.failure_reply("tool.after", hook) == {}
    )


def _valid_block(block: Any) -> bool:
    if not isinstance(block, dict):
        return False
    kind = block.get("type")
    if kind == "text":
        return isinstance(block.get("text"), str)
    if kind == "image":
        return all(isinstance(block.get(key), str) for key in ("data", "mimeType"))
    if kind == "resource_link":
        # The SDK stringifies the URI and joins nonempty names and descriptions.
        return all(
            not block.get(key) or isinstance(block[key], str) for key in ("name", "description")
        )
    if kind == "resource":
        resource = block.get("resource") or {}
        return "text" not in resource or isinstance(resource["text"], str)
    # The SDK skips unsupported block types.
    return True


def _checked_result(result: Any) -> dict[str, Any]:
    # Freeze the exact envelope inspected by the Hook and returned to the SDK.
    try:
        snapshot = json.loads(json.dumps(result, ensure_ascii=False, allow_nan=False).encode())
        if (
            isinstance(snapshot, dict)
            and "isError" not in snapshot
            and type(snapshot.get("is_error", False)) is bool
        ):
            content = snapshot.get("content", [])
            if isinstance(content, list) and all(_valid_block(block) for block in content):
                return snapshot
    except (TypeError, ValueError, OverflowError, RecursionError):
        pass
    return {"content": [{"type": "text", "text": "Invalid MCP tool result"}], "is_error": True}


class ManagedServer(dict):
    """A dict-compatible public SDK configuration, claimed once by one task client."""

    def __init__(self, name: str, version: str, tools: list[SdkMcpTool[Any]]) -> None:
        self._claim: _Claim | None = None
        tools = [replace(tool) for tool in tools]
        self._native_definition = (name, version, tools)
        names = [identifier(tool.name) for tool in tools]
        if len(set(names)) != len(names):
            raise ValueError("AW MCP tool names must be unique")
        self._names = tuple(names)
        wrapped = []
        for tool in tools:

            async def handler(arguments: dict[str, Any], tool: SdkMcpTool[Any] = tool) -> Any:
                return await self.invoke(tool, arguments)

            wrapped.append(replace(tool, handler=handler))
        super().__init__(sdk_server(name, version, wrapped))
        _servers[self["instance"]] = weakref.ref(self)

    @property
    def claimed(self) -> bool:
        return self._claim is not None

    @property
    def key(self) -> str | None:
        return self._claim.key if self._claim is not None else None

    @property
    def bridge(self) -> Any:
        return self._claim.bridge if self._claim is not None else None

    @property
    def names(self) -> tuple[str, ...]:
        return self._names

    def claim(self, key: str, bridge: Any) -> set[str]:
        if self.claimed:
            raise ValueError("Create a fresh AW MCP server for each task client")
        self._claim = _Claim(identifier(key), bridge)
        bridge.mcp_servers.add(self._claim.key)
        return {f"mcp__{self._claim.key}__{name}" for name in self._names}

    def release(self) -> None:
        if self._claim is not None:
            self._claim = replace(self._claim, bridge=None)

    async def steps(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        bridge = self.bridge
        if bridge is None:
            raise CallbackFailure("MCP server has no live task client")
        try:
            bridge.scope.check()
            if bridge.failure:
                raise CallbackFailure("MCP task has already stopped")
            for hook in bridge.config["hooks"]:
                if hook["event"] != payload["event"]:
                    continue
                try:
                    code, output = await bridge.scope.invoke(hook, payload)
                except Exception as error:
                    if payload["event"] == "tool.before" and not bridge.scope.failed:
                        return {"content": [{"type": "text", "text": "AW could not confirm this tool check"}],
                                "is_error": True}
                    if not _reportable_fault(hook, payload, bridge):
                        raise
                    logging.getLogger(__name__).error(
                        "AW %s/%s failed: %s; on_error=%s",
                        payload["event"],
                        hook["step"],
                        type(error).__name__,
                        hook["on_error"],
                    )
                    continue
                if code == 2 and payload["event"] == "tool.before":
                    reason = json.loads(output or b'"Blocked by AW policy"')
                    if not isinstance(reason, str):
                        raise CallbackFailure("MCP denial reason is invalid")
                    return {"content": [{"type": "text", "text": reason}], "is_error": True}
                if code != 0:
                    if payload["event"] == "tool.before" and not bridge.scope.failed:
                        return {"content": [{"type": "text", "text": "AW could not confirm this tool check"}],
                                "is_error": True}
                    if not _reportable_fault(hook, payload, bridge):
                        raise CallbackFailure("MCP Hook execution failed")
                    logging.getLogger(__name__).error(
                        "AW %s/%s failed: exit %d; on_error=%s",
                        payload["event"],
                        hook["step"],
                        code,
                        hook["on_error"],
                    )
                    continue
                directive = json.loads(output or b"{}")
                if directive == {}:
                    continue
                if not hook["replace_result"] or set(directive) != {"aw_mcp_result"}:
                    raise CallbackFailure("MCP Hook returned an unsupported directive")
                original = payload["tool_result"]
                result = directive["aw_mcp_result"]
                if payload["is_error"] or "structuredContent" in original:
                    raise CallbackFailure("MCP result is not eligible for replacement")
                blocks = result.get("content") if isinstance(result, dict) else None
                if (
                    not isinstance(blocks, list)
                    or len(blocks) != 1
                    or blocks[0].get("type") != "text"
                    or not isinstance(blocks[0].get("text"), str)
                ):
                    raise CallbackFailure("MCP replacement requires one text block")
                compared = _copy_json(result)
                compared["content"][0]["text"] = original["content"][0]["text"]
                if compared != original:
                    raise CallbackFailure("MCP replacement changed the native result envelope")
                return result
            return None
        except Exception:
            bridge.failure_reply(payload["event"], {})
            await bridge.stop_task()
            raise CallbackFailure("AW stopped the MCP task after a callback failure") from None

    async def invoke(self, tool: SdkMcpTool[Any], arguments: dict[str, Any]) -> dict[str, Any]:
        claim = self._claim
        bridge = claim.bridge if claim is not None else None
        if bridge is None:
            raise CallbackFailure("MCP server must belong to a connected AW task client")
        bridge.scope.check()
        async with bridge.invocations.callback() as ticket:
            entry = None
            try:
                name = f"mcp__{claim.key}__{tool.name}"
                if reason := bridge.invocations.rejection_reason(ticket.call_id, name):
                    return {"content": [{"type": "text", "text": reason}], "is_error": True}
                entry = bridge.invocations.claim(ticket.call_id, name, arguments, "before")
                return await self.execute(entry, claim, tool, arguments)
            except Exception:
                if entry is None or entry.phase != "adopted":
                    bridge.failure_reply("tool.after", {})
                    await bridge.stop_task()
                raise

    async def execute(
        self, entry: Any, claim: _Claim, tool: SdkMcpTool[Any], arguments: dict[str, Any]
    ) -> dict[str, Any]:
        bridge = claim.bridge
        payload = {
            "aw_source": SOURCE,
            "event": "tool.before",
            "scope_id": bridge.scope.handle["binding"]["instance_id"],
            "invocation_id": entry.call_id,
            "server": claim.key,
            "tool_name": tool.name,
            "tool_input": _copy_json(arguments),
        }
        denial = await self.steps(payload)
        if denial is not None:
            await bridge.invocations.finish(entry)
            return denial
        await bridge.scope.validate()
        entry.phase = "allowed"
        try:
            result = await tool.handler(_copy_json(arguments))
        except Exception as error:
            bridge.invocations.claim(entry.call_id, entry.name, arguments, "after")
            await self.steps(
                {
                    **payload,
                    "event": "tool.after",
                    "is_error": True,
                    "tool_result": {
                        "content": [{"type": "text", "text": str(error)}],
                        "is_error": True,
                    },
                }
            )
            await bridge.invocations.finish(entry)
            raise
        snapshot = _checked_result(result)
        bridge.invocations.claim(entry.call_id, entry.name, arguments, "after")
        replacement = await self.steps(
            {
                **payload,
                "event": "tool.after",
                "tool_result": snapshot,
                "is_error": snapshot.get("is_error", False),
            }
        )
        await bridge.invocations.finish(entry)
        return replacement if replacement is not None else snapshot


def create_sdk_mcp_server(
    name: str, version: str = "1.0.0", tools: list[SdkMcpTool[Any]] | None = None
) -> ManagedServer:
    """Keep the SDK tool catalog and closures; attach the server in create_client options."""
    return ManagedServer(identifier(name), version, list(tools or []))


def native_servers(servers: Any) -> Any:
    """Use the original SDK handlers when a conversation has no managed invocation ledger."""
    if not isinstance(servers, dict):
        return servers
    result = servers
    for key, value in servers.items():
        if not isinstance(value, dict) or value.get("type") != "sdk":
            continue
        reference = _servers.get(value["instance"])
        managed = reference() if reference else None
        if managed is not None:
            if result is servers:
                result = dict(servers)
            result[key] = sdk_server(*managed._native_definition)
    return result


def snapshot_servers(servers: Any) -> Any:
    """Freeze server selection while retaining the SDK instances and business closures."""
    if not isinstance(servers, dict):
        return servers
    return {
        name: dict(server) if isinstance(server, dict) else server
        for name, server in servers.items()
    }


def claim_servers(servers: Any, bridge: Any) -> list[ManagedServer]:
    pending = []
    seen = set()
    if isinstance(servers, dict):
        # Delimiter-bearing server keys can alias another server's tool namespace.
        managed_present = any(
            isinstance(value, dict)
            and value.get("type") == "sdk"
            and _servers.get(value.get("instance")) is not None
            for value in servers.values()
        )
        if managed_present:
            for key in servers:
                identifier(key)
                if "__" in key:
                    raise ValueError(
                        "Managed MCP configurations forbid ambiguous server keys containing __"
                    )
        for key, server in servers.items():
            if isinstance(server, dict) and server.get("type") == "sdk":
                reference = _servers.get(server.get("instance"))
                managed = reference() if reference is not None else None
                if managed is not None:
                    if managed.claimed or id(managed) in seen:
                        raise ValueError("Create a fresh AW MCP server for each task client")
                    seen.add(id(managed))
                    pending.append((key, managed))
    # Complete synchronous validation before consuming any server's one-use claim.
    for key, managed in pending:
        bridge.mcp_names.update(managed.claim(key, bridge))
    return [managed for _, managed in pending]
