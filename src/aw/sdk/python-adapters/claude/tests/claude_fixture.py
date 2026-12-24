"""Isolate the resident worker and supply the native SDK types used by tests."""

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
import os
import sys
from types import ModuleType
from unittest.mock import patch


@contextmanager
def isolated_worker() -> Iterator[None]:
    pid = os.getpid()
    with patch("os.getpgrp", return_value=pid), patch("os.getsid", return_value=pid):
        yield


@contextmanager
def sdk_stubs() -> Iterator[type]:
    @dataclass
    class Options:
        cwd: str | None = None
        env: dict = field(default_factory=dict)
        mcp_servers: dict = field(default_factory=dict)
        hooks: dict | None = None
        can_use_tool: object = None
        permission_prompt_tool_name: str | None = None
        setting_sources: list | None = None

    class ClientStub:
        def __init__(self, options: Options) -> None:
            self.options = options
            self._query = None

        async def interrupt(self) -> None:
            raise RuntimeError("Not connected. Call connect() first.")

    modules = {
        name: ModuleType(name)
        for name in (
            "anyio", "httpx", "claude_agent_sdk", "claude_agent_sdk._internal",
            "claude_agent_sdk._internal.transport",
            "claude_agent_sdk._internal.transport.subprocess_cli",
        )
    }
    modules["anyio"].CancelScope = lambda *, shield: nullcontext()
    modules["claude_agent_sdk"].__dict__.update(
        ClaudeAgentOptions=Options,
        ClaudeSDKClient=ClientStub,
        HookMatcher=dict,
        PermissionResultDeny=dict,
        ResultMessage=type("ResultMessage", (), {}),
        SdkMcpTool=object,
        Transport=object,
        create_sdk_mcp_server=lambda *args, **kwargs: {},
    )
    modules["claude_agent_sdk._internal.transport.subprocess_cli"].SubprocessCLITransport = object
    with patch.dict(sys.modules, modules), isolated_worker():
        yield Options
