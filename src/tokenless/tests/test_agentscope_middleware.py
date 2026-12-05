#!/usr/bin/env python3
"""Unit tests for the AgentScope 2.x lifecycle middleware."""

from __future__ import annotations

import copy
import asyncio
import importlib
import json
import sys
import types
import unittest
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "python" / "tokenless" / "python"))
sys.path.insert(0, str(_ROOT / "python" / "agentscope" / "src"))


class _NativeError(Exception):
    pass


@dataclass
class _CompressionResult:
    output: str
    applied: bool


class _Runtime:
    def __init__(self, data_dir=None, **_kwargs):
        self.data_dir = str(data_dir or "/tmp/tokenless-test")


class _ResultState(StrEnum):
    RUNNING = "running"
    SUCCESS = "success"
    ERROR = "error"
    DENIED = "denied"
    INTERRUPTED = "interrupted"


@dataclass
class _TextBlock:
    text: str

    def model_copy(self, *, update=None, deep=False):
        result = copy.deepcopy(self) if deep else copy.copy(self)
        for key, value in (update or {}).items():
            setattr(result, key, value)
        return result


@dataclass
class _ToolResponse:
    content: list
    state: _ResultState = _ResultState.SUCCESS

    def model_copy(self, *, update=None, deep=False):
        result = copy.deepcopy(self) if deep else copy.copy(self)
        for key, value in (update or {}).items():
            setattr(result, key, value)
        return result


@dataclass
class _ToolChunk:
    content: list
    state: _ResultState = _ResultState.RUNNING


class _ToolBase:
    def __init__(self) -> None:
        pass

    async def call(self, **_kwargs):
        raise NotImplementedError


class _Toolkit:
    def __init__(self, tools=None):
        self.tools = {tool.name: tool for tool in tools or []}

    async def get_tool(self, name):
        return self.tools.get(name)

    async def add_tool(self, tool):
        self.tools[tool.name] = tool


class _MiddlewareBase:
    async def list_tools(self):
        return []


class _PermissionBehavior(StrEnum):
    ALLOW = "allow"


@dataclass
class _PermissionDecision:
    behavior: _PermissionBehavior
    message: str


@dataclass
class _Call:
    id: str
    name: str
    input: str

    def model_copy(self, *, update=None, deep=False):
        result = copy.deepcopy(self) if deep else copy.copy(self)
        for key, value in (update or {}).items():
            setattr(result, key, value)
        return result


@dataclass
class _State:
    session_id: str
    context: list = field(default_factory=list)
    summary: object = ""
    middle_context: dict = field(default_factory=dict)


@dataclass
class _Agent:
    name: str
    state: _State


def _install_stubs() -> None:
    native = types.ModuleType("anolisa_tokenless._native")
    native._StatsQuery = object
    native._load_policy_config = lambda: "{}"
    native.CompressionResult = _CompressionResult
    native.TokenlessError = _NativeError
    native.TokenlessRuntime = _Runtime
    native.__version__ = "0.0.0-test"
    agentscope = types.ModuleType("agentscope")
    agentscope.__path__ = []
    agentscope.__version__ = "2.0.5"
    message = types.ModuleType("agentscope.message")
    message.TextBlock = _TextBlock
    message.ToolResultState = _ResultState
    middleware = types.ModuleType("agentscope.middleware")
    middleware.MiddlewareBase = _MiddlewareBase
    permission = types.ModuleType("agentscope.permission")
    permission.PermissionBehavior = _PermissionBehavior
    permission.PermissionDecision = _PermissionDecision
    tool = types.ModuleType("agentscope.tool")
    tool.ToolBase = _ToolBase
    tool.ToolChunk = _ToolChunk
    tool.ToolResponse = _ToolResponse
    tool.Toolkit = _Toolkit
    sys.modules.update(
        {
            "anolisa_tokenless._native": native,
            "agentscope": agentscope,
            "agentscope.message": message,
            "agentscope.middleware": middleware,
            "agentscope.permission": permission,
            "agentscope.tool": tool,
        }
    )


_install_stubs()
core = importlib.import_module("anolisa_tokenless")
api = importlib.import_module("tokenless_agentscope")


async def _collect(generator):
    return [item async for item in generator]


def _post_response(output: str, additional_context: str | None = None):
    return core.PostToolResponse(
        output=output,
        disposition=core.Disposition.PASSTHROUGH,
        content_type=core.ContentType.PLAIN_TEXT,
        applied_operations=(),
        recoverability=core.Recoverability.LOSSLESS,
        before_tokens=1,
        after_tokens=1,
        stash_keys=(),
        tokenizer_id="heuristic-v1",
        additional_context=additional_context,
    )


class MiddlewareTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        contracts = {
            name: api.ToolContract(core.ContentOrigin.API_RESPONSE)
            for name in ("api", "large_result")
        }
        self.middleware = api.TokenlessMiddleware(
            _config=api.TokenlessConfig(rtk_enabled=False),
            tool_contracts=contracts,
        )
        self.agent = _Agent("agent-2", _State("session-2"))

    async def test_sdk_post_tool_failure_retains_complete_result(self) -> None:
        errors = (
            (core.TokenlessError, ("stash backend unavailable",)),
            (ValueError, ("invalid Core response",)),
            (TypeError, ("invalid Core response object",)),
            (KeyError, ("missing response field",)),
            (json.JSONDecodeError, ("invalid Core JSON", "{", 0)),
            (RuntimeError, ("SDK lifecycle failure",)),
        )
        for error_type, error_args in errors:
            for failure_at in (1, 2):
                for state in (
                    _ResultState.SUCCESS,
                    _ResultState.ERROR,
                    _ResultState.INTERRUPTED,
                    _ResultState.DENIED,
                ):
                    with self.subTest(error=error_type, failure_at=failure_at, state=state):
                        calls = 0

                        async def post_tool(request):
                            nonlocal calls
                            calls += 1
                            if calls == failure_at:
                                raise error_type(*error_args)
                            return _post_response("compressed", "temporary hint")

                        self.middleware.sdk.post_tool = post_tool
                        image = object()
                        content = [
                            _TextBlock("first original result"),
                            image,
                            _TextBlock("second original result"),
                        ]
                        response = _ToolResponse(content, state=state)
                        metadata = {"duration": 3}
                        response.metadata = metadata
                        chunk = _ToolChunk([_TextBlock("streamed chunk")])

                        async def next_handler(**kwargs):
                            yield chunk
                            yield response

                        failures = self.middleware._post_tool_failures
                        with mock.patch.object(
                            self.middleware, "_status", wraps=self.middleware._status
                        ) as status:
                            with self.assertLogs("tokenless_agentscope._v2", level="ERROR") as logs:
                                result = await _collect(
                                    self.middleware.on_acting(
                                        self.agent,
                                        {"tool_call": _Call("failed-compression", "api", "{}")},
                                        next_handler,
                                    )
                                )
                        status.assert_called_once_with(state)
                        self.assertIs(result[0], chunk)
                        self.assertIs(result[1], response)
                        self.assertIs(response.content, content)
                        self.assertIs(response.metadata, metadata)
                        self.assertIs(content[1], image)
                        self.assertEqual(response.state, state)
                        self.assertEqual(content[0].text, "first original result")
                        self.assertEqual(content[2].text, "second original result")
                        self.assertEqual(calls, failure_at)
                        self.assertEqual(self.middleware._post_tool_failures, failures + 1)
                        self.assertIn(f"failures={failures + 1}", logs.output[0])
                        self.assertIn("failed-compression", logs.output[0])

    async def test_older_request_constructor_retains_original_result(self) -> None:
        adapter = sys.modules[type(self.middleware).__module__]
        request_type = adapter.PostToolRequest

        def older_request(
            *,
            result_kind,
            tool_name,
            content,
            status,
            content_origin,
            output_optimization,
            capabilities,
            attribution,
        ):
            return request_type(
                result_kind=result_kind,
                tool_name=tool_name,
                content=content,
                status=status,
                content_origin=content_origin,
                output_optimization=output_optimization,
                capabilities=capabilities,
                attribution=attribution,
            )

        post_tool = mock.AsyncMock(return_value=_post_response("unexpected replacement"))
        self.middleware.sdk.post_tool = post_tool
        response = _ToolResponse([_TextBlock("original result")])

        async def next_handler(**kwargs):
            yield response

        with mock.patch.object(adapter, "PostToolRequest", older_request):
            with self.assertLogs("tokenless_agentscope._v2", level="ERROR") as logs:
                result = await _collect(
                    self.middleware.on_acting(
                        self.agent, {"tool_call": _Call("old-wheel", "api", "{}")}, next_handler
                    )
                )
        self.assertIs(result[0], response)
        post_tool.assert_not_awaited()
        self.assertIn("unexpected keyword argument 'command'", logs.output[0])

    async def test_invalid_core_wire_response_retains_original_result(self) -> None:
        for raw in ("[]", "{", "{}", '{"output":"ignored","disposition":"unknown"}'):
            with self.subTest(raw=raw):
                response = _ToolResponse([_TextBlock("original result")])

                async def next_handler(**kwargs):
                    yield response

                with mock.patch.object(
                    self.middleware.sdk.runtime, "_post_tool_json", return_value=raw, create=True
                ) as native:
                    with self.assertLogs("tokenless_agentscope._v2", level="ERROR"):
                        result = await _collect(
                            self.middleware.on_acting(
                                self.agent,
                                {"tool_call": _Call("invalid-response", "api", "{}")},
                                next_handler,
                            )
                        )
                self.assertIs(result[0], response)
                native.assert_called_once()

    async def test_post_tool_cancellation_propagates(self) -> None:
        async def post_tool(request):
            raise asyncio.CancelledError()

        self.middleware.sdk.post_tool = post_tool
        response = _ToolResponse([_TextBlock("original result")])
        chunk = _ToolChunk([_TextBlock("streamed chunk")])

        async def next_handler(**kwargs):
            yield chunk
            yield response

        observed = []
        with self.assertRaises(asyncio.CancelledError):
            async for item in self.middleware.on_acting(
                self.agent, {"tool_call": _Call("cancelled", "api", "{}")}, next_handler
            ):
                observed.append(item)
        self.assertEqual(observed, [chunk])
        self.assertEqual(self.middleware._post_tool_failures, 0)
        self.assertEqual(response.content[0].text, "original result")

    async def test_malformed_tool_input_fails_open_instead_of_killing_the_reply(self) -> None:
        """A repairable-but-invalid tool input must not crash on_acting.

        AgentScope 2.x repairs malformed tool arguments upstream, but the
        raw string still reaches the middleware; an unguarded json.loads
        raised JSONDecodeError out of agent.reply(), killing the whole
        reply. Fail open: forward the call untransformed, keep lossless
        output handling.
        """
        chunk = _ToolChunk([_TextBlock("stream")])
        response = _ToolResponse([_TextBlock("long " * 100)])
        observed = []

        async def post_tool(request):
            observed.append(request)
            return _post_response("short")

        self.middleware.sdk.post_tool = post_tool

        async def next_handler(**kwargs):
            yield chunk
            yield response

        output = await _collect(
            self.middleware.on_acting(
                self.agent,
                {"tool_call": _Call("call-2", "api", "{'command': 'echo hi'}")},
                next_handler,
            )
        )
        self.assertIs(output[0], chunk)
        self.assertEqual(output[1].content[0].text, "short")
        self.assertEqual(response.content[0].text, "long " * 100)
        self.assertEqual(observed[0].attribution.tool_use_id, "call-2")
        self.assertIsNone(observed[0].command)

    async def test_model_call_keeps_tools_static_while_markers_change(self) -> None:
        marker = "0123456789abcdef01234567"
        marker_sets = iter((frozenset(), frozenset({marker})))

        async def before_model(request):
            self.assertEqual(request.tools[0]["function"]["name"], "api")
            self.assertEqual(request.tools[1], {"type": "web_search"})
            self.assertEqual(
                request.capabilities.recovery, core.RecoveryMethod.tool("tokenless_retrieve")
            )
            return core.BeforeModelResponse(
                tools=request.tools,
                visible_markers=next(marker_sets),
            )

        self.middleware.sdk.before_model = before_model
        observed = {}

        async def next_handler(**kwargs):
            observed.update(kwargs)
            return "model-response"

        input_kwargs = {
            "messages": [],
            "tools": [
                {
                    "type": "function",
                    "function": {"name": "api", "parameters": {}},
                },
                {"type": "web_search"},
                self.middleware._retrieve_declaration.as_function_tool(),
            ],
            "tool_choice": None,
            "current_model": object(),
        }
        result = await self.middleware.on_model_call(
            self.agent,
            input_kwargs,
            next_handler,
        )
        self.assertEqual(result, "model-response")
        first_tools = observed["tools"]
        self.assertEqual(first_tools[-1]["function"]["name"], "tokenless_retrieve")
        self.assertEqual(
            self.agent.state.middle_context["anolisa_tokenless"]["visible_markers"],
            [],
        )
        observed.clear()
        await self.middleware.on_model_call(
            self.agent,
            {**input_kwargs, "tools": first_tools},
            next_handler,
        )
        self.assertEqual(first_tools, observed["tools"])
        self.assertEqual(
            self.agent.state.middle_context["anolisa_tokenless"]["visible_markers"],
            [marker],
        )
        self.assertEqual(
            self.agent.state.middle_context["anolisa_tokenless"]["agent_id"],
            "agent-2",
        )

    async def test_acting_preserves_stream_and_transforms_final_text(self) -> None:
        observed = []

        async def post_tool(request):
            observed.append(request)
            return _post_response("short")

        self.middleware.sdk.post_tool = post_tool
        chunk = _ToolChunk([_TextBlock("stream")])
        response = _ToolResponse([_TextBlock("long " * 100)])

        async def next_handler(**kwargs):
            self.assertEqual(kwargs["tool_call"].input, "{}")
            yield chunk
            yield response

        output = await _collect(
            self.middleware.on_acting(
                self.agent, {"tool_call": _Call("call-1", "api", "{}")}, next_handler
            )
        )
        self.assertIs(output[0], chunk)
        self.assertEqual(output[1].content[0].text, "short")
        self.assertEqual(response.content[0].text, "long " * 100)
        self.assertEqual(observed[0].content_origin, core.ContentOrigin.API_RESPONSE)
        self.assertIsNone(observed[0].command)
        self.assertEqual(observed[0].attribution.tool_use_id, "call-1")

    async def test_rtk_state_reaches_the_final_response(self) -> None:
        self.middleware.config = replace(self.middleware.config, rtk_enabled=True)

        async def pre_tool(request):
            return core.PreToolResponse(
                arguments={
                    **request.arguments,
                    "command": "rtk grep needle file.txt",
                },
                action=core.PreToolAction.REPLACE_ARGUMENTS,
                output_optimization=core.OutputOptimization.RTK,
            )

        observed = []

        async def post_tool(request):
            observed.append(request)
            return _post_response(request.content)

        self.middleware.sdk.pre_tool = pre_tool
        self.middleware.sdk.post_tool = post_tool
        source = _Call(
            "call-rtk",
            "shell",
            json.dumps({"command": "grep needle file.txt"}),
        )
        chunk = _ToolChunk([_TextBlock("stream")])
        response = _ToolResponse([_TextBlock("optimized output")])

        async def next_handler(**kwargs):
            self.assertEqual(
                json.loads(kwargs["tool_call"].input)["command"],
                "rtk grep needle file.txt",
            )
            yield chunk
            yield response

        output = await _collect(
            self.middleware.on_acting(
                self.agent,
                {"tool_call": source},
                next_handler,
            )
        )

        self.assertEqual(json.loads(source.input)["command"], "grep needle file.txt")
        self.assertIs(output[0], chunk)
        self.assertIs(output[1], response)
        self.assertEqual(observed[0].output_optimization, core.OutputOptimization.RTK)
        self.assertEqual(observed[0].command, "rtk grep needle file.txt")

    async def test_error_context_is_owned_by_core(self) -> None:
        async def post_tool(request):
            self.assertEqual(request.status, core.ToolResultStatus.ERROR)
            return _post_response(
                request.content,
                "Environment diagnosis from Core.",
            )

        self.middleware.sdk.post_tool = post_tool
        response = _ToolResponse([_TextBlock("command not found")], state=_ResultState.ERROR)

        async def next_handler(**_kwargs):
            yield response

        output = await _collect(
            self.middleware.on_acting(
                self.agent, {"tool_call": _Call("call-2", "api", "{}")}, next_handler
            )
        )
        self.assertEqual(output[0].content[1].text, "Environment diagnosis from Core.")

    async def test_retrieve_uses_only_middleware_marker_state(self) -> None:
        marker = "0123456789abcdef01234567"
        self.agent.state.middle_context["anolisa_tokenless"] = {
            "visible_markers": [marker],
            "agent_id": "agent-2",
        }

        async def retrieve(request):
            self.assertEqual(request.hash_or_marker, marker.upper())
            self.assertEqual(request.visible_markers, frozenset({marker}))
            self.assertEqual(request.attribution.agent_id, "agent-2")
            return core.RetrieveResponse(hash=marker, payload="payload")

        self.middleware.sdk.retrieve = retrieve
        result = await self.middleware.retrieve_tool.call(marker.upper(), self.agent.state)
        self.assertEqual(result.content[0].text, "payload")

    async def test_retrieve_before_model_call_returns_error_chunk_instead_of_keyerror(
        self,
    ) -> None:
        marker = "0123456789abcdef01234567"
        observed = []

        async def retrieve(request):
            observed.append(request)
            raise core.TokenlessError("marker not authorized in visible context")

        self.middleware.sdk.retrieve = retrieve
        states = (
            ("empty_middle_context", _State("unseen-session", middle_context={})),
            ("none_middle_context", _State("unseen-session", middle_context=None)),
            (
                "non_mapping_state_entry",
                _State("unseen-session", middle_context={"anolisa_tokenless": None}),
            ),
            (
                "missing_agent_and_non_iterable_markers",
                _State(
                    "unseen-session",
                    middle_context={"anolisa_tokenless": {"visible_markers": None}},
                ),
            ),
        )
        for label, state in states:
            with self.subTest(case=label):
                observed.clear()
                result = await self.middleware.retrieve_tool.call(marker, state)
                self.assertEqual(result.state, _ResultState.ERROR)
                self.assertIn("not authorized", result.content[0].text)
                self.assertEqual(len(observed), 1)
                self.assertEqual(observed[0].visible_markers, frozenset())
                self.assertEqual(observed[0].attribution.agent_id, "unknown")
                self.assertEqual(observed[0].attribution.session_id, "unseen-session")

    async def test_retrieve_uses_session_agent_fallback_when_middle_context_entry_lacks_agent_id(
        self,
    ) -> None:
        marker = "0123456789abcdef01234567"
        self.middleware._session_agents["session-2"] = "agent-from-session"
        state = _State(
            "session-2",
            middle_context={"anolisa_tokenless": {"visible_markers": [marker]}},
        )

        async def retrieve(request):
            self.assertEqual(request.visible_markers, frozenset({marker}))
            self.assertEqual(request.attribution.agent_id, "agent-from-session")
            return core.RetrieveResponse(hash=marker, payload="restored")

        self.middleware.sdk.retrieve = retrieve
        result = await self.middleware.retrieve_tool.call(marker, state)
        self.assertEqual(result.content[0].text, "restored")

    async def test_retrieve_returns_error_chunk_when_session_id_missing_or_empty(
        self,
    ) -> None:
        marker = "0123456789abcdef01234567"
        called = []

        async def retrieve(request):
            called.append(request)
            return core.RetrieveResponse(hash=marker, payload="unexpected")

        self.middleware.sdk.retrieve = retrieve

        class _NoSessionState:
            middle_context = {}

        for label, state in (
            ("empty_session_id", _State("", middle_context={})),
            ("missing_session_id", _NoSessionState()),
            ("non_str_session_id", _State(123, middle_context={})),
        ):
            with self.subTest(case=label):
                result = await self.middleware.retrieve_tool.call(marker, state)
                self.assertEqual(result.state, _ResultState.ERROR)
                self.assertIn("no marker state", result.content[0].text.lower())
        self.assertEqual(called, [])

    async def test_retrieve_falls_back_to_session_markers_and_keeps_empty_entry_authoritative(
        self,
    ) -> None:
        marker = "0123456789abcdef01234567"
        self.middleware._session_markers["session-fallback"] = frozenset({marker})
        self.middleware._session_agents["session-fallback"] = "agent-9"

        # Empty middle_context without anolisa_tokenless key falls back symmetrically
        state_missing_entry = _State("session-fallback", middle_context={})
        seen = []

        async def retrieve(request):
            seen.append(request)
            return core.RetrieveResponse(hash=marker, payload="restored")

        self.middleware.sdk.retrieve = retrieve
        res1 = await self.middleware.retrieve_tool.call(marker, state_missing_entry)
        self.assertEqual(res1.content[0].text, "restored")
        self.assertEqual(seen[-1].visible_markers, frozenset({marker}))
        self.assertEqual(seen[-1].attribution.agent_id, "agent-9")

        # Authoritative empty visible_markers=[] must NOT fall back to stale session_markers
        state_empty_markers = _State(
            "session-fallback",
            middle_context={"anolisa_tokenless": {"visible_markers": [], "agent_id": "agent-9"}},
        )
        await self.middleware.retrieve_tool.call(marker, state_empty_markers)
        self.assertEqual(seen[-1].visible_markers, frozenset())

    async def test_retrieve_catches_unexpected_runtime_exception(self) -> None:
        async def retrieve(_request):
            raise RuntimeError("boom")

        self.middleware.sdk.retrieve = retrieve
        with self.assertLogs("tokenless_agentscope._v2", level="ERROR") as logs:
            result = await self.middleware.retrieve_tool.call(
                "0123456789abcdef01234567",
                _State("session-err", middle_context={}),
            )
        self.assertTrue(any("retrieve failed unexpectedly" in line for line in logs.output))
        self.assertEqual(result.state, _ResultState.ERROR)
        self.assertIn("boom", result.content[0].text)

    def test_state_helpers_handle_iterables_strings_and_non_mutable_middle_context(
        self,
    ) -> None:
        from types import MappingProxyType
        from tokenless_agentscope import _v2

        marker = "0123456789abcdef01234567"
        cases = (
            ("string_not_split", {"visible_markers": marker}, frozenset()),
            ("bytes_not_split", {"visible_markers": marker.encode()}, frozenset()),
            ("mixed_types_filtered", {"visible_markers": [1, marker, None]}, frozenset({marker})),
            ("dict_keys_iterable", {"visible_markers": {marker: True}.keys()}, frozenset({marker})),
            ("generator_iterable", {"visible_markers": (m for m in [marker])}, frozenset({marker})),
        )
        for label, entry, expected in cases:
            with self.subTest(case=label):
                st = _State("s-tbl", middle_context={"anolisa_tokenless": entry})
                self.assertEqual(_v2._marker_state(st, {}), expected)

        # Write path falls back cleanly when middle_context is read-only or non-mapping
        for label, mc in (
            ("mappingproxy", MappingProxyType({})),
            ("list_context", []),
        ):
            with self.subTest(write_case=label):
                sm: dict[str, frozenset[str]] = {}
                sa: dict[str, str] = {}
                st = _State("s-ro", middle_context=mc)
                _v2._set_marker_state(st, frozenset({marker}), "agent-ro", sm, sa)
                self.assertEqual(sm["s-ro"], frozenset({marker}))
                self.assertEqual(sa["s-ro"], "agent-ro")
                self.assertEqual(_v2._marker_state(st, sm), frozenset({marker}))
                self.assertEqual(_v2._agent_state(st, sa), "agent-ro")

    async def test_model_call_and_retrieve_preserve_latest_state_with_populated_readonly_context(
        self,
    ) -> None:
        from types import MappingProxyType

        stale_marker = "0123456789abcdef01234567"
        fresh_marker = "fedcba9876543210fedcba98"
        marker_sets = iter((frozenset(), frozenset({fresh_marker})))

        async def before_model(request):
            return core.BeforeModelResponse(
                tools=request.tools,
                visible_markers=next(marker_sets),
            )

        async def next_handler(**_kwargs):
            return "model-response"

        self.middleware.sdk.before_model = before_model
        input_kwargs = {
            "messages": [],
            "tools": [self.middleware._retrieve_declaration.as_function_tool()],
            "tool_choice": None,
            "current_model": object(),
        }

        # Turn 1: populated read-only MappingProxyType forces session-cache ownership.
        self.agent.name = "current-name"
        self.agent.state = _State(
            "session-ro-populated",
            middle_context=MappingProxyType(
                {
                    "anolisa_tokenless": {
                        "visible_markers": [stale_marker],
                        "agent_id": "previous-name",
                    }
                }
            ),
        )
        await self.middleware.on_model_call(self.agent, input_kwargs, next_handler)

        observed = []

        async def retrieve(request):
            observed.append(request)
            return core.RetrieveResponse(hash=request.hash_or_marker, payload="ok")

        self.middleware.sdk.retrieve = retrieve
        await self.middleware.retrieve_tool.call(stale_marker, self.agent.state)
        self.assertEqual(observed[-1].visible_markers, frozenset())
        self.assertEqual(observed[-1].attribution.agent_id, "current-name")

        # Turn 2: transition to mutable middle_context transfers ownership and clears
        # stale session-cache entries.
        self.agent.name = "mutable-name"
        self.agent.state = _State("session-ro-populated", middle_context={})
        await self.middleware.on_model_call(self.agent, input_kwargs, next_handler)
        self.assertNotIn("session-ro-populated", self.middleware._session_markers)
        self.assertNotIn("session-ro-populated", self.middleware._session_agents)
        await self.middleware.retrieve_tool.call(fresh_marker, self.agent.state)
        self.assertEqual(observed[-1].visible_markers, frozenset({fresh_marker}))
        self.assertEqual(observed[-1].attribution.agent_id, "mutable-name")

        # Restored populated read-only context with no session-cache entry still reads cleanly.
        restored_state = _State(
            "session-ro-restored",
            middle_context=MappingProxyType(
                {
                    "anolisa_tokenless": {
                        "visible_markers": [fresh_marker],
                        "agent_id": "restored-agent",
                    }
                }
            ),
        )
        await self.middleware.retrieve_tool.call(fresh_marker, restored_state)
        self.assertEqual(observed[-1].visible_markers, frozenset({fresh_marker}))
        self.assertEqual(observed[-1].attribution.agent_id, "restored-agent")

    async def test_retrieve_response_bypasses_post_tool(self) -> None:
        async def post_tool(_request):
            raise AssertionError("Retrieve output reached PostTool")

        self.middleware.sdk.post_tool = post_tool
        response = _ToolResponse([_TextBlock("restored payload")])

        async def next_handler(**_kwargs):
            yield response

        output = await _collect(
            self.middleware.on_acting(
                self.agent,
                {
                    "tool_call": _Call(
                        "call-retrieve",
                        "tokenless_retrieve",
                        json.dumps({"hash_or_marker": "0123456789abcdef01234567"}),
                    )
                },
                next_handler,
            )
        )
        self.assertIs(output[0], response)

    async def test_register_tools_rejects_collision(self) -> None:
        self.assertIn("Pass only the 24-character hash", self.middleware.retrieve_tool.description)
        self.assertIn("not the whole instruction", self.middleware.retrieve_tool.description)
        self.assertEqual(
            self.middleware.retrieve_tool.description,
            self.middleware._retrieve_declaration.description,
        )
        self.assertEqual(
            self.middleware.retrieve_tool.input_schema,
            self.middleware._retrieve_declaration.input_schema,
        )
        toolkit = _Toolkit()
        await self.middleware.register_tools(toolkit)
        self.assertIs(await toolkit.get_tool("tokenless_retrieve"), self.middleware.retrieve_tool)
        other = api.TokenlessMiddleware(_config=api.TokenlessConfig(rtk_enabled=False))
        with self.assertRaisesRegex(ValueError, "already contains"):
            await other.register_tools(toolkit)

    async def test_app_factory_retrieve_uses_middleware_marker_state(self) -> None:
        marker = "0123456789abcdef01234567"
        integration = api.TokenlessAgentScope(
            api.TokenlessConfig(data_dir="/tmp/tokenless-app", rtk_enabled=False),
            tool_contracts={
                "api": api.ToolContract(core.ContentOrigin.API_RESPONSE),
            },
        )
        options = integration.app_options()
        self.assertEqual(set(options), {"extra_agent_middlewares"})
        middleware = (await options["extra_agent_middlewares"]("user", "agent", "session"))[0]
        retrieve_tool = (await middleware.list_tools())[0]
        self.assertIs(retrieve_tool, middleware.retrieve_tool)

        state = types.SimpleNamespace(session_id="session", middle_context={})
        agent = types.SimpleNamespace(name="agent", state=state)

        async def before_model(request):
            return core.BeforeModelResponse(
                tools=request.tools,
                visible_markers=frozenset({marker}),
            )

        async def retrieve(request):
            self.assertEqual(request.visible_markers, frozenset({marker}))
            return core.RetrieveResponse(hash=marker, payload="payload")

        async def next_handler(**_kwargs):
            return "model-response"

        middleware.sdk.before_model = before_model
        middleware.sdk.retrieve = retrieve
        await middleware.on_model_call(
            agent,
            {"messages": [], "tools": []},
            next_handler,
        )
        result = await retrieve_tool.call(marker, state)
        self.assertEqual(result.content[0].text, "payload")

        other = (await options["extra_agent_middlewares"]("user", "agent", "other-session"))[0]
        self.assertNotEqual(other.data_dir, middleware.data_dir)

    def test_app_factory_requires_modern_tool_abi(self) -> None:
        integration = api.TokenlessAgentScope(
            api.TokenlessConfig(data_dir="/tmp/tokenless-app", rtk_enabled=False)
        )
        module = importlib.import_module("tokenless_agentscope._v2")

        with (
            mock.patch.object(module, "ToolBase", type("LegacyToolBase", (), {})),
            self.assertRaisesRegex(RuntimeError, "requires AgentScope 2.0.3"),
        ):
            integration.app_options()

    async def test_unknown_custom_tool_requires_contract(self) -> None:
        async def next_handler(**_kwargs):
            return "unreachable"

        with self.assertRaisesRegex(ValueError, "ToolContract"):
            await self.middleware.on_model_call(
                self.agent,
                {
                    "messages": [],
                    "tools": [
                        {
                            "type": "function",
                            "function": {"name": "custom", "parameters": {}},
                        }
                    ],
                },
                next_handler,
            )


if __name__ == "__main__":
    unittest.main()
