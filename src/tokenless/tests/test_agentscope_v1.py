#!/usr/bin/env python3
"""Unit tests for the AgentScope 1.x lifecycle integration."""

from __future__ import annotations

import asyncio
import copy
import functools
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
                    self.assertEqual(observed[0].capabilities.recovery.kind, "none")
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

    async def test_builtin_agentscope_tools_register_without_explicit_contracts(self) -> None:
        integration = api.TokenlessAgentScope(api.TokenlessConfig(rtk_enabled=False))
        toolkit = integration.create_toolkit()
        agent = _Agent(toolkit)
        integration.install(agent, session_id="session-builtins")

        expected_contracts = {
            "execute_shell_command": api.ToolContract(core.ContentOrigin.COMMAND_OUTPUT, "command"),
            "execute_python_code": api.ToolContract(core.ContentOrigin.COMMAND_OUTPUT),
            "view_text_file": api.ToolContract(core.ContentOrigin.FILE_CONTENT),
            "write_text_file": api.ToolContract(core.ContentOrigin.FILE_CONTENT),
            "insert_text_file": api.ToolContract(core.ContentOrigin.FILE_CONTENT),
            "Write": api.ToolContract(core.ContentOrigin.FILE_CONTENT),
            "Edit": api.ToolContract(core.ContentOrigin.FILE_CONTENT),
        }
        for name, expected in expected_contracts.items():
            async def tool_fn():
                return _Response([])

            tool_fn.__name__ = name
            toolkit.register_tool_function(tool_fn)
            self.assertIn(name, toolkit.tools)
            self.assertEqual(integration.contract_for(name), expected)

        integration.config = replace(integration.config, rtk_enabled=True)
        pre_calls = []

        async def pre_tool(request):
            pre_calls.append(request)
            return core.PreToolResponse(
                arguments={**request.arguments, "command": "rtk git status"},
                action=core.PreToolAction.REPLACE_ARGUMENTS,
                output_optimization=core.OutputOptimization.RTK,
            )

        integration.sdk.pre_tool = pre_tool
        hook = agent.hooks[("pre_acting", "tokenless")]

        py_result = await hook(
            agent,
            {"tool_call": {"name": "execute_python_code", "id": "call-py", "input": {"code": "1+1"}}},
        )
        self.assertEqual(py_result["tool_call"]["input"], {"code": "1+1"})
        self.assertEqual(pre_calls, [])

        sh_result = await hook(
            agent,
            {
                "tool_call": {
                    "name": "execute_shell_command",
                    "id": "call-sh",
                    "input": {"command": "git status"},
                }
            },
        )
        self.assertEqual(len(pre_calls), 1)
        self.assertEqual(pre_calls[0].tool_name, "execute_shell_command")
        self.assertEqual(sh_result["tool_call"]["input"]["command"], "rtk git status")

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
        with self.assertRaisesRegex(ValueError, "session_id"):
            other.install(_Agent(other.create_toolkit()), session_id="")
        with self.assertRaisesRegex(TypeError, "create_toolkit"):
            other.install(_Agent(_Toolkit()), session_id="session")

    async def test_before_model_failure_fails_open_and_clears_stale_markers(self) -> None:
        stale_marker = "0123456789abcdef01234567"
        tools = [registered.json_schema for registered in self.toolkit.tools.values()]
        cases: list[tuple[str, Any]] = [
            ("tokenless-error", mock.AsyncMock(side_effect=_TokenlessError("core unavailable"))),
            ("runtime-error", mock.AsyncMock(side_effect=RuntimeError("boom"))),
            ("non-iterable-tools", mock.AsyncMock(return_value=types.SimpleNamespace(tools="bad", visible_markers=frozenset()))),
            ("non-iterable-markers", mock.AsyncMock(return_value=types.SimpleNamespace(tools=tuple(tools), visible_markers="bad"))),
        ]
        for label, before_model in cases:
            with self.subTest(case=label):
                self.toolkit.visible_markers = frozenset({stale_marker})
                failures = self.integration._before_model_failures
                self.integration.sdk.before_model = before_model
                with self.assertLogs("tokenless_agentscope._v1", level="ERROR") as logs:
                    args, kwargs = await self.agent.model([{"role": "user", "content": "hi"}], tools=tools)
                self.assertEqual(args, ([{"role": "user", "content": "hi"}],))
                self.assertIs(kwargs["tools"], tools)
                self.assertEqual(self.toolkit.visible_markers, frozenset())
                self.assertEqual(self.integration._before_model_failures, failures + 1)
                self.assertIn(f"failures={failures + 1}", logs.output[0])

        # Generator tools are materialized so fallback does not forward an exhausted iterator.
        self.toolkit.visible_markers = frozenset({stale_marker})
        self.integration.sdk.before_model = mock.AsyncMock(side_effect=_TokenlessError("gen fail"))
        with self.assertLogs("tokenless_agentscope._v1", level="ERROR"):
            _, kwargs = await self.agent.model([], tools=(item for item in tools))
        self.assertEqual(kwargs["tools"], tools)
        self.assertEqual(self.toolkit.visible_markers, frozenset())

        # Incompatible BeforeModelRequest constructor signature fails open cleanly.
        adapter = sys.modules[type(self.integration).__module__]
        self.toolkit.visible_markers = frozenset({stale_marker})
        with mock.patch.object(adapter, "BeforeModelRequest", side_effect=TypeError("unexpected keyword argument 'visible_context'")):
            with self.assertLogs("tokenless_agentscope._v1", level="ERROR") as logs:
                _, kwargs = await self.agent.model([], tools=tools)
        self.assertIs(kwargs["tools"], tools)
        self.assertEqual(self.toolkit.visible_markers, frozenset())
        self.assertIn("unexpected keyword argument", logs.output[0])

    async def test_before_model_cancellation_and_uninstalled_errors_propagate(self) -> None:
        tools = [registered.json_schema for registered in self.toolkit.tools.values()]
        failures = self.integration._before_model_failures

        async def cancelled_before_model(request):
            del request
            raise asyncio.CancelledError()

        self.integration.sdk.before_model = cancelled_before_model
        with self.assertRaises(asyncio.CancelledError):
            await self.agent.model([], tools=tools)
        self.assertEqual(self.integration._before_model_failures, failures)

        self.integration._installed_agent = None
        uncalled = mock.AsyncMock()
        self.integration.sdk.before_model = uncalled
        with self.assertRaisesRegex(RuntimeError, "must be installed before use"):
            await self.agent.model([], tools=tools)
        uncalled.assert_not_awaited()
        self.assertEqual(self.integration._before_model_failures, failures)

    async def test_before_model_handles_messages_kwarg_tools_none_and_malformed_tools(self) -> None:
        observed_contexts: list[str] = []
        observed_tools: list[tuple[Any, ...]] = []
        marker = "abcdef0123456789abcdef01"

        async def before_model(request):
            observed_contexts.append(request.visible_context)
            observed_tools.append(request.tools)
            return core.BeforeModelResponse(tools=request.tools, visible_markers=frozenset({marker}))

        self.integration.sdk.before_model = before_model
        tools = [registered.json_schema for registered in self.toolkit.tools.values()]

        messages = [{"role": "tool", "content": f"hash_or_marker={marker}"}]
        await self.agent.model(messages=messages, tools=tools)
        self.assertIn(marker, observed_contexts[-1])
        self.assertEqual(self.toolkit.visible_markers, frozenset({marker}))

        _, none_kwargs = await self.agent.model(messages=messages, tools=None)
        self.assertIsNone(none_kwargs["tools"])
        self.assertEqual(self.toolkit.visible_markers, frozenset())

        cyclic: list[Any] = []
        cyclic.append(cyclic)
        await self.agent.model(cyclic, tools=tools)
        self.assertTrue(observed_contexts[-1])
        self.assertEqual(self.toolkit.visible_markers, frozenset({marker}))

        malformed_tools: list[Any] = [
            None,
            123,
            {"type": "function", "function": None},
            {"type": "function", "function": "bad"},
            self.toolkit.tools["tokenless_retrieve"].json_schema,
            self.toolkit.tools["large_result"].json_schema,
        ]
        await self.agent.model([], tools=malformed_tools)
        self.assertEqual(len(observed_tools[-1]), 5)
        self.assertNotIn(self.toolkit.tools["tokenless_retrieve"].json_schema, observed_tools[-1])

        for bad_tools in ("not-iterable-sequence", 42, {"function": {"name": "api"}}):
            with self.subTest(bad_tools=bad_tools):
                self.toolkit.visible_markers = frozenset({marker})
                failures = self.integration._before_model_failures
                with self.assertLogs("tokenless_agentscope._v1", level="WARNING") as logs:
                    _, kwargs = await self.agent.model([], tools=bad_tools)
                self.assertEqual(kwargs["tools"], bad_tools)
                self.assertEqual(self.toolkit.visible_markers, frozenset())
                self.assertEqual(self.integration._before_model_failures, failures + 1)
                self.assertIn("non-iterable tools", logs.output[0])

    async def test_pre_acting_sdk_failure_fails_open_and_clears_stale_rtk_state(self) -> None:
        self.integration.config = replace(self.integration.config, rtk_enabled=True)

        async def shell(command: str):
            del command
            return _Response([])

        self.toolkit.register_tool_function(shell)
        hook = self.agent.hooks[("pre_acting", "tokenless")]
        cases: list[tuple[str, Any]] = [
            ("tokenless-error", mock.AsyncMock(side_effect=_TokenlessError("rtk unavailable"))),
            ("os-error", mock.AsyncMock(side_effect=OSError("spawn failed"))),
            ("block-and-suggest", mock.AsyncMock(return_value=core.PreToolResponse(arguments={"command": "echo hi"}, action=core.PreToolAction.BLOCK_AND_SUGGEST, output_optimization=core.OutputOptimization.NONE))),
            ("non-mapping-arguments", mock.AsyncMock(return_value=types.SimpleNamespace(arguments=["bad"], action=core.PreToolAction.REPLACE_ARGUMENTS, output_optimization=core.OutputOptimization.RTK))),
            ("invalid-optimization", mock.AsyncMock(return_value=types.SimpleNamespace(arguments={"command": "rtk echo hi"}, action=core.PreToolAction.REPLACE_ARGUMENTS, output_optimization="rtk"))),
        ]
        for label, pre_tool in cases:
            with self.subTest(case=label):
                call_id = f"call-fail-{label}"
                self.toolkit.output_optimizations[call_id] = core.OutputOptimization.RTK
                self.integration.sdk.pre_tool = pre_tool
                original = {"name": "shell", "id": call_id, "input": {"command": "git status"}}
                failures = self.integration._pre_tool_failures
                with self.assertLogs("tokenless_agentscope._v1", level="ERROR") as logs:
                    forwarded = (await hook(self.agent, {"tool_call": original}))["tool_call"]
                self.assertIsNot(forwarded, original)
                self.assertEqual(forwarded["input"], {"command": "git status"})
                self.assertEqual(original["input"], {"command": "git status"})
                self.assertNotIn(call_id, self.toolkit.output_optimizations)
                self.assertEqual(self.integration._pre_tool_failures, failures + 1)
                self.assertIn(call_id, logs.output[0])

        failures = self.integration._pre_tool_failures

        async def cancelled_pre_tool(request):
            del request
            raise asyncio.CancelledError()

        self.integration.sdk.pre_tool = cancelled_pre_tool
        with self.assertRaises(asyncio.CancelledError):
            await hook(self.agent, {"tool_call": {"name": "shell", "id": "call-cancel", "input": {"command": "ls"}}})
        self.assertEqual(self.integration._pre_tool_failures, failures)

        self.integration._installed_agent = None
        uncalled = mock.AsyncMock()
        self.integration.sdk.pre_tool = uncalled
        with self.assertRaisesRegex(RuntimeError, "must be installed before use"):
            await hook(self.agent, {"tool_call": {"name": "shell", "id": "call-uninst", "input": {"command": "ls"}}})
        uncalled.assert_not_awaited()

    async def test_pre_acting_malformed_calls_unknown_tools_and_uncopyable_fields_fail_open(self) -> None:
        self.integration.config = replace(self.integration.config, rtk_enabled=True)

        async def shell(command: str):
            del command
            return _Response([])

        self.toolkit.register_tool_function(shell)
        pre_tool = mock.AsyncMock()
        self.integration.sdk.pre_tool = pre_tool
        hook = self.agent.hooks[("pre_acting", "tokenless")]

        for payload in (
            None,
            "raw",
            {},
            {"tool_call": None},
            {"tool_call": "bad"},
            {"tool_call": {"id": "call-noname", "input": {}}},
            {"tool_call": {"name": 123, "id": "call-intname", "input": {}}},
            {"tool_call": {"name": "hallucinated_tool", "id": "call-unknown", "input": {}}},
        ):
            with self.subTest(payload=payload):
                self.assertIs(await hook(self.agent, payload), payload)
        pre_tool.assert_not_awaited()

        for bad_id in (None, "", 42, ["unhashable"], {"k": "v"}):
            with self.subTest(bad_id=bad_id):
                call = {"name": "shell", "id": bad_id, "input": {"command": "ls"}}
                result = await hook(self.agent, {"tool_call": call})
                self.assertEqual(result["tool_call"]["input"], {"command": "ls"})
        pre_tool.assert_not_awaited()

        self.toolkit.output_optimizations["call-reused"] = core.OutputOptimization.RTK
        reused = {"name": "shell", "id": "call-reused", "input": "not-a-mapping"}
        result = await hook(self.agent, {"tool_call": reused})
        self.assertEqual(result["tool_call"]["input"], "not-a-mapping")
        self.assertNotIn("call-reused", self.toolkit.output_optimizations)

        class _Uncopyable:
            def __deepcopy__(self, memo):
                del memo
                raise TypeError("cannot deepcopy handle")

        handle = _Uncopyable()
        original_input = {"command": "echo ok"}
        uncopyable_call = {"name": "shell", "id": "call-uncopyable", "input": original_input, "extra": handle}
        self.integration.config = replace(self.integration.config, rtk_enabled=False)
        forwarded = (await hook(self.agent, {"tool_call": uncopyable_call}))["tool_call"]
        self.assertIs(forwarded["extra"], handle)
        self.assertIsNot(forwarded, uncopyable_call)
        self.assertIsNot(forwarded["input"], original_input)
        self.assertEqual(forwarded["input"], original_input)

        adapter = sys.modules[type(self.integration).__module__]
        cap = adapter._MAX_PENDING_OPTIMIZATIONS
        self.toolkit.output_optimizations.clear()
        for idx in range(cap + 5):
            self.toolkit.record_output_optimization(f"call-{idx}", core.OutputOptimization.RTK)
        self.assertEqual(len(self.toolkit.output_optimizations), cap)
        self.assertNotIn("call-0", self.toolkit.output_optimizations)
        self.assertIn(f"call-{cap + 4}", self.toolkit.output_optimizations)

    async def test_after_tool_and_status_handle_malformed_blocks_metadata_and_tool_calls(self) -> None:
        observed: list[Any] = []

        async def post_tool(request):
            observed.append(request)
            return _post_response(f"compressed:{request.content}")

        self.integration.sdk.post_tool = post_tool
        mixed_blocks: list[Any] = [
            None,
            "raw-block",
            {"type": "text", "text": None},
            {"type": "text", "text": 42},
            {"type": "text"},
            {"type": "text", "text": "valid payload"},
        ]
        response = _Response(mixed_blocks, metadata=["non-mapping-metadata"])
        self.assertEqual(self.integration._status(response), core.ToolResultStatus.SUCCESS)
        result = await self.integration._after_tool(
            self.toolkit, {"name": "large_result", "id": "call-mixed", "input": {}}, response
        )
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0].content, "valid payload")
        self.assertEqual(
            result.content,
            [None, "raw-block", {"type": "text", "text": None}, {"type": "text", "text": 42}, {"type": "text"}, {"type": "text", "text": "compressed:valid payload"}],
        )

        error_response = _Response(
            [{"type": "text", "text": None}, "ignored", {"type": "text", "text": "  Error: boom"}],
            metadata="non-mapping",
        )
        self.assertEqual(self.integration._status(error_response), core.ToolResultStatus.ERROR)

        for bad_content in (None, "not-a-block-list", {"type": "text", "text": "x"}):
            with self.subTest(bad_content=bad_content):
                bad_response = _Response(bad_content)  # type: ignore[arg-type]
                self.assertEqual(self.integration._status(bad_response), core.ToolResultStatus.SUCCESS)
                self.assertIs(
                    await self.integration._after_tool(
                        self.toolkit, {"name": "large_result", "id": "call-bad-content", "input": {}}, bad_response
                    ),
                    bad_response,
                )

        valid_response = _Response([{"type": "text", "text": "keep me"}])
        for bad_call in (
            None,
            "raw",
            {},
            {"name": "unknown_tool", "id": "call-1", "input": {}},
            {"name": "large_result", "id": None, "input": {}},
            {"name": "large_result", "id": ["unhashable"], "input": {}},
            {"name": "large_result", "id": "", "input": {}},
        ):
            with self.subTest(bad_call=bad_call):
                self.assertIs(await self.integration._after_tool(self.toolkit, bad_call, valid_response), valid_response)  # type: ignore[arg-type]

        self.integration.sdk.post_tool = mock.AsyncMock(
            return_value=types.SimpleNamespace(output=123, additional_context=None)
        )
        failures = self.integration._post_tool_failures
        with self.assertLogs("tokenless_agentscope._v1", level="ERROR"):
            kept = await self.integration._after_tool(
                self.toolkit, {"name": "large_result", "id": "call-bad-output", "input": {}}, valid_response
            )
        self.assertIs(kept, valid_response)
        self.assertEqual(self.integration._post_tool_failures, failures + 1)

    async def test_after_tool_preserves_distinct_additional_context_across_blocks(self) -> None:
        responses = iter(
            (
                _post_response("short-1", additional_context="note-1"),
                _post_response("short-2", additional_context="note-1"),
                _post_response("short-3", additional_context="note-2"),
            )
        )
        self.integration.sdk.post_tool = mock.AsyncMock(side_effect=lambda req: next(responses))
        original = _Response(
            [{"type": "text", "text": "block-1"}, {"type": "text", "text": "block-2"}, {"type": "text", "text": "block-3"}]
        )
        result = await self.integration._after_tool(
            self.toolkit, {"name": "large_result", "id": "call-multi-ctx", "input": {}}, original
        )
        self.assertEqual(
            result.content,
            [
                {"type": "text", "text": "short-1"},
                {"type": "text", "text": "short-2"},
                {"type": "text", "text": "short-3"},
                {"type": "text", "text": "note-1"},
                {"type": "text", "text": "note-2"},
            ],
        )

        failing = iter((_post_response("short-1", additional_context="note-1"), _TokenlessError("second block failed")))

        async def flaky_post_tool(request):
            del request
            item = next(failing)
            if isinstance(item, Exception):
                raise item
            return item

        self.integration.sdk.post_tool = flaky_post_tool
        with self.assertLogs("tokenless_agentscope._v1", level="ERROR"):
            kept = await self.integration._after_tool(
                self.toolkit, {"name": "large_result", "id": "call-multi-fail", "input": {}}, original
            )
        self.assertIs(kept, original)

    async def test_retrieve_tool_handles_invalid_inputs_and_unexpected_errors(self) -> None:
        retrieve = self.toolkit.tools["tokenless_retrieve"].original_func
        sdk_retrieve = mock.AsyncMock()
        self.integration.sdk.retrieve = sdk_retrieve

        for bad_marker in ("", "   ", None, 123, ["abc"]):
            with self.subTest(bad_marker=bad_marker):
                result = await retrieve(bad_marker)
                self.assertEqual(len(result.content), 1)
                self.assertTrue(result.content[0]["text"].startswith("Error:"))
        sdk_retrieve.assert_not_awaited()
        self.assertEqual(self.integration._retrieve_failures, 0)

        self.integration.sdk.retrieve = mock.AsyncMock(side_effect=_TokenlessError("marker not visible"))
        denied = await retrieve("0123456789abcdef01234567")
        self.assertEqual(denied.content[0]["text"], "Error: marker not visible")
        self.assertEqual(self.integration._retrieve_failures, 0)

        for label, side_effect in (
            ("value-error", mock.AsyncMock(side_effect=ValueError("corrupt wire payload"))),
            ("os-error", mock.AsyncMock(side_effect=OSError("db locked"))),
            ("non-string-payload", mock.AsyncMock(return_value=types.SimpleNamespace(payload=99))),
        ):
            with self.subTest(case=label):
                failures = self.integration._retrieve_failures
                self.integration.sdk.retrieve = side_effect
                with self.assertLogs("tokenless_agentscope._v1", level="ERROR") as logs:
                    errored = await retrieve("0123456789abcdef01234567")
                self.assertTrue(errored.content[0]["text"].startswith("Error:"))
                self.assertEqual(self.integration._retrieve_failures, failures + 1)
                self.assertIn(f"failures={failures + 1}", logs.output[0])

        async def cancelled_retrieve(request):
            del request
            raise asyncio.CancelledError()

        self.integration.sdk.retrieve = cancelled_retrieve
        with self.assertRaises(asyncio.CancelledError):
            await retrieve("0123456789abcdef01234567")

        self.integration._installed_agent = None
        with self.assertRaisesRegex(RuntimeError, "must be installed before use"):
            await retrieve("0123456789abcdef01234567")

    def test_install_rolls_back_atomically_and_validates_session_id(self) -> None:
        other = api.TokenlessAgentScope(api.TokenlessConfig(rtk_enabled=False))
        toolkit = other.create_toolkit()

        for bad_session in ("", "   ", None, 123):
            with self.subTest(bad_session=bad_session):
                with self.assertRaisesRegex(ValueError, "session_id"):
                    other.install(_Agent(toolkit), session_id=bad_session)  # type: ignore[arg-type]
                self.assertIsNone(other._installed_agent)

        bad_hook_agent = _Agent(toolkit)
        bad_hook_agent.register_instance_hook = "not-callable"  # type: ignore[assignment]
        with self.assertRaisesRegex(TypeError, "ReActAgent-compatible"):
            other.install(bad_hook_agent, session_id="session-bad-hook")
        self.assertIsNone(other._installed_agent)

        class _FlakyHookAgent(_Agent):
            def __init__(self, tk) -> None:
                super().__init__(tk)
                self.should_fail = True

            def register_instance_hook(self, kind, name, hook) -> None:
                if self.should_fail:
                    raise RuntimeError("hook registration failed")
                super().register_instance_hook(kind, name, hook)

        flaky_agent = _FlakyHookAgent(toolkit)
        original_model = flaky_agent.model
        with self.assertRaisesRegex(RuntimeError, "hook registration failed"):
            other.install(flaky_agent, session_id="session-retry")
        self.assertIs(flaky_agent.model, original_model)
        self.assertIsNone(other._installed_agent)
        self.assertIsNone(other._session_id)
        self.assertIsNone(toolkit._agent)
        self.assertIsNone(toolkit._session_id)

        flaky_agent.should_fail = False
        other.install(flaky_agent, session_id="session-retry")
        self.assertIs(other._installed_agent, flaky_agent)
        self.assertIsNot(flaky_agent.model, original_model)
        self.assertIn(("pre_acting", "tokenless"), flaky_agent.hooks)

        fresh = api.TokenlessAgentScope(api.TokenlessConfig(rtk_enabled=False))
        fresh_toolkit = fresh.create_toolkit()

        class _ReadOnlyModelAgent:
            def __init__(self, tk) -> None:
                self.name = "readonly-agent"
                self.toolkit = tk
                self._model = _Model()
                self.hooks = {}

            @property
            def model(self):
                return self._model

            def register_instance_hook(self, kind, name, hook) -> None:
                self.hooks[(kind, name)] = hook

        ro_agent = _ReadOnlyModelAgent(fresh_toolkit)
        with self.assertRaises(AttributeError):
            fresh.install(ro_agent, session_id="session-ro")
        self.assertEqual(ro_agent.hooks, {})
        self.assertIsNone(fresh._installed_agent)
        self.assertIsNone(fresh_toolkit._agent)

    async def test_toolkit_registration_handles_malformed_schema_partial_and_custom_var_kwargs(self) -> None:
        def _flexible_register(self: _Toolkit, tool_func: Any, *args: Any, **options: Any) -> None:
            del args
            target = tool_func
            while isinstance(target, functools.partial):
                target = target.func
            name = options.get("func_name") or getattr(target, "__name__", None)
            schema = options.get("json_schema") or {"type": "function", "function": {"name": name, "parameters": {}}}
            self.tools[name] = _Registered(tool_func, schema, options.get("postprocess_func"))

        async def api_tool():
            return _Response([])

        with mock.patch.object(_Toolkit, "register_tool_function", _flexible_register):
            for bad_schema in (
                {"type": "function", "function": None},
                {"type": "function", "function": {}},
                {"type": "function", "function": "not-a-dict"},
            ):
                with self.subTest(bad_schema=bad_schema):
                    self.toolkit.register_tool_function(api_tool, func_name="api", json_schema=bad_schema)
                    self.assertIn("api", self.toolkit.tools)
                    self.assertIsNotNone(self.toolkit.tools["api"].postprocess_func)

            async def shell(command: str, timeout: int = 10):
                del command, timeout
                return _Response([])

            nested_partial = functools.partial(functools.partial(shell, timeout=30))
            self.toolkit.register_tool_function(nested_partial)
            self.assertIn("shell", self.toolkit.tools)
            self.assertIsNotNone(self.toolkit.tools["shell"].postprocess_func)

            async def dynamic():
                return _Response([])

            self.toolkit.register_tool_function(dynamic)
            self.assertIsNotNone(self.toolkit.tools["dynamic"].postprocess_func)

        class _UnnamedCallable:
            async def __call__(self):
                return _Response([])

        with self.assertRaisesRegex(ValueError, "non-empty name"):
            self.toolkit.register_tool_function(_UnnamedCallable(), json_schema={"type": "function", "function": None})

    def test_tool_contract_and_declaration_validation(self) -> None:
        contracts_mod = importlib.import_module("tokenless_agentscope._contracts")
        with self.assertRaisesRegex(TypeError, "command_field"):
            api.ToolContract(core.ContentOrigin.COMMAND_OUTPUT, command_field=123)  # type: ignore[arg-type]
        for empty_field in ("", "   "):
            with self.assertRaisesRegex(ValueError, "command_field"):
                api.ToolContract(core.ContentOrigin.COMMAND_OUTPUT, command_field=empty_field)
        with self.assertRaisesRegex(ValueError, "command_output"):
            api.ToolContract(core.ContentOrigin.API_RESPONSE, command_field="command")

        with self.assertRaisesRegex(TypeError, "mapping"):
            contracts_mod.build_tool_contracts([("api", api.ToolContract(core.ContentOrigin.API_RESPONSE))])
        for bad_name in ("", "   ", 123):
            with self.assertRaisesRegex(ValueError, "tool contract name"):
                contracts_mod.build_tool_contracts({bad_name: api.ToolContract(core.ContentOrigin.API_RESPONSE)})
        with self.assertRaisesRegex(TypeError, "ToolContract"):
            contracts_mod.build_tool_contracts({"api": "not-a-contract"})
        for bad_retrieve_name in ("", "   ", None, 42):
            with self.assertRaisesRegex(ValueError, "retrieve tool name"):
                contracts_mod.retrieve_tool_declaration(bad_retrieve_name)


if __name__ == "__main__":
    unittest.main()
