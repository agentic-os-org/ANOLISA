#!/usr/bin/env python3
"""Unit tests for the AgentScope 1.x lifecycle integration."""

from __future__ import annotations

import asyncio
import copy
import importlib
import inspect
import json
import sys
import types
import unittest
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "python" / "tokenless" / "python"))
sys.path.insert(0, str(_ROOT / "python" / "agentscope" / "src"))


class _TokenlessError(Exception):
    pass


@dataclass
class _CompressionResult:
    output: str
    applied: bool


class _Runtime:
    def __init__(self, data_dir=None, **_kwargs):
        self.data_dir = str(data_dir or "/tmp/tokenless-test")


@dataclass
class _Response:
    content: list[dict]
    metadata: dict | None = None
    is_last: bool = True
    is_interrupted: bool = False


@dataclass
class _Registered:
    original_func: object
    json_schema: dict
    postprocess_func: object | None = None


class _Toolkit:
    def __init__(self) -> None:
        self.tools = {}

    def register_tool_function(self, func, *args, **kwargs) -> None:
        del args
        schema = kwargs.get("json_schema") or {
            "type": "function",
            "function": {"name": func.__name__, "parameters": {}},
        }
        self.tools[schema["function"]["name"]] = _Registered(
            func, schema, kwargs.get("postprocess_func")
        )


def _store_native_registration(
    toolkit: _Toolkit,
    tool_func: Any,
    json_schema: dict | None,
    postprocess_func: Any,
    **options: Any,
) -> None:
    schema = json_schema or {
        "type": "function",
        "function": {"name": options.get("func_name") or tool_func.__name__, "parameters": {}},
    }
    toolkit.tools[schema["function"]["name"]] = _Registered(tool_func, schema, postprocess_func)
    toolkit.native_options = options


def _register_v1011(
    self: _Toolkit,
    tool_func: Any,
    group_name: str = "basic",
    preset_kwargs: dict | None = None,
    func_description: str | None = None,
    json_schema: dict | None = None,
    include_long_description: bool = True,
    include_var_positional: bool = False,
    include_var_keyword: bool = False,
    postprocess_func: Any = None,
    namesake_strategy: str = "raise",
) -> None:
    """Expose AgentScope 1.0.11's public ABI without its framework dependencies."""
    _store_native_registration(
        self,
        tool_func,
        json_schema,
        postprocess_func,
        group_name=group_name,
        preset_kwargs=preset_kwargs,
        func_description=func_description,
        include_long_description=include_long_description,
        include_var_positional=include_var_positional,
        include_var_keyword=include_var_keyword,
        namesake_strategy=namesake_strategy,
    )


def _register_v1021(
    self: _Toolkit,
    tool_func: Any,
    group_name: str = "basic",
    preset_kwargs: dict | None = None,
    func_name: str | None = None,
    func_description: str | None = None,
    json_schema: dict | None = None,
    include_long_description: bool = True,
    include_var_positional: bool = False,
    include_var_keyword: bool = False,
    postprocess_func: Any = None,
    namesake_strategy: str = "raise",
    async_execution: bool = False,
) -> None:
    """Expose AgentScope 1.0.21's public ABI without its framework dependencies."""
    _store_native_registration(
        self,
        tool_func,
        json_schema,
        postprocess_func,
        group_name=group_name,
        preset_kwargs=preset_kwargs,
        func_name=func_name,
        func_description=func_description,
        include_long_description=include_long_description,
        include_var_positional=include_var_positional,
        include_var_keyword=include_var_keyword,
        namesake_strategy=namesake_strategy,
        async_execution=async_execution,
    )


def _positional_registration(
    registrar: Any,
    tool_func: Any,
    schema: dict,
    postprocess_func: Any,
) -> list[Any]:
    arguments = []
    for name, parameter in list(inspect.signature(registrar).parameters.items())[1:]:
        if name == "tool_func":
            arguments.append(tool_func)
        elif name == "json_schema":
            arguments.append(schema)
        elif name == "postprocess_func":
            arguments.append(postprocess_func)
            break
        else:
            arguments.append(parameter.default)
    return arguments


def _install_stubs() -> None:
    native = types.ModuleType("anolisa_tokenless._native")
    native._StatsQuery = object
    native._load_policy_config = lambda: "{}"
    native.CompressionResult = _CompressionResult
    native.TokenlessError = _TokenlessError
    native.TokenlessRuntime = _Runtime
    native.__version__ = "0.0.0-test"
    agentscope = types.ModuleType("agentscope")
    agentscope.__path__ = []
    agentscope.__version__ = "1.0.11"
    message = types.ModuleType("agentscope.message")
    message.TextBlock = lambda **kwargs: kwargs
    tool = types.ModuleType("agentscope.tool")
    tool.Toolkit = _Toolkit
    tool.ToolResponse = _Response
    sys.modules.update(
        {
            "anolisa_tokenless._native": native,
            "agentscope": agentscope,
            "agentscope.message": message,
            "agentscope.tool": tool,
        }
    )


_install_stubs()
core = importlib.import_module("anolisa_tokenless")
api = importlib.import_module("tokenless_agentscope")
contracts_mod = importlib.import_module("tokenless_agentscope._contracts")


class _Model:
    stream = False

    async def __call__(self, *args, **kwargs):
        return args, kwargs


class _Agent:
    def __init__(self, toolkit) -> None:
        self.name = "agent-1"
        self.toolkit = toolkit
        self.model = _Model()
        self.hooks = {}

    def register_instance_hook(self, kind, name, hook) -> None:
        self.hooks[(kind, name)] = hook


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


class AgentScopeV1Test(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        contracts = {
            name: api.ToolContract(core.ContentOrigin.API_RESPONSE)
            for name in ("large_result", "dynamic", "api")
        }
        self.integration = api.TokenlessAgentScope(
            api.TokenlessConfig(rtk_enabled=False),
            tool_contracts=contracts,
        )
        self.toolkit = self.integration.create_toolkit()

        async def large_result():
            return _Response([])

        self.toolkit.register_tool_function(large_result)
        self.agent = _Agent(self.toolkit)
        self.integration.install(self.agent, session_id="session-1")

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
                for success, interrupted in ((True, False), (False, False), (False, True)):
                    with self.subTest(
                        error=error_type,
                        failure_at=failure_at,
                        success=success,
                        interrupted=interrupted,
                    ):
                        calls = 0

                        async def post_tool(request):
                            nonlocal calls
                            calls += 1
                            if calls == failure_at:
                                raise error_type(*error_args)
                            return _post_response("compressed", "temporary hint")

                        self.integration.sdk.post_tool = post_tool
                        image = {"type": "image", "source": {"url": "https://example.com/image"}}
                        content = [
                            {"type": "text", "text": "first original result"},
                            image,
                            {"type": "text", "text": "second original result"},
                        ]
                        metadata = {"success": success, "duration": 3}
                        response = _Response(content, metadata=metadata, is_interrupted=interrupted)
                        chunk = _Response(
                            [{"type": "text", "text": "streamed chunk"}], is_last=False
                        )
                        call = {"name": "large_result", "id": "failed-compression", "input": {}}
                        registered = self.toolkit.tools["large_result"]
                        self.assertIs(await registered.postprocess_func(call, chunk), chunk)
                        self.assertEqual(calls, 0)
                        failures = self.integration._post_tool_failures
                        with mock.patch.object(
                            self.integration, "_status", wraps=self.integration._status
                        ) as status:
                            with self.assertLogs("tokenless_agentscope._v1", level="ERROR") as logs:
                                result = await registered.postprocess_func(call, response)
                        status.assert_called_once_with(response)
                        self.assertIs(result, response)
                        self.assertIs(result.content, content)
                        self.assertIs(result.metadata, metadata)
                        self.assertIs(content[1], image)
                        self.assertEqual(result.is_interrupted, interrupted)
                        self.assertEqual(content[0]["text"], "first original result")
                        self.assertEqual(content[2]["text"], "second original result")
                        self.assertEqual(calls, failure_at)
                        self.assertEqual(self.integration._post_tool_failures, failures + 1)
                        self.assertIn(f"failures={failures + 1}", logs.output[0])
                        self.assertIn("failed-compression", logs.output[0])

    async def test_older_request_constructor_retains_original_result(self) -> None:
        adapter = sys.modules[type(self.integration).__module__]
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
        self.integration.sdk.post_tool = post_tool
        response = _Response(
            [{"type": "text", "text": "original result"}], metadata={"success": True}
        )
        with mock.patch.object(adapter, "PostToolRequest", older_request):
            with self.assertLogs("tokenless_agentscope._v1", level="ERROR") as logs:
                result = await self.toolkit.tools["large_result"].postprocess_func(
                    {"name": "large_result", "id": "old-wheel", "input": {}}, response
                )
        self.assertIs(result, response)
        post_tool.assert_not_awaited()
        self.assertIn("unexpected keyword argument 'command'", logs.output[0])

    async def test_invalid_core_wire_response_retains_original_result(self) -> None:
        for raw in ("[]", "{", "{}", '{"output":"ignored","disposition":"unknown"}'):
            with self.subTest(raw=raw):
                response = _Response(
                    [{"type": "text", "text": "original result"}], metadata={"success": True}
                )
                with mock.patch.object(
                    self.integration.sdk.runtime, "_post_tool_json", return_value=raw, create=True
                ) as native:
                    with self.assertLogs("tokenless_agentscope._v1", level="ERROR"):
                        result = await self.toolkit.tools["large_result"].postprocess_func(
                            {"name": "large_result", "id": "invalid-response", "input": {}},
                            response,
                        )
                self.assertIs(result, response)
                native.assert_called_once()

    async def test_post_tool_cancellation_propagates(self) -> None:
        async def post_tool(request):
            raise asyncio.CancelledError()

        self.integration.sdk.post_tool = post_tool
        response = _Response([{"type": "text", "text": "original result"}])
        with self.assertRaises(asyncio.CancelledError):
            await self.toolkit.tools["large_result"].postprocess_func(
                {"name": "large_result", "id": "cancelled", "input": {}}, response
            )
        self.assertEqual(self.integration._post_tool_failures, 0)
        self.assertEqual(response.content[0]["text"], "original result")

    async def test_uninstalled_integration_error_remains_visible(self) -> None:
        self.integration._installed_agent = None
        post_tool = mock.AsyncMock()
        self.integration.sdk.post_tool = post_tool
        with self.assertRaisesRegex(RuntimeError, "must be installed before use"):
            await self.integration._after_tool(
                self.toolkit,
                {"name": "large_result", "id": "not-installed", "input": {}},
                _Response([{"type": "text", "text": "original result"}]),
            )
        post_tool.assert_not_awaited()
        self.assertEqual(self.integration._post_tool_failures, 0)

    async def _assert_postprocessor_chain(
        self,
        registrar: Any,
        positional: bool,
        callback_kind: str,
    ) -> None:
        order = []

        async def dynamic() -> _Response:
            return _Response([])

        def sync_postprocess(tool_call: dict, response: _Response) -> _Response:
            self.assertEqual(tool_call["name"], "dynamic")
            order.append("application")
            return replace(response, content=[{"type": "text", "text": "application-result"}])

        async def async_postprocess(tool_call: dict, response: _Response) -> _Response:
            return sync_postprocess(tool_call, response)

        def unchanged_postprocess(tool_call: dict, response: _Response) -> None:
            sync_postprocess(tool_call, response)

        previous = {
            "sync": sync_postprocess,
            "async": async_postprocess,
            "unchanged": unchanged_postprocess,
            "none": None,
        }[callback_kind]
        schema = {"type": "function", "function": {"name": "dynamic", "parameters": {}}}
        patch = (
            mock.patch.object(_Toolkit, "register_tool_function", registrar)
            if registrar is not None
            else nullcontext()
        )
        with patch:
            if positional:
                self.toolkit.register_tool_function(
                    *_positional_registration(registrar, dynamic, schema, previous),
                    namesake_strategy="override",
                )
                self.assertEqual(self.toolkit.native_options["namesake_strategy"], "override")
            else:
                self.toolkit.register_tool_function(
                    dynamic, json_schema=schema, postprocess_func=previous
                )
        registered = self.toolkit.tools["dynamic"]
        self.assertIs(registered.original_func, dynamic)
        self.assertIs(registered.json_schema, schema)

        async def post_tool(request: Any) -> Any:
            order.append("tokenless")
            self.assertEqual(
                request.content,
                "original" if callback_kind in ("none", "unchanged") else "application-result",
            )
            self.assertEqual(request.attribution.agent_id, "agent-1")
            self.assertEqual(request.attribution.session_id, "session-1")
            return _post_response("optimized")

        self.integration.sdk.post_tool = post_tool
        response = await registered.postprocess_func(
            {"name": "dynamic", "id": "call-positional", "input": {}},
            _Response([{"type": "text", "text": "original"}]),
        )
        self.assertEqual(response.content[0]["text"], "optimized")
        self.assertEqual(order, ["tokenless"] if previous is None else ["application", "tokenless"])

    async def test_positional_postprocessors_follow_native_signatures(self) -> None:
        for registrar in (_register_v1011, _register_v1021):
            for callback_kind in ("sync", "async", "unchanged", "none"):
                with self.subTest(version=registrar.__name__, callback=callback_kind):
                    await self._assert_postprocessor_chain(registrar, True, callback_kind)

    async def test_keyword_postprocessors_keep_native_and_generic_compatibility(self) -> None:
        for registrar in (_register_v1011, _register_v1021, None):
            for callback_kind in ("sync", "async", "unchanged", "none"):
                with self.subTest(registrar=registrar, callback=callback_kind):
                    await self._assert_postprocessor_chain(registrar, False, callback_kind)

    def test_duplicate_postprocessor_arguments_are_rejected(self) -> None:
        async def dynamic() -> _Response:
            return _Response([])

        schema = {"type": "function", "function": {"name": "dynamic", "parameters": {}}}
        for registrar in (_register_v1011, _register_v1021):
            with self.subTest(version=registrar.__name__):
                with mock.patch.object(_Toolkit, "register_tool_function", registrar):
                    with self.assertRaisesRegex(TypeError, "multiple values"):
                        self.toolkit.register_tool_function(
                            *_positional_registration(registrar, dynamic, schema, None),
                            postprocess_func=None,
                        )
                self.assertNotIn("dynamic", self.toolkit.tools)

    async def test_dynamic_registration_is_wrapped_and_attributed(self) -> None:
        async def dynamic():
            return _Response([])

        self.toolkit.register_tool_function(dynamic)
        registered = self.toolkit.tools["dynamic"]

        async def post_tool(request):
            self.assertEqual(request.attribution.agent_id, "agent-1")
            self.assertEqual(request.attribution.session_id, "session-1")
            self.assertEqual(request.attribution.tool_use_id, "call-1")
            self.assertEqual(request.content_origin, core.ContentOrigin.API_RESPONSE)
            self.assertIsNone(request.command)
            return _post_response("short")

        self.integration.sdk.post_tool = post_tool
        response = await registered.postprocess_func(
            {"name": "dynamic", "id": "call-1", "input": {}},
            _Response([{"type": "text", "text": "long text " * 100}]),
        )
        self.assertEqual(response.content[0]["text"], "short")

    async def test_model_proxy_keeps_retrieve_tool_static_while_markers_change(
        self,
    ) -> None:
        marker = "0123456789abcdef01234567"
        marker_sets = iter((frozenset(), frozenset({marker})))

        async def before_model(request):
            self.assertNotIn(
                "tokenless_retrieve",
                [tool.get("function", {}).get("name") for tool in request.tools],
            )
            self.assertEqual(
                request.capabilities.recovery, core.RecoveryMethod.tool("tokenless_retrieve")
            )
            return core.BeforeModelResponse(
                tools=request.tools,
                visible_markers=next(marker_sets),
            )

        self.integration.sdk.before_model = before_model
        _, first = await self.agent.model(
            [],
            tools=[registered.json_schema for registered in self.toolkit.tools.values()],
        )
        self.assertEqual(self.toolkit.visible_markers, frozenset())
        _, second = await self.agent.model([], tools=first["tools"])
        self.assertEqual(self.toolkit.visible_markers, frozenset({marker}))
        self.assertEqual(first["tools"], second["tools"])
        self.assertEqual(
            second["tools"][-1]["function"]["parameters"]["required"],
            ["hash_or_marker"],
        )

    async def test_pre_acting_preserves_original_call(self) -> None:
        original = {"name": "api", "id": "call-2", "input": {"value": 1}}
        hook = self.agent.hooks[("pre_acting", "tokenless")]
        result = await hook(self.agent, {"tool_call": original})
        self.assertIsNot(result["tool_call"], original)
        self.assertEqual(original["input"], {"value": 1})

    async def test_non_mapping_tool_input_fails_open(self) -> None:
        self.integration.config = replace(self.integration.config, rtk_enabled=True)

        async def shell(command: str):
            del command
            return _Response([])

        self.toolkit.register_tool_function(shell)
        pre_tool = mock.AsyncMock()
        observed = []

        async def post_tool(request):
            observed.append(request)
            return _post_response("short")

        self.integration.sdk.pre_tool = pre_tool
        self.integration.sdk.post_tool = post_tool
        hook = self.agent.hooks[("pre_acting", "tokenless")]
        malformed_inputs = (
            ("raw-string", True, "{'command': 'echo hi'}"),
            ("list", True, ["echo", "hi"]),
            ("integer", True, 123),
            ("none", True, None),
            ("empty-string", True, ""),
            ("missing", False, None),
        )
        for label, has_input, raw_input in malformed_inputs:
            for tool_name in ("shell", "large_result"):
                call_id = f"call-{tool_name}-{label}"
                with self.subTest(tool=tool_name, kind=label):
                    observed.clear()
                    original = {"name": tool_name, "id": call_id}
                    if has_input:
                        original["input"] = copy.deepcopy(raw_input)
                    original_snapshot = copy.deepcopy(original)
                    forwarded = (await hook(self.agent, {"tool_call": original}))["tool_call"]
                    self.assertIsNot(forwarded, original)
                    self.assertEqual(original, original_snapshot)
                    if not has_input:
                        self.assertNotIn("input", original)
                    self.assertEqual("input" in forwarded, has_input)
                    if has_input:
                        self.assertEqual(forwarded["input"], raw_input)
                    self.assertNotIn(call_id, self.toolkit.output_optimizations)
                    pre_tool.assert_not_awaited()

                    registered = self.toolkit.tools[tool_name]
                    chunk = _Response([{"type": "text", "text": "stream"}], is_last=False)
                    self.assertIs(await registered.postprocess_func(forwarded, chunk), chunk)
                    self.assertNotIn(call_id, self.toolkit.output_optimizations)

                    final = _Response([{"type": "text", "text": "long " * 100}])
                    transformed = await registered.postprocess_func(forwarded, final)
                    self.assertEqual(transformed.content[0]["text"], "short")
                    self.assertEqual(final.content[0]["text"], "long " * 100)
                    self.assertEqual(len(observed), 1)
                    self.assertEqual(observed[0].attribution.tool_use_id, call_id)
                    self.assertEqual(
                        observed[0].output_optimization,
                        core.OutputOptimization.NONE,
                    )
                    self.assertIsNone(observed[0].command)
                    self.assertNotIn(call_id, self.toolkit.output_optimizations)

    async def test_retrieve_bypasses_pre_acting_contracts(self) -> None:
        original = {
            "name": "tokenless_retrieve",
            "id": "call-retrieve",
            "input": {"hash_or_marker": "0123456789abcdef01234567"},
        }
        kwargs = {"tool_call": original}
        hook = self.agent.hooks[("pre_acting", "tokenless")]

        self.assertIs(await hook(self.agent, kwargs), kwargs)
        self.assertNotIn("call-retrieve", self.toolkit.output_optimizations)

    async def test_rtk_state_survives_until_the_final_response(self) -> None:
        self.integration.config = replace(self.integration.config, rtk_enabled=True)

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

        self.integration.sdk.pre_tool = pre_tool
        self.integration.sdk.post_tool = post_tool
        original = {
            "name": "shell",
            "id": "call-rtk",
            "input": {"command": "grep needle file.txt"},
        }
        hook = self.agent.hooks[("pre_acting", "tokenless")]
        transformed = (await hook(self.agent, {"tool_call": original}))["tool_call"]

        self.assertEqual(original["input"]["command"], "grep needle file.txt")
        self.assertEqual(transformed["input"]["command"], "rtk grep needle file.txt")
        self.assertEqual(
            self.toolkit.output_optimizations["call-rtk"],
            core.OutputOptimization.RTK,
        )

        partial = _Response([{"type": "text", "text": "stream"}], is_last=False)
        self.assertIs(
            await self.integration._after_tool(self.toolkit, transformed, partial),
            partial,
        )
        self.assertIn("call-rtk", self.toolkit.output_optimizations)

        final = _Response([{"type": "text", "text": "optimized output"}])
        self.assertIs(
            await self.integration._after_tool(self.toolkit, transformed, final),
            final,
        )
        self.assertEqual(observed[0].output_optimization, core.OutputOptimization.RTK)
        self.assertEqual(observed[0].command, "rtk grep needle file.txt")
        self.assertNotIn("call-rtk", self.toolkit.output_optimizations)

    def test_unknown_custom_tool_requires_contract(self) -> None:
        async def unknown():
            return _Response([])

        with self.assertRaisesRegex(ValueError, "ToolContract"):
            self.toolkit.register_tool_function(unknown)

    def test_retrieve_name_collision_is_rejected(self) -> None:
        original = self.toolkit.tools["tokenless_retrieve"].original_func

        async def tokenless_retrieve():
            return _Response([])

        with self.assertRaisesRegex(ValueError, "reserved"):
            self.toolkit.register_tool_function(tokenless_retrieve)
        self.assertIs(
            self.toolkit.tools["tokenless_retrieve"].original_func,
            original,
        )

    def test_requires_tokenless_toolkit_and_explicit_session(self) -> None:
        other = api.TokenlessAgentScope(api.TokenlessConfig(rtk_enabled=False))
        with self.assertRaisesRegex(RuntimeError, "installed before use"):
            other._attribution()
        for bad_session in ("", "   ", " tenant ", 123):
            with self.subTest(session_id=bad_session), self.assertRaisesRegex(ValueError, "session_id"):
                other.install(_Agent(other.create_toolkit()), session_id=bad_session)
        with self.assertRaisesRegex(TypeError, "create_toolkit"):
            other.install(_Agent(_Toolkit()), session_id="session")

    def test_contracts_reject_padded_keys(self) -> None:
        with self.assertRaisesRegex(ValueError, "command_field"):
            api.ToolContract(core.ContentOrigin.COMMAND_OUTPUT, " command ")
        contract = api.ToolContract(core.ContentOrigin.API_RESPONSE)
        with self.assertRaisesRegex(ValueError, "tool contract name"):
            contracts_mod.build_tool_contracts({" api ": contract})
        with self.assertRaisesRegex(ValueError, "name"):
            self.integration.contract_for(" api ")

    def test_contracts_validate_types(self) -> None:
        api_contract = api.ToolContract(core.ContentOrigin.API_RESPONSE)
        with self.assertRaisesRegex(TypeError, "command_field"):
            api.ToolContract(core.ContentOrigin.COMMAND_OUTPUT, 123)
        with self.assertRaisesRegex(ValueError, "command_field"):
            api.ToolContract(core.ContentOrigin.COMMAND_OUTPUT, "   ")
        with self.assertRaisesRegex(ValueError, "command_output"):
            api.ToolContract(core.ContentOrigin.API_RESPONSE, "command")
        for bad_overrides in ([], [("api", api_contract)]):
            with self.assertRaisesRegex(TypeError, "tool_contracts"):
                contracts_mod.build_tool_contracts(bad_overrides)
        with self.assertRaisesRegex(TypeError, "strings"):
            contracts_mod.build_tool_contracts({123: api_contract})
        with self.assertRaisesRegex(ValueError, "empty"):
            contracts_mod.build_tool_contracts({"   ": api_contract})
        with self.assertRaisesRegex(TypeError, "ToolContract"):
            contracts_mod.build_tool_contracts({"custom": "invalid"})

    def test_retrieve_schema_is_isolated(self) -> None:
        decl = contracts_mod.retrieve_tool_declaration("tokenless_retrieve")
        decl.input_schema["required"].clear()
        self.assertEqual(decl.input_schema["required"], ["hash_or_marker"])
        first = decl.as_function_tool()
        first["function"]["parameters"]["properties"]["extra"] = {"type": "string"}
        del first["function"]["parameters"]["additionalProperties"]
        second = decl.as_function_tool()
        self.assertNotIn("extra", second["function"]["parameters"]["properties"])
        self.assertFalse(second["function"]["parameters"]["additionalProperties"])

    def test_schema_name_handles_non_function_tools(self) -> None:
        for bad in (None, "tool", {"function": None}, {"function": "bad"}):
            self.assertIsNone(contracts_mod.tool_schema_name(bad))
        self.assertIsNone(contracts_mod.tool_schema_name({"function": {"name": 1}}))
        self.assertEqual(
            contracts_mod.tool_schema_name({"type": "function", "function": {"name": "shell"}}),
            "shell",
        )

    def test_register_tool_function_rejects_malformed_schema_and_blank_name(self) -> None:
        async def custom() -> _Response:
            return _Response([])

        for bad_schema in ({"type": "function", "function": None}, {"function": "bad"}):
            with self.assertRaisesRegex(ValueError, "non-empty name"):
                self.toolkit.register_tool_function(custom, json_schema=bad_schema)
        with self.assertRaisesRegex(ValueError, "non-empty name"):
            self.toolkit.register_tool_function(custom, func_name="   ")

    async def test_model_proxy_handles_messages_kwarg_and_non_function_tools(self) -> None:
        marker = "0123456789abcdef01234567"
        seen_contexts: list[str] = []

        async def before_model(request: Any) -> Any:
            seen_contexts.append(request.visible_context)
            return core.BeforeModelResponse(
                tools=request.tools, visible_markers=frozenset({marker})
            )

        self.integration.sdk.before_model = before_model
        tools = [
            {"type": "web_search", "function": None},
            {"type": "function", "function": {"name": "api", "parameters": {}}},
            self.integration._retrieve_declaration.as_function_tool(),
        ]
        msgs = [{"role": "user", "content": marker}]
        _, first = await self.agent.model(messages=msgs, tools=tools)
        self.assertIn(marker, json.loads(seen_contexts[0])[0]["content"])
        self.assertEqual(self.toolkit.visible_markers, frozenset({marker}))
        first["tools"][-1]["function"]["parameters"]["additionalProperties"] = True

        _, second = await self.agent.model(prompt="fallback-prompt", tools=tools)
        self.assertEqual(json.loads(seen_contexts[1]), "fallback-prompt")
        self.assertFalse(second["tools"][-1]["function"]["parameters"]["additionalProperties"])

    def test_install_rolls_back_on_hook_error_and_retries(self) -> None:
        other = api.TokenlessAgentScope(api.TokenlessConfig(rtk_enabled=False))
        toolkit = other.create_toolkit()
        agent = _Agent(toolkit)
        original_model = agent.model
        attempts = 0

        def flaky_register(kind: str, name: str, hook: Any) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("hook registration failed")
            agent.hooks[(kind, name)] = hook

        agent.register_instance_hook = flaky_register
        with self.assertRaisesRegex(RuntimeError, "hook registration failed"):
            other.install(agent, session_id="session-retry")
        self.assertIs(agent.model, original_model)
        self.assertIsNone(other._installed_agent)
        self.assertIsNone(other._session_id)
        self.assertIsNone(toolkit._agent)

        other.install(agent, session_id="session-retry")
        self.assertIn(("pre_acting", "tokenless"), agent.hooks)

    def test_blank_agent_name_warns_once(self) -> None:
        with self.assertLogs("tokenless_agentscope._contracts", level="WARNING") as logs:
            for name in ("", "   ", None):
                self.agent.name = name
                self.assertEqual(self.integration._attribution().agent_id, "unknown")
            del self.agent.name
            self.assertEqual(self.integration._attribution().agent_id, "unknown")
        self.assertEqual(len(logs.records), 1)
        self.assertIn("unknown", logs.output[0])

    async def test_retrieve_receives_only_valid_model_markers(self) -> None:
        marker = "0123456789abcdef01234567"
        self.integration.sdk.before_model = mock.AsyncMock(
            return_value=core.BeforeModelResponse(
                tools=(), visible_markers=frozenset({marker, 123, None, ""})
            )
        )
        with self.assertLogs("tokenless_agentscope._contracts", level="WARNING") as logs:
            for _ in range(2):
                await self.agent.model(messages=[], tools=[])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("marker", logs.output[0])
        retrieve = self.toolkit.tools["tokenless_retrieve"].original_func
        self.integration.sdk.retrieve = mock.AsyncMock(
            return_value=core.RetrieveResponse(hash=marker, payload="restored-payload")
        )
        self.assertEqual((await retrieve(marker)).content[0]["text"], "restored-payload")
        request = self.integration.sdk.retrieve.await_args.args[0]
        self.assertEqual(request.visible_markers, frozenset({marker}))

    async def test_retrieve_rejects_invalid_arguments_before_sdk(self) -> None:
        retrieve = self.toolkit.tools["tokenless_retrieve"].original_func
        self.integration.sdk.retrieve = mock.AsyncMock()
        for bad_arg in (None, 123, ["marker"], {"hash": "marker"}, "", "   "):
            with self.subTest(argument=bad_arg):
                self.assertTrue((await retrieve(bad_arg)).content[0]["text"].startswith("Error:"))
        self.integration.sdk.retrieve.assert_not_awaited()

    async def test_retrieve_reports_sdk_errors(self) -> None:
        marker = "0123456789abcdef01234567"
        retrieve = self.toolkit.tools["tokenless_retrieve"].original_func
        self.integration.sdk.retrieve = mock.AsyncMock(
            side_effect=core.TokenlessError("marker not visible")
        )
        self.assertEqual((await retrieve(marker)).content[0]["text"], "Error: marker not visible")
        self.integration.sdk.retrieve = mock.AsyncMock(side_effect=ValueError("invalid payload"))
        with self.assertLogs("tokenless_agentscope._v1", level="ERROR"):
            failed = await retrieve(marker)
        self.assertEqual(failed.content[0]["text"], "Error: invalid payload")

    async def test_retrieve_rejects_non_text_payload(self) -> None:
        marker = "0123456789abcdef01234567"
        retrieve = self.toolkit.tools["tokenless_retrieve"].original_func
        self.integration.sdk.retrieve = mock.AsyncMock(
            return_value=core.RetrieveResponse(hash=marker, payload=None)
        )
        with self.assertLogs("tokenless_agentscope._v1", level="ERROR"):
            failed = await retrieve(marker)
        self.assertIn("payload must be a string", failed.content[0]["text"])

    async def test_retrieve_preserves_cancellation_and_install_guard(self) -> None:
        marker = "0123456789abcdef01234567"
        retrieve = self.toolkit.tools["tokenless_retrieve"].original_func
        self.integration.sdk.retrieve = mock.AsyncMock(side_effect=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await retrieve(marker)
        self.integration._installed_agent = None
        with self.assertRaisesRegex(RuntimeError, "must be installed before use"):
            await retrieve(marker)

    async def test_before_acting_clears_stale_optimization_for_malformed_input(self) -> None:
        self.integration.config = replace(self.integration.config, rtk_enabled=True)
        pre_tool = mock.AsyncMock()
        self.integration.sdk.pre_tool = pre_tool
        hook = self.agent.hooks[("pre_acting", "tokenless")]

        bad_kwargs = {"tool_call": None}
        self.assertIs(await hook(self.agent, bad_kwargs), bad_kwargs)

        self.toolkit.output_optimizations["call-stale"] = core.OutputOptimization.RTK
        await hook(self.agent, {"tool_call": {"name": "shell", "id": "call-stale", "input": "raw"}})
        self.assertNotIn("call-stale", self.toolkit.output_optimizations)
        pre_tool.assert_not_awaited()

    async def test_after_tool_preserves_non_text_blocks(self) -> None:
        seen_texts: list[str] = []

        async def post_tool(request: Any) -> Any:
            seen_texts.append(request.content)
            return _post_response("short")

        self.integration.sdk.post_tool = post_tool
        response = _Response(
            ["raw-item", {"type": "text", "text": None}, {"type": "text", "text": "compressible"}],
            metadata="non-mapping",
        )
        updated = await self.integration._after_tool(
            self.toolkit, {"name": "large_result", "id": "call-mixed", "input": {}}, response
        )
        self.assertEqual(seen_texts, ["compressible"])
        self.assertEqual(updated.content[:2], ["raw-item", {"type": "text", "text": None}])
        self.assertEqual(updated.content[2]["text"], "short")
        self.assertEqual(
            self.integration._status(_Response([{"type": "text", "text": " Error: boom"}])),
            core.ToolResultStatus.ERROR,
        )

    async def test_unusable_tool_call_id_skips_optimization(self) -> None:
        self.integration.config = replace(self.integration.config, rtk_enabled=True)

        async def shell(command: str) -> _Response:
            return _Response([])

        self.toolkit.register_tool_function(shell)
        hook = self.agent.hooks[("pre_acting", "tokenless")]
        postprocess = self.toolkit.tools["shell"].postprocess_func
        self.integration.sdk.pre_tool = mock.AsyncMock()
        self.integration.sdk.post_tool = mock.AsyncMock()
        self.integration._post_tool_failures = 2
        response = _Response([{"type": "text", "text": "keep-me"}])
        ids = ({}, {"id": None}, {"id": ""}, {"id": "  "}, {"id": 42})
        for index, fields in enumerate(ids):
            with self.subTest(fields=fields):
                call = {"name": "shell", "input": {"command": "ls"}, **fields}
                forwarded = (await hook(self.agent, {"tool_call": call}))["tool_call"]
                self.assertEqual(forwarded, call)
                self.assertEqual(self.toolkit.output_optimizations, {})
                with self.assertLogs("tokenless_agentscope._v1", level="DEBUG") as logs:
                    self.assertIs(await postprocess(forwarded, response), response)
                self.assertEqual(self.integration._post_tool_failures, 2)
                self.assertEqual(
                    [record.levelname for record in logs.records],
                    ["WARNING" if index == 0 else "DEBUG"],
                )
        self.integration.sdk.pre_tool.assert_not_called()
        self.integration.sdk.post_tool.assert_not_called()


if __name__ == "__main__":
    unittest.main()
