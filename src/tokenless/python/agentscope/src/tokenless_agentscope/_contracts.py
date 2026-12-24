"""Explicit AgentScope tool contracts for Tokenless lifecycle translation."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from anolisa_tokenless import ContentOrigin


logger = logging.getLogger(__name__)


def _serialize_visible_context(messages: Any) -> str:
    """Serialize model messages without letting deep or cyclic values escape.

    A whole-value json.dumps keeps the existing JSON string for normal message
    lists. When that fails, each message is serialized on its own so one
    pathological element cannot drop markers carried by its healthy neighbors;
    an element that still cannot be serialized falls back to repr() and then
    to an empty string.
    """
    try:
        return json.dumps(messages, ensure_ascii=False, default=str)
    except Exception:
        logger.debug(
            "tokenless: visible_context json.dumps failed; serializing per message",
            exc_info=True,
        )
    if isinstance(messages, (list, tuple)):
        parts = []
        for message in messages:
            try:
                parts.append(json.dumps(message, ensure_ascii=False, default=str))
            except Exception:
                try:
                    parts.append(repr(message))
                except Exception:
                    parts.append("")
        return "\n".join(parts)
    try:
        return repr(messages)
    except Exception:
        return ""


@dataclass(frozen=True)
class ToolContract:
    """Declares the result origin and optional RTK command field of one tool."""

    content_origin: ContentOrigin
    command_field: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "content_origin", ContentOrigin(self.content_origin))
        if self.command_field == "":
            raise ValueError("command_field must not be empty")
        if (
            self.command_field is not None
            and self.content_origin is not ContentOrigin.COMMAND_OUTPUT
        ):
            raise ValueError("command_field requires command_output content origin")


@dataclass(frozen=True)
class RetrieveToolDeclaration:
    """AgentScope-owned declaration for marker-authorized retrieval."""

    name: str
    description: str
    input_schema: dict[str, Any]

    def as_function_tool(self) -> dict[str, Any]:
        """Returns the declaration in AgentScope's model-tool format."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }


def retrieve_tool_declaration(name: str) -> RetrieveToolDeclaration:
    """Builds the static AgentScope retrieval tool declaration."""
    return RetrieveToolDeclaration(
        name=name,
        description=(
            "Restore omitted content when needed. Pass only the 24-character hash from a "
            "visible Tokenless recovery instruction, not the whole instruction."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "hash_or_marker": {
                    "type": "string",
                    "description": "The 24-character hash from a visible recovery instruction; historical Tokenless markers are also accepted",
                }
            },
            "required": ["hash_or_marker"],
            "additionalProperties": False,
        },
    )


_COMMAND_TOOLS = frozenset(
    {
        "Bash",
        "bash",
        "Shell",
        "shell",
        "exec",
        "terminal",
        "run_shell_command",
        "run_in_terminal",
        "get_terminal_output",
        "execute_command",
        "process",
    }
)
_FILE_TOOLS = frozenset(
    {
        "Read",
        "read",
        "read_file",
        "read_many_files",
        "NotebookRead",
        "notebook_read",
        "notebookread",
    }
)
_API_TOOLS = frozenset(
    {
        "Glob",
        "glob",
        "search_file",
        "list_directory",
        "list_dir",
        # Core reserves this exact name for complete search listings, even
        # with path sharing disabled; JSON/table/log compression is excluded.
        "Grep",
        "grep",
        "grep_code",
        "grep_search",
        "search_files",
        "Lsp",
        "lsp",
    }
)


def build_tool_contracts(
    overrides: Mapping[str, ToolContract] | None,
) -> dict[str, ToolContract]:
    """Returns built-in contracts merged with explicit application contracts."""
    contracts = {
        **{name: ToolContract(ContentOrigin.COMMAND_OUTPUT, "command") for name in _COMMAND_TOOLS},
        **{name: ToolContract(ContentOrigin.FILE_CONTENT) for name in _FILE_TOOLS},
        **{name: ToolContract(ContentOrigin.API_RESPONSE) for name in _API_TOOLS},
    }
    for name, contract in (overrides or {}).items():
        if not name:
            raise ValueError("tool contract name must not be empty")
        if not isinstance(contract, ToolContract):
            raise TypeError("tool contract values must be ToolContract instances")
        contracts[name] = contract
    return contracts
