# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for MCP tool schema types and optional argument forwarding."""

import asyncio
import sys
from pathlib import Path
from typing import List
from unittest.mock import AsyncMock

import pytest
from mcp.server.fastmcp.tools import Tool

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner.mcp_mock_services import _python_type_for, build_tool_handler

OPTIONAL_PROPERTIES = {
    "text": {"type": "string"},
    "count": {"type": "integer"},
    "amount": {"type": "number"},
    "flag": {"type": "boolean"},
    "tags": {"type": "array", "items": {"type": "string"}},
    "data": {"type": "object"},
}
FALSY_VALUES = {"text": "", "count": 0, "amount": 0.0, "flag": False, "tags": [], "data": {}}


@pytest.mark.parametrize(
    ("prop_info", "expected_type"),
    [
        ({"type": "string"}, str),
        ({"type": "integer"}, int),
        ({"type": "number"}, float),
        ({"type": "boolean"}, bool),
        ({"type": "object"}, dict),
        ({"type": "array"}, list),
        ({"type": "array", "items": {"type": "string"}}, List[str]),
        ({"type": "array", "items": {"type": "integer"}}, List[int]),
        ({"type": "unknown_type"}, str),
        ({}, str),
    ],
)
def test_python_type_for(prop_info: dict, expected_type: object) -> None:
    assert _python_type_for(prop_info) == expected_type


def test_handler_preserves_required_schema_types() -> None:
    props = {
        **OPTIONAL_PROPERTIES,
        "plain_list": {"type": "array"},
        "ids": {"type": "array", "items": {"type": "integer"}},
    }
    handler = build_tool_handler(AsyncMock(), "test_tool", props, list(props))
    tool = Tool.from_function(handler, name="test_tool")

    assert set(tool.parameters["required"]) == set(props)
    for name, prop_info in props.items():
        schema = tool.parameters["properties"][name]
        assert schema["type"] == prop_info["type"]
        if "items" in prop_info:
            assert schema["items"]["type"] == prop_info["items"]["type"]


def test_no_annotation_generates_string() -> None:
    async def handler(*, recipients):
        pass

    tool = Tool.from_function(handler, name="test_no_annotation")

    assert tool.parameters["properties"]["recipients"]["type"] == "string"


@pytest.fixture
def optional_tool() -> tuple[Tool, AsyncMock]:
    call_tool = AsyncMock(return_value="{}")
    props = {"subject": {"type": "string"}, **OPTIONAL_PROPERTIES}
    handler = build_tool_handler(call_tool, "submit_report", props, ["subject"])
    return Tool.from_function(handler, name="submit_report"), call_tool


def test_unset_optional_parameters_keep_concrete_schema_types(
    optional_tool: tuple[Tool, AsyncMock],
) -> None:
    tool, _ = optional_tool

    assert tool.parameters["required"] == ["subject"]
    for name, prop_info in OPTIONAL_PROPERTIES.items():
        schema = tool.parameters["properties"][name]
        assert schema["type"] == prop_info["type"]
        assert schema["default"] is None
    assert tool.parameters["properties"]["tags"]["items"]["type"] == "string"


def test_unset_optional_parameters_are_omitted_from_payload(
    optional_tool: tuple[Tool, AsyncMock],
) -> None:
    tool, call_tool = optional_tool

    assert asyncio.run(tool.run({"subject": "Report"})) == "{}"

    call_tool.assert_awaited_once_with("submit_report", subject="Report")


def test_caller_supplied_falsy_values_are_forwarded(
    optional_tool: tuple[Tool, AsyncMock],
) -> None:
    tool, call_tool = optional_tool

    asyncio.run(tool.run({"subject": "Report", **FALSY_VALUES}))

    call_tool.assert_awaited_once_with("submit_report", subject="Report", **FALSY_VALUES)
    for name, value in FALSY_VALUES.items():
        assert type(call_tool.await_args.kwargs[name]) is type(value)


def test_explicit_schema_defaults_are_preserved_and_forwarded() -> None:
    call_tool = AsyncMock(return_value="{}")
    defaults = {**FALSY_VALUES, "note": None}
    props = {
        "subject": {"type": "string"},
        "unset": {"type": "string"},
        **{
            name: {**prop_info, "default": defaults[name]}
            for name, prop_info in OPTIONAL_PROPERTIES.items()
        },
        "note": {"type": "string", "default": None},
    }
    handler = build_tool_handler(call_tool, "submit_report", props, ["subject"])
    tool = Tool.from_function(handler, name="submit_report")

    assert tool.parameters["required"] == ["subject"]
    for name, value in defaults.items():
        schema = tool.parameters["properties"][name]
        assert schema["type"] == props[name]["type"]
        assert schema["default"] == value
        assert type(schema["default"]) is type(value)

    asyncio.run(tool.run({"subject": "Report"}))

    call_tool.assert_awaited_once_with("submit_report", subject="Report", **defaults)
    for name, value in defaults.items():
        assert type(call_tool.await_args.kwargs[name]) is type(value)
