#!/usr/bin/env python3
"""Unit tests for the QwenPaw plugin lifecycle (no QwenPaw, AgentScope or wheel)."""

from __future__ import annotations

import copy
import importlib
import importlib.util
import json
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_PLUGIN_SRC = _ROOT / "adapters" / "tokenless" / "qwenpaw"
sys.path.insert(0, str(_ROOT / "python" / "tokenless" / "python"))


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


def _model_copy(self, *, update=None, deep=False):
    result = copy.deepcopy(self) if deep else copy.copy(self)
    for key, value in (update or {}).items():
        setattr(result, key, value)
    return result


@dataclass
class _TextBlock:
    text: str

    model_copy = _model_copy


@dataclass
class _DataBlock:
    data: bytes


@dataclass
class _ToolResponse:
    content: list
    state: _ResultState = _ResultState.SUCCESS

    model_copy = _model_copy


@dataclass
class _ToolChunk:
    content: list
    state: _ResultState = _ResultState.RUNNING


class _MiddlewareBase:
    pass


@dataclass
class _Call:
    id: str
    name: str
    input: str

    model_copy = _model_copy


@dataclass
class _State:
    session_id: str
    middle_context: dict = field(default_factory=dict)


@dataclass
class _Agent:
    name: str
    state: _State
    toolkit: object = None


_CURRENT_STATE: list = [None]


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
    message = types.ModuleType("agentscope.message")
    message.TextBlock = _TextBlock
    message.ToolResultState = _ResultState
    middleware = types.ModuleType("agentscope.middleware")
    middleware.MiddlewareBase = _MiddlewareBase
    tool = types.ModuleType("agentscope.tool")
    tool.ToolChunk = _ToolChunk
    tool.ToolResponse = _ToolResponse
    qwenpaw = types.ModuleType("qwenpaw")
    qwenpaw.__path__ = []
    config = types.ModuleType("qwenpaw.config")
    config.__path__ = []
    context = types.ModuleType("qwenpaw.config.context")
    context.get_current_agent_state = lambda: _CURRENT_STATE[0]
    sys.modules.update(
        {
            "anolisa_tokenless._native": native,
            "agentscope": agentscope,
            "agentscope.message": message,
            "agentscope.middleware": middleware,
            "agentscope.tool": tool,
            "qwenpaw": qwenpaw,
            "qwenpaw.config": config,
            "qwenpaw.config.context": context,
        }
    )


_install_stubs()
core = importlib.import_module("anolisa_tokenless")

# QwenPaw loads the installed bundle, whose plugin.json is stamped; stamp a
# sandbox copy so the source tree stays untouched.
_SANDBOX = Path(tempfile.mkdtemp(prefix="tokenless-qwenpaw-test-"))
shutil.copy(_PLUGIN_SRC / "plugin.py", _SANDBOX / "plugin.py")
(_SANDBOX / "plugin.json").write_text(
    (_PLUGIN_SRC / "plugin.json.in")
    .read_text(encoding="utf-8")
    .replace("@VERSION@", "0.0.0-test"),
    encoding="utf-8",
)
_spec = importlib.util.spec_from_file_location("qwenpaw_tokenless_plugin", _SANDBOX / "plugin.py")
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

DATA_DIR = "/tmp/tokenless-qwenpaw-test-data"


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


class _FakeApi:
    def __init__(self) -> None:
        self.middlewares: list = []
        self.tools: list = []

    def register_middleware(self, factory, *, priority):
        self.middlewares.append((factory, priority))

    def register_tool(self, **kwargs):
        self.tools.append(kwargs)


class PluginTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.sdk = core.TokenlessSdk(core.TokenlessConfig(data_dir=DATA_DIR, rtk_enabled=False))
        plugin._SDKS.clear()
        plugin._SDKS[DATA_DIR] = self.sdk
        self.middleware = plugin.TokenlessMiddleware(self.sdk, DATA_DIR)
        self.agent = _Agent(name="Paw", state=_State(session_id="session-1"))
        _CURRENT_STATE[0] = None

        async def pre_tool(_request):
            raise AssertionError("pre_tool must not run for this tool")

        self.sdk.pre_tool = pre_tool

    def test_register_wires_middleware_and_retrieve_tool(self) -> None:
        api = _FakeApi()
        with self.assertNoLogs(plugin.logger, level="WARNING"):
            plugin.plugin.register(api)
        self.assertEqual(api.middlewares, [(plugin._factory, 100)])
        self.assertEqual(len(api.tools), 1)
        self.assertEqual(api.tools[0]["tool_name"], "tokenless_retrieve")
        self.assertIs(api.tools[0]["tool_func"], plugin.tokenless_retrieve)
        self.assertTrue(api.tools[0]["enabled"])
        self.assertEqual(api.tools[0]["tool_type"], "internal")

    def test_register_warns_on_wheel_version_mismatch(self) -> None:
        stamped = json.loads((_SANDBOX / "plugin.json").read_text(encoding="utf-8"))
        stamped["version"] = "9.9.9"
        (_SANDBOX / "plugin.json").write_text(json.dumps(stamped), encoding="utf-8")
        try:
            with self.assertLogs(plugin.logger, level="WARNING") as logs:
                plugin.plugin.register(_FakeApi())
        finally:
            stamped["version"] = "0.0.0-test"
            (_SANDBOX / "plugin.json").write_text(json.dumps(stamped), encoding="utf-8")
        self.assertIn("plugin 9.9.9 runs against anolisa_tokenless 0.0.0-test", logs.output[0])

    def test_factory_uses_workspace_data_dir_and_caches_sdk(self) -> None:
        ctx = types.SimpleNamespace(
            workspace=types.SimpleNamespace(workspace_dir="/tmp/tokenless-qwenpaw-test-data/..")
        )
        plugin._SDKS["/tmp/.tokenless"] = self.sdk
        middleware = plugin._factory(ctx, agent_config=None)
        self.assertIs(middleware.sdk, self.sdk)
        self.assertEqual(middleware.data_dir, "/tmp/.tokenless")

    def test_factory_resolves_relative_workspace_dirs(self) -> None:
        ctx = types.SimpleNamespace(workspace=types.SimpleNamespace(workspace_dir="relative/ws"))
        expected = str(Path("relative/ws").resolve() / ".tokenless")
        plugin._SDKS[expected] = self.sdk
        self.assertEqual(plugin._factory(ctx, agent_config=None).data_dir, expected)

    def test_factory_uses_absolute_configured_data_dir(self) -> None:
        ctx = types.SimpleNamespace(workspace=types.SimpleNamespace(workspace_dir="/testbed"))
        with mock.patch.dict("os.environ", {"TOKENLESS_DATA_DIR": DATA_DIR}):
            middleware = plugin._factory(ctx, agent_config=None)
        self.assertEqual(middleware.data_dir, DATA_DIR)
        self.assertIs(middleware.sdk, self.sdk)

    def test_factory_rejects_relative_configured_data_dir(self) -> None:
        ctx = types.SimpleNamespace(workspace=types.SimpleNamespace(workspace_dir="/testbed"))
        with mock.patch.dict("os.environ", {"TOKENLESS_DATA_DIR": "relative/state"}):
            with self.assertRaisesRegex(ValueError, "must be absolute"):
                plugin._factory(ctx, agent_config=None)

    def test_sdk_is_configured_with_the_registered_retrieve_tool(self) -> None:
        fake_sdk = lambda config: types.SimpleNamespace(config=config)  # noqa: E731
        with mock.patch.object(core, "TokenlessSdk", side_effect=fake_sdk):
            sdk = plugin._sdk_for("/tmp/tokenless-qwenpaw-test-config")
        self.assertEqual(sdk.config.retrieve_tool_name, "tokenless_retrieve")
        self.assertTrue(sdk.config.rtk_enabled)

    def test_sdk_inherits_compression_switches_from_the_host_environment(self) -> None:
        with (
            mock.patch.dict(
                "os.environ",
                {
                    "TOKENLESS_DIFF_COMPRESSION_ENABLED": "1",
                    "TOKENLESS_HTML_EXTRACTION_ENABLED": "false",
                    "TOKENLESS_SEARCH_PATH_SHARING_ENABLED": "0",
                    "TOKENLESS_COMPRESSION_ENABLED": "0",
                },
            ),
            mock.patch.object(
                core, "TokenlessSdk",
                side_effect=lambda config: types.SimpleNamespace(config=config),
            ),
        ):
            sdk = plugin._sdk_for("/tmp/tokenless-qwenpaw-test-switches")
        self.assertTrue(sdk.config.diff_compression_enabled)
        self.assertFalse(sdk.config.html_extraction_enabled)
        self.assertFalse(sdk.config.search_path_sharing_enabled)
        self.assertFalse(sdk.config.compression_enabled)

    def test_register_refuses_a_wheel_without_the_required_sdk_surface(self) -> None:
        api = _FakeApi()
        with mock.patch.dict(core.__dict__):
            del core.RecoveryMethod
            with self.assertLogs(plugin.logger, level="ERROR") as logs:
                plugin.plugin.register(api)
        self.assertIn("lacks RecoveryMethod", logs.output[0])
        self.assertEqual(api.middlewares, [])
        self.assertEqual(api.tools, [])

    def test_register_refuses_a_wheel_whose_constructor_lost_a_field(self) -> None:
        """A wheel that only lost a keyword argument must not reach the model.

        `anolisa_tokenless` 0.8.4 shipped a `PostToolRequest` without `command`
        while the deployed plugin already passed `command=`; both name guards
        passed and the middleware raised TypeError on the first tool call.
        """

        @dataclass(frozen=True)
        class _StalePostToolRequest:
            result_kind: object
            tool_name: str
            content: str
            status: object
            content_origin: object
            output_optimization: object
            capabilities: object
            attribution: object

        api = _FakeApi()
        with mock.patch.object(core, "PostToolRequest", _StalePostToolRequest):
            with self.assertLogs(plugin.logger, level="ERROR") as logs:
                plugin.plugin.register(api)
        self.assertIn("lacks PostToolRequest.command", logs.output[0])
        self.assertEqual(api.middlewares, [])
        self.assertEqual(api.tools, [])

    def test_register_refuses_a_field_that_only_takes_a_position(self) -> None:
        """A positional-only parameter cannot receive the keyword we pass.

        `def __init__(self, command, /, ...)` spells every required name and
        still raises TypeError on `PostToolRequest(command=...)`, so the guard
        must report it exactly like a wheel that dropped the field.
        """

        class _PositionalOnlyPostToolRequest:
            def __init__(
                self,
                command,
                /,
                result_kind,
                tool_name,
                content,
                status,
                content_origin,
                output_optimization,
                capabilities,
                attribution,
            ) -> None:
                pass

        api = _FakeApi()
        with mock.patch.object(core, "PostToolRequest", _PositionalOnlyPostToolRequest):
            with self.assertLogs(plugin.logger, level="ERROR") as logs:
                plugin.plugin.register(api)
        self.assertIn("lacks PostToolRequest.command", logs.output[0])
        self.assertEqual(api.middlewares, [])
        self.assertEqual(api.tools, [])

    def test_register_refuses_a_positional_only_field_beside_kwargs(self) -> None:
        """`**kwargs` does not rescue a field declared positional-only.

        The signature names every field and still accepts arbitrary keywords,
        yet `PostToolRequest(command=...)` raises `TypeError: missing 1
        required positional argument: 'command'`. Skipping the whole class on
        `**kwargs` therefore passes an unusable wheel; each field has to be
        judged by whether it can actually receive the keyword.
        """

        class _CombinedPostToolRequest:
            def __init__(
                self,
                command,
                /,
                result_kind,
                tool_name,
                content,
                status,
                content_origin,
                output_optimization,
                capabilities,
                attribution,
                **_kwargs,
            ) -> None:
                pass

        api = _FakeApi()
        with mock.patch.object(core, "PostToolRequest", _CombinedPostToolRequest):
            with self.assertLogs(plugin.logger, level="ERROR") as logs:
                plugin.plugin.register(api)
        self.assertIn("lacks PostToolRequest.command", logs.output[0])
        self.assertEqual(api.middlewares, [])
        self.assertEqual(api.tools, [])

    def test_register_accepts_a_constructor_that_takes_arbitrary_keywords(self) -> None:
        class _LooseConfig:
            def __init__(self, **_kwargs: object) -> None:
                pass

        api = _FakeApi()
        with mock.patch.object(core, "TokenlessConfig", _LooseConfig):
            with self.assertNoLogs(plugin.logger, level="WARNING"):
                plugin.plugin.register(api)
        self.assertEqual(api.middlewares, [(plugin._factory, 100)])

    async def test_model_call_compresses_schemas_and_records_markers(self) -> None:
        seen = {}

        async def before_model(request):
            seen["request"] = request
            return core.BeforeModelResponse(
                tools=({"type": "function", "function": {"name": "read_file", "description": "short"}},),
                visible_markers=frozenset({"<<tokenless:b>>", "<<tokenless:a>>"}),
            )

        self.sdk.before_model = before_model
        tools = [
            {"type": "function", "function": {"name": "read_file", "description": "long"}},
            plugin.RETRIEVE_DECLARATION,
        ]
        input_kwargs = {"messages": [{"role": "user", "content": "hi"}], "tools": tools, "tool_choice": "auto"}
        snapshot = copy.deepcopy(input_kwargs)

        async def next_handler(**kwargs):
            return kwargs

        result = await self.middleware.on_model_call(self.agent, input_kwargs, next_handler)

        self.assertEqual(seen["request"].tools, (tools[0],))
        self.assertEqual(seen["request"].attribution, core.Attribution("qwenpaw", "session-1"))
        self.assertEqual(seen["request"].capabilities.recovery, core.RecoveryMethod.tool("tokenless_retrieve"))
        self.assertEqual(json.loads(seen["request"].visible_context), snapshot["messages"])
        self.assertEqual(
            result["tools"],
            [
                {"type": "function", "function": {"name": "read_file", "description": "short"}},
                plugin.RETRIEVE_DECLARATION,
            ],
        )
        self.assertEqual(result["tool_choice"], "auto")
        self.assertEqual(input_kwargs, snapshot)
        self.assertEqual(
            self.agent.state.middle_context["anolisa_tokenless"],
            {
                "visible_markers": ["<<tokenless:a>>", "<<tokenless:b>>"],
                "agent_id": "qwenpaw",
                "data_dir": DATA_DIR,
            },
        )

    async def test_shell_call_is_rewritten_on_a_copy_and_result_replaced(self) -> None:
        seen = {}

        async def pre_tool(request):
            seen["pre"] = request
            return core.PreToolResponse(
                arguments={"command": "/rtk ls"},
                action=core.PreToolAction.REPLACE_ARGUMENTS,
                output_optimization=core.OutputOptimization.RTK,
            )

        async def post_tool(request):
            seen["post"] = request
            return _post_response("small")

        self.sdk.pre_tool = pre_tool
        self.sdk.post_tool = post_tool
        call = _Call(id="call-1", name="execute_shell_command", input='{"command": "ls"}')
        forwarded = {}

        async def next_handler(**kwargs):
            forwarded.update(kwargs)
            yield "stream-chunk"
            yield _ToolResponse(content=[_TextBlock(text="big output")])

        items = await _collect(self.middleware.on_acting(self.agent, {"tool_call": call}, next_handler))

        self.assertEqual(seen["pre"].tool_name, "execute_shell_command")
        self.assertEqual(seen["pre"].arguments, {"command": "ls"})
        self.assertEqual(seen["pre"].command_field, "command")
        self.assertEqual(seen["pre"].attribution, core.Attribution("qwenpaw", "session-1", "call-1"))
        self.assertTrue(seen["pre"].capabilities.replace_arguments)
        self.assertFalse(seen["pre"].capabilities.block_and_suggest)
        self.assertEqual(forwarded["tool_call"].input, '{"command":"/rtk ls"}')
        self.assertEqual(call.input, '{"command": "ls"}')
        self.assertEqual(seen["post"].content_origin, core.ContentOrigin.COMMAND_OUTPUT)
        self.assertEqual(seen["post"].command, "/rtk ls")
        self.assertEqual(seen["post"].output_optimization, core.OutputOptimization.RTK)
        self.assertEqual(seen["post"].capabilities.recovery, core.RecoveryMethod())
        self.assertEqual(seen["post"].status, core.ToolResultStatus.SUCCESS)
        self.assertEqual(seen["post"].result_kind, core.ResultKind.TOOL)
        self.assertEqual(seen["post"].tool_name, "execute_shell_command")
        self.assertEqual(items[0], "stream-chunk")
        self.assertEqual(items[1].content, [_TextBlock(text="small")])

    async def test_post_tool_constructor_failure_preserves_original_response(self) -> None:
        original = core.PostToolRequest
        seen = {}

        def released_request(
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
            return original(
                result_kind=result_kind,
                tool_name=tool_name,
                content=content,
                status=status,
                content_origin=content_origin,
                output_optimization=output_optimization,
                capabilities=capabilities,
                attribution=attribution,
            )

        async def post_tool(request):
            seen["request"] = request
            return _post_response("small")

        self.sdk.post_tool = post_tool
        response = _ToolResponse(content=[_TextBlock(text="big output")])
        with mock.patch.object(core, "PostToolRequest", released_request):
            with self.assertLogs(plugin.logger, level="ERROR"):
                result = await self.middleware._after_response(
                    response,
                    "execute_shell_command",
                    "command_output",
                    core.OutputOptimization.NONE,
                    core.Attribution("qwenpaw", "session-1", "call-1"),
                    "cat output.txt",
                )
        self.assertIs(result, response)
        self.assertNotIn("request", seen)
        self.assertEqual(self.middleware.post_tool_failures, 1)

    async def test_post_tool_failure_preserves_all_original_blocks(self) -> None:
        calls = 0

        async def post_tool(_request):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise core.TokenlessError("invalid JSON")
            return _post_response("short")

        self.sdk.post_tool = post_tool
        response = _ToolResponse(content=[_TextBlock(text="first"), _TextBlock(text="second")])
        with self.assertLogs(plugin.logger, level="ERROR"):
            result = await self.middleware._after_response(
                response,
                "execute_shell_command",
                "command_output",
                core.OutputOptimization.NONE,
                core.Attribution("qwenpaw", "session-1", "call-1"),
                "cat output.txt",
            )
        self.assertIs(result, response)
        self.assertEqual(result.content, [_TextBlock(text="first"), _TextBlock(text="second")])
        self.assertEqual(self.middleware.post_tool_failures, 1)

    async def test_recovery_after_invalid_arguments(self) -> None:
        requests = []
        pre_calls = []

        async def pre(request):
            pre_calls.append(request)
            return core.PreToolResponse(
                arguments=request.arguments,
                action=core.PreToolAction.PASSTHROUGH,
                output_optimization=core.OutputOptimization.NONE,
            )

        async def post(request):
            requests.append(request)
            return _post_response("small")

        self.middleware.sdk.pre_tool = pre
        self.middleware.sdk.post_tool = post
        for index, (payload, state) in enumerate([
            ("{'command':'echo hi'}", _ResultState.SUCCESS),
            ("[]", _ResultState.SUCCESS),
            ("[]", _ResultState.ERROR),
            ('{"command":"echo hi"}', _ResultState.SUCCESS),
        ]):
            call = _Call(str(index), "execute_shell_command", payload)

            forwarded = []

            async def forward(_state=state, _seen=forwarded, **kwargs):
                _seen.append(kwargs["tool_call"].input)
                yield _ToolResponse([_TextBlock("big")], _state)

            await _collect(self.middleware.on_acting(self.agent, {"tool_call": call}, forward))
            if index < 3:
                self.assertEqual(forwarded, [payload])
                self.assertFalse(pre_calls)
                self.assertIsNone(requests[-1].command)

        self.assertEqual(
            [r.capabilities.recovery.kind for r in requests],
            ["none", "none", "none", "tool"],
        )

    async def test_non_object_shell_arguments_fail_open(self) -> None:
        """Non-object args are forwarded untransformed instead of raising.

        Raising out of on_acting kills the whole agent reply (nothing in
        the agentscope chain catches it); the host's own argument handling
        is the agent-oriented rejection path.
        """
        call = _Call(id="call-1", name="execute_shell_command", input='["ls"]')
        forwarded = {}

        async def post_tool(_request):
            return _post_response("small")

        self.sdk.post_tool = post_tool

        async def next_handler(**kwargs):
            forwarded.update(kwargs)
            yield _ToolResponse(content=[_TextBlock(text="big output")])

        items = await _collect(
            self.middleware.on_acting(self.agent, {"tool_call": call}, next_handler)
        )
        self.assertEqual(forwarded["tool_call"].input, '["ls"]')
        self.assertTrue(items)

    async def test_malformed_json_arguments_fail_open(self) -> None:
        """Repairable-but-invalid JSON must not kill the agent reply.

        agentscope 2.x repairs e.g. single-quoted arguments upstream, but
        the raw string still reaches the middleware; an unguarded
        json.loads raised JSONDecodeError out of agent.reply() and the
        tool never ran.
        """
        call = _Call(
            id="call-2", name="execute_shell_command", input="{'command': 'echo hi'}"
        )
        seen = {}

        async def pre_tool(_request):
            seen["pre"] = _request
            raise AssertionError("pre_tool must not run for malformed input")

        async def post_tool(request):
            seen["post"] = request
            return _post_response("short")

        self.sdk.pre_tool = pre_tool
        self.sdk.post_tool = post_tool
        forwarded = {}

        async def next_handler(**kwargs):
            forwarded.update(kwargs)
            yield "stream-chunk"
            yield _ToolResponse(content=[_TextBlock(text="big output")])

        items = await _collect(
            self.middleware.on_acting(self.agent, {"tool_call": call}, next_handler)
        )
        self.assertEqual(items[0], "stream-chunk")
        self.assertEqual(items[1].content, [_TextBlock(text="short")])
        self.assertEqual(
            forwarded["tool_call"].input, "{'command': 'echo hi'}"
        )
        self.assertEqual(seen["post"].attribution.tool_use_id, "call-2")

    async def test_deeply_nested_shell_arguments_fail_open(self) -> None:
        """Deeply nested JSON raises RecursionError, not JSONDecodeError.

        json.loads hits the interpreter recursion limit on deeply nested
        arrays and raises RecursionError, which escaped the fail-open
        handler and killed the whole agent reply. Treat it like any other
        malformed input: forward untransformed and keep lossless output.
        """
        depth = sys.getrecursionlimit() * 50
        payload = "[" * depth + "0" + "]" * depth
        call = _Call(id="call-deep", name="execute_shell_command", input=payload)
        seen = {}

        async def pre_tool(_request):
            raise AssertionError("pre_tool must not run for deeply nested input")

        async def post_tool(request):
            seen["post"] = request
            return _post_response("short")

        self.sdk.pre_tool = pre_tool
        self.sdk.post_tool = post_tool
        forwarded = {}

        async def next_handler(**kwargs):
            forwarded.update(kwargs)
            yield "stream-chunk"
            yield _ToolResponse(content=[_TextBlock(text="big output")])

        items = await _collect(
            self.middleware.on_acting(self.agent, {"tool_call": call}, next_handler)
        )
        self.assertEqual(items[0], "stream-chunk")
        self.assertEqual(items[1].content, [_TextBlock(text="short")])
        self.assertEqual(forwarded["tool_call"].input, payload)
        self.assertEqual(seen["post"].attribution.tool_use_id, "call-deep")
        self.assertEqual(seen["post"].capabilities.recovery.kind, "none")
        self.assertEqual(
            seen["post"].output_optimization, core.OutputOptimization.NONE
        )
        self.assertIsNone(seen["post"].command)

    async def test_deeply_nested_messages_do_not_break_model_call(self) -> None:
        """Deeply nested messages must not escape on_model_call as RecursionError.

        json.dumps raises RecursionError on deeply nested message payloads;
        the model call must still reach the next handler with the compressed
        tools and a string visible context.
        """
        nested: object = 0
        for _ in range(sys.getrecursionlimit() * 50):
            nested = [nested]
        seen = {}

        async def before_model(request):
            seen["request"] = request
            return core.BeforeModelResponse(
                tools=request.tools,
                visible_markers=frozenset({"<<tokenless:a>>"}),
            )

        self.sdk.before_model = before_model

        async def next_handler(**kwargs):
            return kwargs

        result = await self.middleware.on_model_call(
            self.agent,
            {"messages": nested, "tools": [plugin.RETRIEVE_DECLARATION]},
            next_handler,
        )
        self.assertIsInstance(seen["request"].visible_context, str)
        self.assertEqual(result["tools"], [plugin.RETRIEVE_DECLARATION])
        self.assertEqual(
            self.agent.state.middle_context["anolisa_tokenless"]["visible_markers"],
            ["<<tokenless:a>>"],
        )

    async def test_block_and_suggest_is_rejected(self) -> None:
        async def pre_tool(_request):
            return core.PreToolResponse(
                arguments={}, action=core.PreToolAction.BLOCK_AND_SUGGEST,
                output_optimization=core.OutputOptimization.RTK,
            )

        self.sdk.pre_tool = pre_tool
        call = _Call(id="call-1", name="execute_shell_command", input='{"command": "ls"}')

        async def next_handler(**_kwargs):
            yield _ToolResponse(content=[])

        with self.assertRaises(RuntimeError):
            await _collect(self.middleware.on_acting(self.agent, {"tool_call": call}, next_handler))

    async def test_passthrough_exceptions_and_default_api_response_routing(self) -> None:
        seen = {}

        async def pre_tool(_request):
            raise AssertionError("pre_tool must not run outside execute_shell_command")

        async def post_tool(request):
            seen[request.tool_name] = request
            return _post_response(request.content)

        self.sdk.pre_tool = pre_tool
        self.sdk.post_tool = post_tool

        passthrough_tools = (
            "read_file",
            "migration_compat_read_file",
            "recall_context",
            "recall_history",
            "recall_history_python",
            "view_image",
            "view_video",
            "view_audio",
        )
        default_api_tools = (
            "grep_search",
            "web_fetch",
            "review__echo",
            "mcp__weather__lookup",
            "custom_plugin_tool",
        )

        for name in passthrough_tools + default_api_tools:
            call = _Call(id=f"call-{name}", name=name, input="{}")

            async def next_handler(**kwargs):
                self.assertIs(kwargs["tool_call"], call)
                yield _ToolResponse(content=[_TextBlock(text="payload")])

            items = await _collect(
                self.middleware.on_acting(self.agent, {"tool_call": call}, next_handler)
            )
            self.assertEqual(items[0].content, [_TextBlock(text="payload")])

        for name in passthrough_tools:
            req = seen[name]
            self.assertEqual(req.content_origin, core.ContentOrigin.FILE_CONTENT, name)
            self.assertIsNone(req.command, name)
            self.assertEqual(req.output_optimization, core.OutputOptimization.NONE, name)
            self.assertEqual(
                req.capabilities.recovery,
                core.RecoveryMethod.tool("tokenless_retrieve"),
                name,
            )

        for name in default_api_tools:
            req = seen[name]
            self.assertEqual(req.content_origin, core.ContentOrigin.API_RESPONSE, name)
            self.assertIsNone(req.command, name)
            self.assertEqual(req.output_optimization, core.OutputOptimization.NONE, name)
            self.assertEqual(
                req.capabilities.recovery,
                core.RecoveryMethod.tool("tokenless_retrieve"),
                name,
            )

    async def test_classification_never_touches_agent_toolkit(self) -> None:
        origins = {}

        async def post_tool(request):
            origins[request.tool_name] = request.content_origin
            return _post_response(request.content)

        class _ExplodingToolkit:
            @property
            def tool_groups(self):
                raise AssertionError("on_acting must not inspect toolkit.tool_groups")

            async def check_tool_available(self, _name, _groups):
                raise AssertionError("on_acting must not call toolkit.check_tool_available")

            async def get_tool(self, _name):
                raise AssertionError("on_acting must not call toolkit.get_tool")

        self.sdk.post_tool = post_tool
        self.agent.toolkit = _ExplodingToolkit()

        for name in ("read_file", "review__echo", "mcp__weather__lookup", "custom_plugin_tool"):
            call = _Call(id=f"call-{name}", name=name, input="{}")

            async def next_handler(**_kwargs):
                yield _ToolResponse(content=[_TextBlock(text="payload")])

            await _collect(
                self.middleware.on_acting(self.agent, {"tool_call": call}, next_handler)
            )

        self.assertEqual(origins["read_file"], core.ContentOrigin.FILE_CONTENT)
        self.assertEqual(origins["review__echo"], core.ContentOrigin.API_RESPONSE)
        self.assertEqual(origins["mcp__weather__lookup"], core.ContentOrigin.API_RESPONSE)
        self.assertEqual(origins["custom_plugin_tool"], core.ContentOrigin.API_RESPONSE)

    async def test_unlisted_tool_multiblock_and_error_responses_preserve_protocol_semantics(
        self,
    ) -> None:
        seen = []

        async def post_tool(request):
            seen.append(request)
            if request.status is core.ToolResultStatus.SUCCESS:
                return _post_response(f"compact:{request.content}")
            return _post_response(request.content)

        self.sdk.post_tool = post_tool

        ok_call = _Call(id="call-ok", name="playwright__browser_snapshot", input="{}")
        ok_resp = _ToolResponse(
            content=[_TextBlock(text="snapshot"), _DataBlock(data=b"png"), _TextBlock(text="tail")]
        )

        async def ok_handler(**_kwargs):
            yield ok_resp

        ok_items = await _collect(
            self.middleware.on_acting(self.agent, {"tool_call": ok_call}, ok_handler)
        )
        self.assertEqual(
            ok_items[0].content,
            [
                _TextBlock(text="compact:snapshot"),
                _DataBlock(data=b"png"),
                _TextBlock(text="compact:tail"),
            ],
        )
        self.assertEqual(
            [(r.content_origin, r.status, r.capabilities.recovery) for r in seen],
            [
                (
                    core.ContentOrigin.API_RESPONSE,
                    core.ToolResultStatus.SUCCESS,
                    core.RecoveryMethod.tool("tokenless_retrieve"),
                )
            ]
            * 2,
        )

        seen.clear()
        err_call = _Call(id="call-err", name="playwright__browser_snapshot", input="{}")
        err_resp = _ToolResponse(content=[_TextBlock(text="timeout")], state=_ResultState.ERROR)

        async def err_handler(**_kwargs):
            yield err_resp

        err_items = await _collect(
            self.middleware.on_acting(self.agent, {"tool_call": err_call}, err_handler)
        )
        self.assertIs(err_items[0], err_resp)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].content_origin, core.ContentOrigin.API_RESPONSE)
        self.assertEqual(seen[0].status, core.ToolResultStatus.ERROR)
        self.assertEqual(seen[0].capabilities.recovery, core.RecoveryMethod())

    async def test_error_status_maps_and_additional_context_is_appended(self) -> None:
        seen = []

        async def post_tool(request):
            seen.append(request)
            return _post_response(request.content, additional_context="hint" if len(seen) == 1 else "ignored")

        self.sdk.post_tool = post_tool
        call = _Call(id="call-1", name="web_fetch", input="{}")
        original = _ToolResponse(
            content=[_TextBlock(text="one"), _DataBlock(data=b"x"), _TextBlock(text="two")],
            state=_ResultState.ERROR,
        )

        async def next_handler(**_kwargs):
            yield original

        items = await _collect(self.middleware.on_acting(self.agent, {"tool_call": call}, next_handler))

        self.assertEqual([request.status for request in seen], [core.ToolResultStatus.ERROR] * 2)
        self.assertEqual([request.capabilities.recovery for request in seen], [core.RecoveryMethod()] * 2)
        self.assertEqual(
            items[0].content,
            [_TextBlock(text="one"), _DataBlock(data=b"x"), _TextBlock(text="two"), _TextBlock(text="hint")],
        )
        self.assertEqual(items[0].state, _ResultState.ERROR)
        self.assertEqual(len(original.content), 3)

    async def test_unchanged_response_is_returned_as_is(self) -> None:
        async def post_tool(request):
            return _post_response(request.content)

        self.sdk.post_tool = post_tool
        call = _Call(id="call-1", name="web_fetch", input="{}")
        original = _ToolResponse(content=[_TextBlock(text="same")])

        async def next_handler(**_kwargs):
            yield original

        items = await _collect(self.middleware.on_acting(self.agent, {"tool_call": call}, next_handler))
        self.assertIs(items[0], original)

    async def test_retrieve_tool_call_bypasses_post_tool(self) -> None:
        async def post_tool(_request):
            raise AssertionError("retrieve results must not be compressed")

        self.sdk.post_tool = post_tool
        call = _Call(id="call-1", name="tokenless_retrieve", input='{"hash_or_marker": "abc"}')
        response = _ToolResponse(content=[_TextBlock(text="restored")])

        async def next_handler(**kwargs):
            self.assertIs(kwargs["tool_call"], call)
            yield response

        items = await _collect(self.middleware.on_acting(self.agent, {"tool_call": call}, next_handler))
        self.assertIs(items[0], response)

    async def test_retrieve_tool_uses_session_state(self) -> None:
        seen = {}

        async def retrieve(request):
            seen["request"] = request
            return core.RetrieveResponse(hash="abc", payload="full payload")

        self.sdk.retrieve = retrieve
        _CURRENT_STATE[0] = _State(
            session_id="session-1",
            middle_context={
                "anolisa_tokenless": {
                    "visible_markers": ["<<tokenless:abc>>"],
                    "agent_id": "qwenpaw",
                    "data_dir": DATA_DIR,
                }
            },
        )

        chunk = await plugin.tokenless_retrieve("<<tokenless:abc>>")

        self.assertEqual(
            seen["request"],
            core.RetrieveRequest(
                "<<tokenless:abc>>",
                frozenset({"<<tokenless:abc>>"}),
                core.Attribution("qwenpaw", "session-1"),
            ),
        )
        self.assertEqual(
            chunk,
            _ToolChunk(content=[_TextBlock(text="full payload")], state=_ResultState.SUCCESS),
        )

    async def test_retrieve_tool_reports_errors_as_tool_errors(self) -> None:
        async def retrieve(_request):
            raise core.TokenlessError("marker not authorized")

        self.sdk.retrieve = retrieve
        _CURRENT_STATE[0] = _State(
            session_id="session-1",
            middle_context={
                "anolisa_tokenless": {"visible_markers": [], "agent_id": "qwenpaw", "data_dir": DATA_DIR}
            },
        )
        chunk = await plugin.tokenless_retrieve("zzz")
        self.assertEqual(chunk.state, _ResultState.ERROR)
        self.assertEqual(chunk.content, [_TextBlock(text="marker not authorized")])

        _CURRENT_STATE[0] = _State(session_id="session-2")
        chunk = await plugin.tokenless_retrieve("zzz")
        self.assertEqual(chunk.state, _ResultState.ERROR)

        _CURRENT_STATE[0] = _State(session_id="session-3", middle_context=None)
        chunk = await plugin.tokenless_retrieve("zzz")
        self.assertEqual(chunk.state, _ResultState.ERROR)

    async def test_on_model_call_initializes_none_middle_context(self) -> None:
        async def before_model(_request):
            return types.SimpleNamespace(visible_markers=frozenset({"m1"}), tools=[])

        self.sdk.before_model = before_model
        agent = _Agent(name="agent-1", state=_State(session_id="session-none", middle_context=None))

        async def next_handler(**kwargs):
            return kwargs

        result = await self.middleware.on_model_call(
            agent,
            {"tools": [], "messages": []},
            next_handler,
        )
        self.assertIsInstance(agent.state.middle_context, dict)
        self.assertEqual(agent.state.middle_context[plugin.STATE_KEY]["visible_markers"], ["m1"])
        self.assertEqual(len(result["tools"]), 1)

    def test_register_refuses_a_wheel_missing_post_tool_exit_code(self) -> None:
        @dataclass(frozen=True)
        class _PreExitCodePostToolRequest:
            result_kind: object
            tool_name: str
            content: str
            status: object
            content_origin: object
            output_optimization: object
            capabilities: object
            attribution: object
            command: str | None = None

        api = _FakeApi()
        with mock.patch.object(core, "PostToolRequest", _PreExitCodePostToolRequest):
            with self.assertLogs(plugin.logger, level="ERROR") as logs:
                plugin.plugin.register(api)
        self.assertIn("lacks PostToolRequest.exit_code", logs.output[0])
        self.assertEqual(api.middlewares, [])
        self.assertEqual(api.tools, [])

    async def test_shell_nonzero_exit_envelope_routes_as_error_with_exit_code_and_recovery(
        self,
    ) -> None:
        seen = []

        async def pre_tool(request):
            return core.PreToolResponse(
                arguments=request.arguments,
                action=core.PreToolAction.PASSTHROUGH,
                output_optimization=core.OutputOptimization.NONE,
            )

        async def post_tool(request):
            seen.append(request)
            if request.exit_code == 127:
                return _post_response(request.content)
            return _post_response("E1-summary")

        self.sdk.pre_tool = pre_tool
        self.sdk.post_tool = post_tool

        raw_fail = (
            "Command failed with exit code 1.\n"
            "[stdout]\n" + ("build line\n" * 20) + "[stderr]\nerror: failed"
        )
        call = _Call(
            id="call-fail-1",
            name="execute_shell_command",
            input='{"command": "make"}',
        )

        async def fail_handler(**_kwargs):
            yield _ToolResponse(content=[_TextBlock(text=raw_fail)])

        items = await _collect(
            self.middleware.on_acting(self.agent, {"tool_call": call}, fail_handler)
        )
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].status, core.ToolResultStatus.ERROR)
        self.assertEqual(seen[0].exit_code, 1)
        self.assertEqual(
            seen[0].capabilities.recovery,
            core.RecoveryMethod.tool("tokenless_retrieve"),
        )
        self.assertFalse(seen[0].content.startswith("Command failed with exit code"))
        self.assertEqual(
            items[0].content,
            [_TextBlock(text="Command failed with exit code 1.\nE1-summary")],
        )

        seen.clear()
        raw_127 = "Command failed with exit code 127.\n[stderr]\nsh: rg: not found"
        call_127 = _Call(
            id="call-fail-127",
            name="execute_shell_command",
            input='{"command": "rg foo"}',
        )

        async def handler_127(**_kwargs):
            yield _ToolResponse(content=[_TextBlock(text=raw_127)])

        items_127 = await _collect(
            self.middleware.on_acting(self.agent, {"tool_call": call_127}, handler_127)
        )
        self.assertEqual(seen[0].status, core.ToolResultStatus.ERROR)
        self.assertEqual(seen[0].exit_code, 127)
        self.assertEqual(
            items_127[0].content,
            [_TextBlock(text=raw_127)],
        )

    async def test_shell_exit_zero_framing_unwraps_primary_stream_and_reattaches_stderr(
        self,
    ) -> None:
        seen = []

        async def pre_tool(request):
            return core.PreToolResponse(
                arguments=request.arguments,
                action=core.PreToolAction.PASSTHROUGH,
                output_optimization=core.OutputOptimization.NONE,
            )

        async def post_tool(request):
            seen.append(request)
            return _post_response("COMPACT")

        self.sdk.pre_tool = pre_tool
        self.sdk.post_tool = post_tool

        dual_text = '{"rows": [' + ("1, " * 40) + "1]}\n[stderr]\nbenign warning"
        call = _Call(
            id="call-dual",
            name="execute_shell_command",
            input='{"command": "query"}',
        )

        async def dual_handler(**_kwargs):
            yield _ToolResponse(content=[_TextBlock(text=dual_text)])

        dual_items = await _collect(
            self.middleware.on_acting(self.agent, {"tool_call": call}, dual_handler)
        )
        self.assertEqual(seen[0].status, core.ToolResultStatus.SUCCESS)
        self.assertIsNone(seen[0].exit_code)
        self.assertNotIn("[stderr]", seen[0].content)
        self.assertEqual(
            dual_items[0].content,
            [_TextBlock(text="COMPACT\n[stderr]\nbenign warning")],
        )

        seen.clear()
        stderr_only = (
            "Command executed successfully (no output).\n[stderr]\n"
            + ("progress line\n" * 20)
        )

        async def stderr_handler(**_kwargs):
            yield _ToolResponse(content=[_TextBlock(text=stderr_only)])

        stderr_items = await _collect(
            self.middleware.on_acting(self.agent, {"tool_call": call}, stderr_handler)
        )
        self.assertEqual(seen[0].content, "progress line\n" * 20)
        self.assertEqual(
            stderr_items[0].content,
            [
                _TextBlock(
                    text="Command executed successfully (no output).\n[stderr]\nCOMPACT"
                )
            ],
        )

        # Empty or non-shrinking framed replacements keep original text intact.
        for bad_out in ("   ", "X" * len(dual_text)):
            self.sdk.post_tool = lambda _req, out=bad_out: _async_return(
                _post_response(out)
            )
            kept = await _collect(
                self.middleware.on_acting(
                    self.agent, {"tool_call": call}, dual_handler
                )
            )
            self.assertEqual(kept[0].content, [_TextBlock(text=dual_text)])

    async def test_non_shell_tools_do_not_parse_shell_framing(self) -> None:
        seen = []

        async def post_tool(request):
            seen.append(request)
            return _post_response(request.content)

        self.sdk.post_tool = post_tool
        framed = "Command failed with exit code 2.\n[stderr]\nnot a shell tool"
        call = _Call(id="call-web", name="web_fetch", input="{}")

        async def handler(**_kwargs):
            yield _ToolResponse(content=[_TextBlock(text=framed)])

        await _collect(
            self.middleware.on_acting(self.agent, {"tool_call": call}, handler)
        )
        self.assertEqual(seen[0].status, core.ToolResultStatus.SUCCESS)
        self.assertIsNone(seen[0].exit_code)
        self.assertEqual(seen[0].content, framed)

    async def test_shell_text_with_failure_prefix_without_stream_section_stays_success(
        self,
    ) -> None:
        seen = []

        async def pre_tool(request):
            return core.PreToolResponse(
                arguments=request.arguments,
                action=core.PreToolAction.PASSTHROUGH,
                output_optimization=core.OutputOptimization.NONE,
            )

        async def post_tool(request):
            seen.append(request)
            return _post_response(request.content)

        self.sdk.pre_tool = pre_tool
        self.sdk.post_tool = post_tool
        plain_output = "Command failed with exit code 1.\nordinary stdout line"
        call = _Call(
            id="call-echo-prefix",
            name="execute_shell_command",
            input='{"command": "echo ..."}',
        )

        async def handler(**_kwargs):
            yield _ToolResponse(content=[_TextBlock(text=plain_output)])

        await _collect(
            self.middleware.on_acting(self.agent, {"tool_call": call}, handler)
        )
        self.assertEqual(seen[0].status, core.ToolResultStatus.SUCCESS)
        self.assertIsNone(seen[0].exit_code)
        self.assertEqual(seen[0].content, plain_output)


class VisibleContextSerializationTest(unittest.TestCase):
    """_serialize_visible_context keeps healthy messages when one element fails."""

    def setUp(self) -> None:
        self.serialize = plugin._serialize_visible_context

    def test_normal_message_list_keeps_json_array(self) -> None:
        messages = [{"role": "user", "content": "hello"}]
        self.assertEqual(json.loads(self.serialize(messages)), messages)

    def test_cyclic_list_falls_back_to_repr(self) -> None:
        cyclic: list = []
        cyclic.append(cyclic)
        self.assertEqual(self.serialize(cyclic), "[[...]]")

    def test_deeply_nested_messages_fall_back_to_empty_string(self) -> None:
        nested: object = 0
        for _ in range(sys.getrecursionlimit() * 50):
            nested = [nested]
        self.assertEqual(self.serialize(nested), "")

    def test_mixed_list_keeps_markers_from_healthy_messages(self) -> None:
        marker = "0123456789abcdef01234567"
        nested: object = 0
        for _ in range(sys.getrecursionlimit() * 50):
            nested = [nested]
        messages = [{"role": "user", "content": f"recover {marker}"}, nested]
        serialized = self.serialize(messages)
        self.assertIn(marker, serialized)
        self.assertEqual(
            serialized.splitlines()[0], json.dumps(messages[0], ensure_ascii=False)
        )

    def test_raising_str_does_not_escape(self) -> None:
        class Boom:
            def __str__(self) -> str:
                raise RuntimeError("boom")

            def __repr__(self) -> str:
                raise RuntimeError("boom")

        self.assertEqual(self.serialize([Boom()]), "")


async def _async_return(value):
    return value


if __name__ == "__main__":
    unittest.main()
