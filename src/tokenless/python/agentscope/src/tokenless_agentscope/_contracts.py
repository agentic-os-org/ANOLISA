"""Explicit AgentScope tool contracts for Tokenless lifecycle translation."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from anolisa_tokenless import ContentOrigin

logger = logging.getLogger(__name__)


class AdapterContext:
    """Keep attribution and marker diagnostics local to one integration."""

    def __init__(self) -> None:
        self._missing_agent_reported = False
        self._invalid_marker_reported = False

    def agent_id(self, agent: Any) -> str:
        raw = getattr(agent, "name", None)
        name = str(raw) if raw is not None else ""
        if name.strip():
            return name
        if not self._missing_agent_reported:
            self._missing_agent_reported = True
            logger.warning("tokenless: missing agent name, attributing calls to 'unknown'")
        return "unknown"

    def visible_markers(self, markers: frozenset[str]) -> frozenset[str]:
        valid = frozenset(item for item in markers if isinstance(item, str) and item.strip())
        if len(valid) != len(markers) and not self._invalid_marker_reported:
            self._invalid_marker_reported = True
            logger.warning("tokenless: discarded invalid visible markers from BeforeModel")
        return valid


@dataclass(frozen=True)
class ToolContract:
    """Declares the result origin and optional RTK command field of one tool."""

    content_origin: ContentOrigin
    command_field: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "content_origin", ContentOrigin(self.content_origin))
        if self.command_field is not None:
            if not isinstance(self.command_field, str):
                raise TypeError("command_field must be a string or None")
            if not self.command_field or self.command_field != self.command_field.strip():
                raise ValueError("command_field must not be empty or padded")
            if self.content_origin is not ContentOrigin.COMMAND_OUTPUT:
                raise ValueError("command_field requires command_output content origin")


@dataclass(frozen=True)
class RetrieveToolDeclaration:
    """AgentScope-owned declaration for marker-authorized retrieval."""

    name: str
    description: str

    @property
    def input_schema(self) -> dict[str, Any]:
        """Give each model and toolkit a fresh, independently mutable schema."""
        return {
            "type": "object",
            "properties": {
                "hash_or_marker": {
                    "type": "string",
                    "description": "The 24-character hash from a visible recovery instruction; historical Tokenless markers are also accepted",
                }
            },
            "required": ["hash_or_marker"],
            "additionalProperties": False,
        }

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


def tool_schema_name(schema: Any) -> str | None:
    """Extracts the declared function name from a model-tool schema, if present."""
    if not isinstance(schema, Mapping):
        return None
    function = schema.get("function")
    if not isinstance(function, Mapping):
        return None
    name = function.get("name")
    return name if isinstance(name, str) else None


def retrieve_tool_declaration(name: str) -> RetrieveToolDeclaration:
    """Builds the static AgentScope retrieval tool declaration."""
    return RetrieveToolDeclaration(
        name=name,
        description=(
            "Restore omitted content when needed. Pass only the 24-character hash from a "
            "visible Tokenless recovery instruction, not the whole instruction."
        ),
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
    if overrides is None:
        return contracts
    if not isinstance(overrides, Mapping):
        raise TypeError("tool_contracts must be a mapping of tool names to ToolContract")
    for name, contract in overrides.items():
        if not isinstance(name, str):
            raise TypeError("tool contract names must be strings")
        if not name or name != name.strip():
            raise ValueError("tool contract name must not be empty or padded")
        if not isinstance(contract, ToolContract):
            raise TypeError("tool contract values must be ToolContract instances")
        contracts[name] = contract
    return contracts
