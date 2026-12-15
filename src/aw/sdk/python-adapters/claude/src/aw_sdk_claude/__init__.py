"""Cooperative lifecycle for an application-owned Claude Python SDK worker."""

import asyncio
import os
from pathlib import Path
from typing import TYPE_CHECKING, Callable
from weakref import WeakSet

from aw_sdk import Instance

if TYPE_CHECKING:
    from claude_agent_sdk import ClaudeAgentOptions, SdkMcpTool
    from aw_sdk_claude._native.aw_mcp import ManagedServer
    from aw_sdk_claude._native.aw_resident import DetachedClient, ManagedClient
    from aw_sdk_claude._native.aw_submission import SubmissionDenied

__all__ = ["ResidentClaude", "SubmissionDenied", "create_sdk_mcp_server"]


class ResidentClaude:
    """Publish attach before admitting clients under an immutable AW Task.

    Clients created while an optional attachment is offline use the native SDK.
    Managed clients retain their task scope until native callbacks drain.
    """

    @classmethod
    def from_config(
        cls,
        config_file: str,
        *,
        target: str | None = None,
        descriptor_file: str | None = None,
        executable: str = "aw",
        attach_timeout_ms: int = 5000,
        reconnect_ms: int = 1000,
        on_approval_requested: Callable | None = None,
    ) -> "ResidentClaude":
        """Select wiring from a trusted descriptor or AW's offline configuration parser."""
        from aw_sdk.configuration import load_configuration
        from aw_sdk_claude._native.aw_sdk_scope import APPROVAL_PROFILE, PROFILE

        wiring = load_configuration(
            config_file,
            APPROVAL_PROFILE if on_approval_requested is not None else PROFILE,
            target,
            executable,
            descriptor_file=descriptor_file,
            requires_service=True,
        )
        if on_approval_requested is not None and wiring.get("model_transport", "relay") != "relay":
            raise ValueError("Claude approvals require the resident Messages relay")
        worker = cls(
            endpoint=wiring["endpoint"],
            target=wiring["target"],
            config=config_file,
            availability=wiring["availability"],
            input_enabled=wiring["input_enabled"],
            attach_timeout_ms=attach_timeout_ms,
            reconnect_ms=reconnect_ms,
            on_approval_requested=on_approval_requested,
        )
        worker._model_transport = wiring.get("model_transport", "relay")
        worker._http_hosts = wiring.get("allow_plaintext_http_hosts", [])
        return worker

    def __init__(
        self,
        *,
        endpoint: str,
        target: str,
        config: str | None = None,
        availability: str = "required",
        input_enabled: bool = True,
        attach_timeout_ms: int = 5000,
        reconnect_ms: int = 1000,
        on_approval_requested: Callable | None = None,
    ) -> None:
        from aw_sdk_claude._native.aw_sdk_scope import capabilities, validate_routes

        pid = os.getpid()
        if pid != os.getpgrp() or pid != os.getsid(0):
            raise RuntimeError("Cooperative Claude requires an isolated process started with setsid")
        if type(attach_timeout_ms) is not int or not 100 <= attach_timeout_ms <= 60000:
            raise ValueError("attach_timeout_ms must be 100..60000")
        self.attach_timeout_ms = attach_timeout_ms
        self.pid = pid
        self._model_transport = "relay"
        self._http_hosts: list[str] = []
        self._clients: WeakSet["ManagedClient | DetachedClient"] = WeakSet()
        self._closing: asyncio.Task | None = None
        if on_approval_requested is not None:
            from aw_sdk_claude._native.aw_approvals import verify_release

            verify_release()
        self.instance = Instance(
            endpoint=endpoint,
            target=target,
            config=Path(config).read_bytes().decode("utf-8") if config is not None else None,
            capabilities=capabilities(input_enabled, on_approval_requested is not None),
            availability=availability,
            install=validate_routes,
            reconnect_ms=reconnect_ms,
            on_approval_requested=on_approval_requested,
        )

    def _check_owner(self) -> None:
        if self.pid != os.getpid():
            raise RuntimeError("Create the Claude worker after fork")

    def listen(self, *, automatic: bool = False) -> None:
        """Publish cooperative readiness for the aw connect command."""
        self._check_owner()
        if self._closing is not None:
            raise RuntimeError("Claude worker is closed")
        self.instance.listen(automatic=automatic)

    def create_client(self, options: "ClaudeAgentOptions") -> "ManagedClient | DetachedClient":
        """Create a resident native client with AW admission at connect."""
        from aw_sdk_claude._native.aw_resident import DetachedClient, ManagedClient
        from aw_sdk_claude._native.aw_sdk_scope import SdkScope
        from aw_sdk_claude.optional import OptionalToolClient, optional_tools

        self._check_owner()
        if self._closing is not None:
            raise RuntimeError("Claude worker is closed")

        def check_open() -> None:
            self._check_owner()
            if self._closing is not None:
                raise RuntimeError("Claude worker is closed")

        if self.instance.availability == "native_fallback" and self.instance.state != "ready":
            native = DetachedClient(options, check_open)
            self._clients.add(native)
            return native
        if (self.instance.availability == "native_fallback" and self.instance.connection
                and optional_tools(self.instance.connection["routes"])):
            native = OptionalToolClient(options, check_open, self.instance)
            self._clients.add(native)
            return native
        client = ManagedClient(
            options,
            model_transport=self._model_transport,
            allow_plaintext_http_hosts=self._http_hosts,
            scope_factory=lambda install: SdkScope(
                self.instance, self.attach_timeout_ms, install, before_open=check_open
            ),
        )
        self._clients.add(client)
        return client

    async def close(self) -> None:
        """Withdraw the listener after the native client owners finish teardown."""
        self._check_owner()
        if any(client._aw_live for client in self._clients):
            raise RuntimeError("Disconnect Claude clients before closing the worker")
        if self._closing is None:
            self._closing = asyncio.create_task(self.instance.close())
        await asyncio.shield(self._closing)


def create_sdk_mcp_server(
    name: str, version: str = "1.0.0", tools: "list[SdkMcpTool] | None" = None
) -> "ManagedServer":
    """Create an in-process MCP server with the resident Adapter's effect adoption."""
    from aw_sdk_claude._native.aw_mcp import create_sdk_mcp_server as create

    return create(name, version, tools)


def __getattr__(name: str) -> type[Exception]:
    if name == "SubmissionDenied":
        from aw_sdk_claude._native.aw_submission import SubmissionDenied

        return SubmissionDenied
    raise AttributeError(name)
