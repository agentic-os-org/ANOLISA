"""Optional compatibility shim delegating to the anolisa-aw-sdk-claude package."""

from types import ModuleType
from typing import Any

from aw_sdk.configuration import load_adapter

__all__ = ["ResidentClaude", "SubmissionDenied", "create_sdk_mcp_server"]


def _load_optional() -> ModuleType:
    return load_adapter("claude", "Claude")


def create_sdk_mcp_server(name: str, version: str = "1.0.0", tools: Any = None) -> Any:
    """Delegate to anolisa-aw-sdk-claude's managed in-process MCP server helper."""
    return _load_optional().create_sdk_mcp_server(name, version, tools)


def __getattr__(name: str) -> Any:
    if name in ("ResidentClaude", "SubmissionDenied"):
        return getattr(_load_optional(), name)
    raise AttributeError(name)
