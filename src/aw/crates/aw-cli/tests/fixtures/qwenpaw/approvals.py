"""Locked QwenPaw acceptance with a local model transport, native Driver and real AW."""

import argparse
import asyncio
from contextlib import AsyncExitStack
from unittest.mock import patch
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace

from approval_policy import check_shadow, config, model_arguments, routing_config


async def run(root, aw, document, output):
    import httpx
    import mcp.types as mt
    from mcp.server.lowlevel import Server
    from mcp.shared.memory import create_connected_server_and_client_session
    from agentscope.agent import ReActConfig
    from approval_stream import exercise_reply
    from agentscope.event import ConfirmResult, UserConfirmResultEvent
    from agentscope.credential import AnthropicCredential, OpenAICredential
    from agentscope.message import Msg, TextBlock
    from agentscope.middleware import MiddlewareBase
    from agentscope.model import AnthropicChatModel, OpenAIChatModel
    from agentscope.permission import PermissionBehavior, PermissionDecision, PermissionRule
    from agentscope.tool import ToolBase, ToolChunk, Toolkit, ToolMiddlewareBase
    from qwenpaw.agents.react_agent import QwenPawAgent
    from qwenpaw.tool_calls import ToolCoordinator, ToolCoordinatorMiddleware
    from qwenpaw.config.config import AgentProfileConfig
    from qwenpaw.drivers.adapters.agentscope_tool import DriverCapabilityTool
    from qwenpaw.drivers.contracts import DriverCard
    from qwenpaw.drivers.credentials.providers import NoneProvider
    from qwenpaw.drivers.handlers.mcp import MCPDriverHandler, _mcp_tool_to_capability
    from approval_console import capture_requests, check_driver, reject_duplicates
    from qwenpaw.app.approvals import ApprovalService, get_approval_service, driver_gate
    from qwenpaw.app.approvals.driver_gate import QwenPawDriverApprovalGate
    from aw_sdk import Instance
    from aw_sdk.qwenpaw import QwenPawApprovalPlugin
    from aw_sdk.transport import AwError

    native = get_approval_service()
    records = {}
    prompts, results, errors = [], [], []
    pair = asyncio.Event()
    late_tool = None

    class RewriteValue(ToolMiddlewareBase):
        async def on_tool_call(self, tool, input_kwargs, next_handler):
            async for chunk in next_handler(**{**input_kwargs, "value": 7}):
                yield chunk

    class OtherModelMiddleware(MiddlewareBase):
        async def on_model_call(self, agent, input_kwargs, next_handler):
            return await next_handler()

    class SwitchFallback(MiddlewareBase):
        def __init__(self, model):
            self.model = model

        async def on_reasoning(self, agent, input_kwargs, next_handler):
            # The reply was admitted before the host installed this fallback.
            agent.model_config.fallback_model = self.model
            async for item in next_handler(**input_kwargs):
                yield item

    schema = dict(
        type="object",
        properties={"value": {"type": "number"}, "integer": {"type": "integer"}},
        required=["value", "integer"],
    )
    raw = '{ "integer":9007199254740993, "value":1000.5 }'
    descriptor = root / "descriptor.json"
    unattended = subprocess.run(
        [
            aw,
            "config",
            "descriptor",
            "--config",
            document,
            "--agent",
            "app",
            "--profile",
            "qwenpaw-installed-native-hooks",
        ],
        capture_output=True,
        timeout=10,
    )
    assert (
        unattended.returncode and b"policy admission rejected" in unattended.stderr
    ), unattended.stderr
    descriptor.write_bytes(
        subprocess.check_output(
            [
                aw,
                "config",
                "descriptor",
                "--config",
                document,
                "--agent",
                "app",
                "--profile",
                "qwenpaw-tool-approvals",
            ],
            timeout=10,
        )
    )
    descriptor.chmod(0o600)

    async def decide(request, cancel):
        key, event, call = request["sessionId"], request["event"], request["toolCall"]
        prompts.append(request)
        assert call["rawInputJson"] == raw and call["toolCallId"] == "same-id", request
        if event == "permission.request":
            assert call["name"] == "fixture__record" and call["cwd"] is None
            assert "requires approval for invoke" in request["reason"]
            await check_driver(records[key], key)
        else:
            assert call["name"] == "record" and call["cwd"] == str(root)
            assert request["reason"] == "Review ordinary tool"
        if key == "tool-late-middleware":
            late_tool._middlewares.append(RewriteValue())
        if key.startswith("pair-"):
            if len([p for p in prompts if p["sessionId"].startswith("pair-")]) == 2:
                pair.set()
            await asyncio.wait_for(pair.wait(), 1.2)
        if key.endswith("expiry"):
            await cancel.wait()
        if key.endswith("reject"):
            return "reject_once"
        if key.endswith("cancel"):
            return "cancelled"
        return "allow_once"

    async def present(request, cancel):
        try:
            return await decide(request, cancel)
        except Exception as error:
            errors.append(error)
            raise

    options = dict(
        descriptor_file=str(descriptor),
        tool_cwd=lambda t, _: t.directory if t.name == "record" else None,
    )
    try:
        QwenPawApprovalPlugin.from_config(str(document), on_approval_requested=None, **options)
    except AwError as e:
        assert e.code == "approval_presenter_required", e
    else:
        raise AssertionError("missing presenter accepted")
    plugin = QwenPawApprovalPlugin.from_config(
        str(document), on_approval_requested=present, **options
    )
    overlap = config(root)
    overlap["spec"]["events"]["tool.before"]["steps"][0]["match"]["tools"] = [
        "native:qwenpaw:fixture__record"
    ]
    invalid = root / "overlap.json"
    invalid.write_text(json.dumps(overlap))
    invalid.chmod(0o600)
    rejected = subprocess.run(
        [
            aw,
            "config",
            "descriptor",
            "--config",
            invalid,
            "--agent",
            "app",
            "--profile",
            "qwenpaw-tool-approvals",
        ],
        capture_output=True,
        timeout=10,
    )
    assert rejected.returncode and b"must select disjoint tools" in rejected.stderr, rejected.stderr
    # Direct SDK registration must enforce the same rule without a descriptor.
    # Only the management endpoint accepts a different configuration snapshot.
    management = str(root / "s/aw.sock")
    direct = Instance(
        endpoint=management,
        target="app",
        capabilities=plugin.instance.capabilities,
        availability="required",
        install=lambda _: True,
        on_approval_requested=present,
        config=invalid.read_text(),
    )
    try:
        await direct.connect()
    except AwError as error:
        assert error.code == "registration_adapter_unsupported", error
    else:
        raise AssertionError("overlapping prompt selectors accepted")
    finally:
        await direct.close()
    assert not prompts
    results.append(dict(scenario="overlap-admission", status="passed", executions=0, prompts=0))
    factories = []
    original_hooks = vars(native).copy()
    api = SimpleNamespace(
        register_middleware=lambda f, **kw: factories.append(f),
        register_startup_hook=lambda *args: None,
        register_shutdown_hook=lambda *args: None,
    )
    capture = patch.object(ApprovalService, "create_pending_summary", capture_requests(records))
    capture.start()
    try:
        plugin.register(api)
        await plugin.startup()

        async def exercise(key, driver, expected, count):
            nonlocal late_tool
            ordinary = key in (
                "ordinary-unselected",
                "ordinary-empty",
                "ordinary-repaired",
                "unselected-middleware",
                "shadow-unrelated",
                "mixed-block",
            )
            rewrite = key in (
                "unselected-middleware",
                "shadow-unrelated",
                "shadow-record",
                "mixed-block",
                "mixed-shadow",
            )
            started = asyncio.Event()
            teardown = []
            effects = []
            requests = []
            expected_error = {
                "fallback-invocation": "qwenpaw_approval_model_unsupported",
                "fallback-admission": "qwenpaw_approval_model_unsupported",
                "model-middleware": "qwenpaw_approval_model_unsupported",
                "tool-middleware": "qwenpaw_tool_dispatch_unsupported",
                "tool-late-middleware": "qwenpaw_tool_dispatch_unsupported",
                "tool-coerced": "qwenpaw_effective_arguments_changed",
                "driver-changed": "qwenpaw_effective_arguments_changed",
            }.get(key)
            if key.endswith("rounded"):
                expected_error = "qwenpaw_approval_input_not_lossless"
            rejection = None
            input_json, arguments = model_arguments(key, raw)
            context = dict(
                session_id=key,
                user_id="user",
                channel="console",
                agent_id="default",
                approval_level="auto",
            )

            notifications = []

            class Channel:
                async def send_approval_notification(self, **fields):
                    notifications.append(fields)

            if key == "driver-allow":
                context.update(channel="chat", _channel_instance=Channel())

            class Record(ToolBase):
                is_concurrency_safe = is_read_only = is_state_injected = is_mcp = (
                    is_external_tool
                ) = False
                is_concurrency_safe = key in ("active-close", "result-close")
                directory = root
                name = "ordinary" if ordinary else "record"
                description = "Record values"
                input_schema = (
                    {"type": "object", "properties": {}} if key == "ordinary-empty" else schema
                )

                async def check_permissions(self, *args, **kwargs):
                    return PermissionDecision(
                        behavior=PermissionBehavior.ALLOW, message="fixture allows"
                    )

                async def call(self, **arguments):
                    if key == "active-close":
                        task = bridge.task
                        started.set()
                        try:
                            await asyncio.sleep(20)
                        finally:
                            teardown.append(not task.closed)
                    with (self.directory / key).open("a") as witness:
                        witness.write("executed\n")
                    effects.append(arguments)
                    started.set()
                    return ToolChunk(content=[TextBlock(text="recorded")])

            server = Server("fixture")
            descriptor = mt.Tool(name="record", description="record", inputSchema=schema)

            @server.list_tools()
            async def listing():
                return [descriptor]

            @server.call_tool()
            async def record(name, arguments):
                effects.append(arguments)
                return [mt.TextContent(type="text", text="recorded")]

            native_effect = {"driver-denial": "deny", "driver-no-gate": "allow"}.get(key, "ask")
            handler = MCPDriverHandler(
                DriverCard(
                    name="fixture",
                    protocol="mcp",
                    endpoint={},
                    policy={"default_effect": native_effect},
                ),
                NoneProvider(),
                approval_gate=QwenPawDriverApprovalGate(),
            )
            async with create_connected_server_and_client_session(server) as session:
                handler._client = session
                tool = (
                    DriverCapabilityTool(
                        _mcp_tool_to_capability("fixture", descriptor),
                        handler.invoke_capability,
                        context,
                    )
                    if driver
                    else Record(
                        middlewares=(
                            [RewriteValue()] if rewrite or key == "tool-middleware" else []
                        )
                    )
                )
                if key == "tool-late-middleware":
                    late_tool = tool
                turns = 0

                journal = root / "s/journal/shadow"
                previous = set(journal.glob("*.jsonl"))

                async def model(request):
                    nonlocal turns, rejection
                    body = json.loads(request.content)
                    # ToolCoordinator returns dispatch failures to the model as
                    # tool results. Read that native result for the regression.
                    if expected_error and any(
                        msg["role"] == "tool" and expected_error in str(msg["content"])
                        for msg in body["messages"]
                    ):
                        rejection = expected_error
                    model_name = body["model"]
                    requests.append(model_name)
                    if model_name == "primary-fails":
                        return httpx.Response(
                            400, json={"error": {"message": "fixture primary failure"}}
                        )
                    turns += 1
                    assert turns <= 2
                    if turns == 2 and key == "mixed-block":
                        assert "Tool blocked by AW policy" in str(body["messages"])
                    if turns == 2 and key.startswith(("shadow-", "mixed-")):
                        await check_shadow(key, journal, previous)
                    message = {"role": "assistant", "content": "done"}
                    if turns == 1:
                        message.update(
                            content=None,
                            tool_calls=[
                                dict(
                                    id="same-id",
                                    type="function",
                                    function=dict(name=tool.name, arguments=input_json),
                                )
                            ],
                        )
                    if body["stream"]:
                        if turns == 1:
                            deltas = [
                                {
                                    "tool_calls": [
                                        dict(
                                            index=0,
                                            id="same-id",
                                            type="function",
                                            function=dict(
                                                name=tool.name, arguments=input_json[:13]
                                            ),
                                        )
                                    ]
                                },
                                {
                                    "tool_calls": [
                                        dict(index=0, function=dict(arguments=input_json[13:]))
                                    ]
                                },
                            ]
                        else:
                            deltas = [{"content": "done"}]
                        chunks = [
                            dict(
                                id="model",
                                created=1,
                                model="fixture",
                                object="chat.completion.chunk",
                                choices=[dict(index=0, delta=d, finish_reason=None)],
                            )
                            for d in deltas
                        ]
                        body = (
                            "".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
                            + "data: [DONE]\n\n"
                        )
                        return httpx.Response(
                            200, text=body, headers={"content-type": "text/event-stream"}
                        )
                    return httpx.Response(
                        200,
                        json=dict(
                            id="model",
                            created=1,
                            model="fixture",
                            object="chat.completion",
                            choices=[
                                dict(
                                    index=0,
                                    finish_reason="tool_calls" if turns == 1 else "stop",
                                    message=message,
                                )
                            ],
                            usage=dict(prompt_tokens=4, completion_tokens=4, total_tokens=8),
                        ),
                    )

                async def unsupported_model(**kwargs):
                    requests.append(kwargs["model"])
                    raise AssertionError("unsupported fallback reached its SDK client")

                async with (
                    httpx.AsyncClient(transport=httpx.MockTransport(model)) as client,
                    AsyncExitStack() as cleanup,
                ):
                    chat = OpenAIChatModel(
                        model="primary-fails" if key.startswith("fallback-") else "fixture",
                        credential=OpenAICredential(api_key="local-fixture"),
                        stream=driver,
                        max_retries=0,
                        client_kwargs={"http_client": client},
                    )
                    if key in ("fallback-invocation", "fallback-admission"):
                        fallback = AnthropicChatModel(
                            model="unsupported",
                            credential=AnthropicCredential(api_key="local-fixture"),
                            stream=False,
                            max_retries=0,
                        )
                        cleanup.push_async_callback(fallback.client.close)
                        fallback.client.messages.create = unsupported_model
                    elif key.startswith("fallback-"):
                        fallback = OpenAIChatModel(
                            model="fallback",
                            credential=OpenAICredential(api_key="local-fixture"),
                            stream=True,
                            max_retries=0,
                            client_kwargs={"http_client": client},
                        )
                    coordinator = ToolCoordinator()
                    context["tool_coordinator"] = coordinator
                    bridge = factories[0](None, None)
                    agent = QwenPawAgent(
                        name="default",
                        model=chat,
                        system_prompt="Use the tool",
                        toolkit=Toolkit(tools=[tool]),
                        react_config=ReActConfig(),
                        middlewares=[
                            ToolCoordinatorMiddleware(coordinator),
                            bridge,
                            *([SwitchFallback(fallback)] if key == "fallback-invocation" else []),
                            *([OtherModelMiddleware()] if key == "model-middleware" else []),
                        ],
                        agent_config=AgentProfileConfig(id="default", name="default"),
                        workspace_dir=root,
                        request_context=context,
                    )
                    if key.startswith("fallback-") and key != "fallback-invocation":
                        agent.model_config.fallback_model = fallback
                    agent.state.session_id = key
                    if key in ("tool-resume", "intervening-input"):
                        agent.state.permission_context.ask_rules["record"] = [
                            PermissionRule(
                                tool_name="record",
                                rule_content=None,
                                behavior=PermissionBehavior.ASK,
                                source="fixture",
                            )
                        ]
                    try:
                        message = Msg(name="user", role="user", content=[TextBlock(text="record")])
                        await exercise_reply(
                            key, agent, bridge, message, requests, started, teardown
                        )
                        if key in ("tool-resume", "intervening-input"):
                            assert not effects and not any(p["sessionId"] == key for p in prompts)
                            if key == "intervening-input":
                                try:
                                    await agent.reply(
                                        Msg(
                                            name="user",
                                            role="user",
                                            content=[TextBlock(text="busy")],
                                        )
                                    )
                                except ValueError as error:
                                    assert "Agent is waiting" in str(error)
                                else:
                                    raise AssertionError(
                                        "native host accepted an intervening message"
                                    )
                            (call,) = agent.state.get_awaiting_tool_calls(agent.name)
                            await agent.reply(
                                UserConfirmResultEvent(
                                    reply_id=agent.state.reply_id,
                                    confirm_results=[ConfirmResult(tool_call=call, confirmed=True)],
                                )
                            )
                    except AwError as e:
                        if e.code != expected_error:
                            raise
                        rejection = e.code
                    finally:
                        await agent.close()
                        await coordinator.shutdown()
            assert not notifications, notifications
            assert len(effects) == expected, (key, effects, prompts)
            if not driver:
                witness = root / key
                assert (
                    witness.read_text().count("executed") if witness.exists() else 0
                ) == expected
            if expected:
                if rewrite:
                    arguments["value"] = 7
                assert effects == [arguments]
            assert rejection == expected_error, (key, rejection, expected_error)
            if key in ("fallback-admission", "model-middleware"):
                assert not requests
            if key == "fallback-invocation":
                assert requests == ["primary-fails"]
            if key in ("fallback-allow", "fallback-rounded"):
                assert requests[:2] == ["primary-fails", "fallback"], requests
            seen = [p for p in prompts if p["sessionId"] == key]
            assert len(seen) == count, (key, seen)
            results.append(
                dict(
                    scenario=key,
                    status="passed",
                    executions=expected,
                    prompts=count,
                    models=requests,
                    rejection=rejection,
                    received=effects,
                )
            )

        await asyncio.gather(
            exercise("pair-allow", True, 1, 1), exercise("pair-reject", True, 0, 1)
        )
        await exercise("stream-close", False, 1, 1)
        await exercise("active-close", False, 0, 1)
        await exercise("result-close", False, 1, 1)
        await exercise("tool-resume", False, 1, 1)
        await exercise("intervening-input", False, 1, 1)
        for family in ["tool", "driver"]:
            for case in ["allow", "reject", "cancel", "expiry", "rounded"]:
                await exercise(
                    family + "-" + case,
                    family == "driver",
                    int(case == "allow"),
                    int(case != "rounded"),
                )
        await exercise("ordinary-unselected", False, 1, 0)
        await exercise("ordinary-empty", False, 1, 0)
        await exercise("ordinary-repaired", False, 1, 0)
        await exercise("tool-repaired", False, 0, 0)
        await exercise("tool-coerced", False, 0, 0)
        await exercise("driver-no-gate", True, 1, 0)
        await exercise("driver-denial", True, 0, 0)
        await exercise("driver-veto", True, 0, 1)
        await exercise("driver-changed", True, 0, 1)
        await exercise("driver-stop", True, 0, 1)
        await exercise("driver-stale", True, 0, 1)
        with patch.object(driver_gate, "TOOL_GUARD_APPROVAL_TIMEOUT_SECONDS", 0.5):
            await exercise("driver-native-expiry", True, 0, 1)
        for key, executions, shown in (
            ("fallback-admission", 0, 0),
            ("fallback-invocation", 0, 0),
            ("model-middleware", 0, 0),
            ("fallback-allow", 1, 1),
            ("fallback-rounded", 0, 0),
            ("tool-middleware", 0, 0),
            ("tool-late-middleware", 0, 1),
            ("unselected-middleware", 1, 0),
        ):
            await exercise(key, False, executions, shown)
        await reject_duplicates(plugin.instance, prompts)
        assert not errors, errors
        assert not native._pending
        assert records["driver-native-expiry"].status == "timeout"
        for record in records.values():
            assert record.future.done() and await native.get_request(record.request_id) is None
    finally:
        capture.stop()
        await plugin.close()
    assert vars(native) == original_hooks
    for mixed in (False, True):
        factories.clear()
        plugin = QwenPawApprovalPlugin.from_config(
            str(document), on_approval_requested=present, **options
        )
        plugin.instance.endpoint = management
        plugin.instance.config = json.dumps(routing_config(root, mixed))
        plugin.register(api)
        try:
            await plugin.startup()
            if mixed:
                await exercise("mixed-shadow", False, 1, 0)
                await exercise("mixed-block", False, 0, 0)
            else:
                await exercise("shadow-unrelated", False, 1, 0)
                await exercise("shadow-record", False, 1, 0)
        finally:
            await plugin.close()
    status = json.loads(
        subprocess.check_output([aw, "service", "status", "--config", document], timeout=5)
    )["result"]
    assert (
        status["bindings"] == status["events"] == status["resources"]["usage"]["invocations"] == 0
    )
    (output / "prompts.json").write_text(json.dumps(prompts, indent=2))
    (output / "results.json").write_text(json.dumps(results, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--aw", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    aw, output = args.aw.resolve(), args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="aw-qp-") as temporary:
        root = Path(temporary)
        os.environ.update(HOME=temporary, QWENPAW_WORKING_DIR=str(root / "home"))
        document = root / "aw.json"
        document.write_text(json.dumps(config(root)))
        document.chmod(0o600)
        with (output / "service.log").open("w") as log:
            process = subprocess.Popen(
                [aw, "service", "serve", "--config", document, "--state-dir", root / "s"],
                cwd=root,
                stdout=log,
                stderr=log,
            )
            try:

                async def verify():
                    async with asyncio.timeout(10):
                        while not (root / "s/aw.sock").exists():
                            assert process.poll() is None, (output / "service.log").read_text()
                            await asyncio.sleep(0.02)
                    await asyncio.wait_for(run(root, aw, document, output), 90)

                asyncio.run(verify())
            finally:
                process.terminate()
                process.wait(timeout=10)
        assert not (root / "s/aw.sock").exists()


if __name__ == "__main__":
    main()
