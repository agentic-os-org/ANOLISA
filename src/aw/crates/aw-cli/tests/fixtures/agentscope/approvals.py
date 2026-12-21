"""AgentScope 2.0.6 with a deterministic model, native permissions and a real Service."""

import argparse
import asyncio
import json
from contextlib import asynccontextmanager, suppress
from pathlib import Path
import subprocess
import sys
import tempfile
import time

if sys.argv[1:2] == ["--provider"]:
    req = json.load(sys.stdin)
    response = {
        "api_version": "aw-provider/v1alpha2",
        "request_id": req["request_id"],
        "status": "ok",
    }
    if req["method"] == "describe":
        delay = Path(sys.argv[2])
        if delay.exists():
            seconds = float(delay.read_text())
            delay.unlink()
            time.sleep(seconds)
        response["operations"] = [
            {"name": "confirm", "events": ["tool.before"], "effects": ["ask"]}
        ]
    elif req["method"] != "validate_config":
        response.update(
            input_digest=req["input_digest"],
            effects=[
                {"type": "ask", "text": "Review dispatch", "reason_code": "review"}
            ],
        )
    print(json.dumps(response))
    sys.exit()

from anthropic import DefaultAsyncHttpxClient as AnthropicHttpClient
from openai import DefaultAsyncHttpxClient as OpenAIHttpClient
from aiohttp import web
from aiohttp.test_utils import TestServer
from agentscope.event import (
    ConfirmResult,
    ReplyStartEvent,
    RequireUserConfirmEvent,
    ToolResultStartEvent,
    UserConfirmResultEvent,
)
from agentscope.agent import InjectionConfig, ModelConfig
from agentscope.credential import AnthropicCredential, OpenAICredential
from agentscope.message import TextBlock, UserMsg
from agentscope.model import AnthropicChatModel, OpenAIChatModel
from agentscope.middleware import MiddlewareBase
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.skill import SkillLoaderBase
from agentscope.state import AgentState
from agentscope.tool import ToolBase, ToolChunk, Toolkit
from aw_sdk_agentscope import approval_agent
from aw_sdk.transport import AwError, rpc


@asynccontextmanager
async def local_model(calls, requests):
    """Send actual Chat Completions HTTP responses with the original argument strings."""

    async def complete(request):
        body = await request.json()
        requests.append(body["model"])
        assert body["stream"] is False
        tool_turn = body["messages"][-1]["role"] == "user" and calls
        message = {"role": "assistant", "content": "done"}
        if tool_turn:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": key,
                        "type": "function",
                        "function": {"name": name, "arguments": raw},
                    }
                    for key, name, raw in calls
                ],
            }
        return web.json_response(
            {
                "id": "local",
                "object": "chat.completion",
                "created": 0,
                "model": "offline",
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": "tool_calls" if tool_turn else "stop",
                    }
                ],
            }
        )

    app = web.Application()
    app.router.add_post("/v1/chat/completions", complete)
    async with TestServer(app) as server:
        model = OpenAIChatModel(
            OpenAICredential(api_key="fixture", base_url=str(server.make_url("/v1"))),
            model="offline",
            stream=False,
            max_retries=0,
            client_kwargs={"http_client": OpenAIHttpClient(trust_env=False)},
        )
        try:
            yield model
        finally:
            await model.client.close()


class Local(ToolBase):
    description = "Record the native arguments"
    is_concurrency_safe = True
    is_read_only = False
    input_schema = {"type": "object", "properties": {}}

    def __init__(self, name, executions, directory):
        super().__init__()
        self.name = name
        self.executions = executions
        self.directory = directory

    async def check_permissions(self, tool_input, context):
        behavior = {
            "native": PermissionBehavior.ASK,
            "application": PermissionBehavior.ASK,
            "veto": PermissionBehavior.DENY,
        }.get(self.name, PermissionBehavior.ALLOW)
        return PermissionDecision(
            behavior=behavior, message="Local tool permission", bypass_immune=True
        )

    async def call(self, **arguments):
        if self.directory is not None:
            with (Path(self.directory) / "calls.jsonl").open("a") as stream:
                stream.write(json.dumps(arguments) + "\n")
        self.executions.append((self.name, arguments, self.directory))
        return ToolChunk(content=[TextBlock(text="recorded")])


class LiveInventory(SkillLoaderBase):
    async def list_skills(self):
        await asyncio.sleep(0)
        return []


class VetoResume(MiddlewareBase):
    async def on_check_permission(self, agent, input_kwargs, next_handler):
        decision = await next_handler()
        if input_kwargs["tool_call"].state == "allowed":
            return PermissionDecision(
                behavior=PermissionBehavior.DENY, message="Native veto on resume"
            )
        return decision


def configuration(root):
    return {
        "apiVersion": "aw/v1alpha1",
        "kind": "AWConfiguration",
        "metadata": {"name": "approvals"},
        "spec": {
            "daemon": {
                "state_dir": str(root / "state"),
                "endpoint": "auto",
                "startup": "on_demand",
            },
            "agents": {
                "app": {"adapter": "agentscope", "argv": [sys.executable, __file__]}
            },
            "execution": {"guarantee": "native_hook", "default_event_budget_ms": 4000},
            "audit": {"enabled": True, "payload": "metadata_only"},
            "providers": {
                "policy": {
                    "protocol": "aw-provider/v1alpha2",
                    "transport": {
                        "type": "stdio",
                        "location": "agent",
                        "argv": [
                            sys.executable,
                            __file__,
                            "--provider",
                            str(root / "describe-delay"),
                        ],
                    },
                    "timeout_ms": 2000,
                    "max_output_bytes": 65536,
                    "config": {},
                }
            },
            "events": {
                "tool.before": {
                    "enabled": True,
                    "required": True,
                    "match": {
                        "tools": ["native:agentscope:policy", "native:agentscope:veto"]
                    },
                    "approval_timeout_ms": 900,
                    "steps": [
                        {
                            "id": "confirm",
                            "provider": "policy",
                            "operation": "confirm",
                            "effects": ["ask"],
                            "on_error": "block",
                        }
                    ],
                },
                "permission.request": {
                    "enabled": True,
                    "required": True,
                    "match": {"tools": ["native:agentscope:native"]},
                    "approval_timeout_ms": 900,
                    "steps": [],
                },
            },
        },
    }


async def scenario(root, session, tool, samples, actions, *, veto_resume=False, unknown_cwd=False):
    prompts, executed, requests = [], [], []
    directory = None
    if tool != "native":
        workdir = root / session
        workdir.mkdir()
        directory = str(workdir)
    duplicate_errors = []
    parked = []
    started = asyncio.Event()
    draining, release = asyncio.Event(), asyncio.Event()
    teardown = []
    blocking = session in ("active-close", "cancel-close")

    class Blocking(Local):
        async def call(self, **arguments):
            task = agent._reply_middlewares[0].task
            started.set()
            try:
                await asyncio.sleep(20)
                return await super().call(**arguments)
            finally:
                draining.set()
                await release.wait()
                teardown.append(not task.closed)

    local = (Blocking if blocking else Local)(tool, executed, directory)

    async def present(request, cancelled):
        prompts.append(request)
        if session == "batch":
            parked.append(
                {
                    call.id
                    for call in agent.state.get_awaiting_tool_calls(agent.name)
                    if call.state == "asking"
                }
            )
        action = actions[request["toolCall"]["toolCallId"]]
        if action == "expire":
            await cancelled.wait()
            return "reject_once"
        if action == "change-cwd":
            local.directory = str(root / "changed")
            return "allow_once"
        if session == "batch" and request["toolCall"]["toolCallId"] == "same":
            instance = agent._reply_middlewares[0].instance
            connection = instance.connection

            async def reply(decision):
                return await rpc(
                    instance.endpoint,
                    connection["identity"],
                    {
                        "method": "approval_reply",
                        "instance_id": connection["handle"]["binding"]["instance_id"],
                        "response": {
                            "version": "aw-approval/v1alpha1",
                            "requestId": request["requestId"],
                            "decision": decision,
                        },
                    },
                    1000,
                )

            assert (await reply(action))["result"]["accepted"] is True
            try:
                await reply("allow_once")
            except AwError as error:
                duplicate_errors.append(error.code)
        return action

    tools = [local]
    calls = [(key, tool, raw) for key, raw in samples]
    application = session in ("application-resume", "stream-resume", "mixed-resume")
    if application or session == "cancel-close":
        first = Local("application", executed, None)
        first.is_concurrency_safe = session in ("mixed-resume", "cancel-close")
        tools.insert(0, first)
        calls.insert(0, ("first", "application", "{}"))
    options = dict(
        name="fixture",
        system_prompt="call tools",
        state=AgentState(session_id=session),
        injection_config=InjectionConfig(inject_runtime_state=False),
        toolkit=Toolkit(
            tools=tools,
            skills_or_loaders=[LiveInventory()] if session == "live-inventory" else [],
        ),
        config_file=str(root / "aw.json"),
        middlewares=[VetoResume()] if veto_resume else [],
        descriptor_file=str(root / "descriptor.json"),
        tool_cwd=lambda tool: "relative" if unknown_cwd else tool.directory,
    )
    async with (
        local_model(calls, requests) as model,
        approval_agent(on_approval_requested=present, model=model, **options) as agent,
    ):
        if blocking:
            stream = agent.reply_stream(UserMsg("user", "run"))
            async for event in stream:
                if isinstance(event, ToolResultStartEvent):
                    break
            await asyncio.wait_for(started.wait(), 4)
            task = agent._reply_middlewares[0].task
            if session == "cancel-close":
                assert agent.state.has_awaiting_tool_calls(agent.name)
            closing = asyncio.create_task(stream.aclose())
            await asyncio.wait_for(draining.wait(), 4)
            if session == "cancel-close":
                closing.cancel()
                await asyncio.sleep(0)
            assert not task.closed and not closing.done()
            release.set()
            with suppress(asyncio.CancelledError):
                await closing
            assert closing.cancelled() == (session == "cancel-close")
            assert teardown == [True] and task.closed
            assert len(requests) == 1, requests
        elif session in ("stream-resume", "mixed-resume"):
            for stop in (ReplyStartEvent, RequireUserConfirmEvent):
                stream = agent.reply_stream(UserMsg("user", "run"))
                async for event in stream:
                    if isinstance(event, stop):
                        break
                else:
                    raise AssertionError(stop)
                task = agent._reply_middlewares[0].task
                await stream.aclose()
                assert task.closed, stop
                assert len(requests) == (0 if stop is ReplyStartEvent else 1), requests
        else:
            await agent.reply(UserMsg("user", "run"))
        if application:
            assert not prompts and not executed
            pending = agent.state.get_awaiting_tool_calls(agent.name)
            assert {c.id for c in pending} == (
                {"first", "later"} if session == "mixed-resume" else {"first"}
            )
            first = next(c for c in pending if c.id == "first")
            await agent.reply(
                UserConfirmResultEvent(
                    reply_id=agent.state.reply_id,
                    confirm_results=[ConfirmResult(tool_call=first, confirmed=True)],
                )
            )
            assert len(requests) == 2, requests
        native_calls = [
            (block.id, block.name, block.input)
            for message in agent.state.context
            for block in message.get_content_blocks("tool_call")
        ]
        assert native_calls == calls, (session, native_calls, calls)
        for request in prompts:
            assert request["sessionId"] == session and request["event"] == (
                "permission.request" if tool == "native" else "tool.before"
            ), request
            call = request["toolCall"]
            assert (
                call["cwd"] == directory
                and call["rawInputJson"] == dict(samples)[call["toolCallId"]]
            ), call
    if session == "batch":
        assert {"same", "sibling"} in parked, parked
        assert duplicate_errors in (
            ["approval_closed"],
            ["approval_unknown"],
        ), duplicate_errors
    assert sorted(p["toolCall"]["toolCallId"] for p in prompts) == sorted(actions), (
        session,
        prompts,
    )
    expected = [
        json.loads(value)
        for key, value in samples
        if actions.get(key) == "allow_once" and not veto_resume and not blocking
    ]
    prior = [("application", {}, None)] if application else []
    assert executed == prior + [(tool, value, directory) for value in expected], (
        session,
        executed,
        expected,
    )
    if directory:
        record = Path(directory) / "calls.jsonl"
        writes = (
            [json.loads(line) for line in record.read_text().splitlines()]
            if record.exists()
            else []
        )
        assert writes == expected, (session, writes)
    row = {"session": session, "prompts": len(prompts), "executions": len(executed)}
    if session in ("nativerounded", "policyrounded"):
        row["http_arguments"] = calls[0][2]
        row["tool_call_input"] = native_calls[0][2]
    return row


async def exercise(root):
    exact = '{"数":9007199254740993,"max":18446744073709551615,"min":-9223372036854775808,"fraction":1000.5,"label":"工具"}'
    (root / "changed").mkdir()
    rounded = '{"fraction":1.0000000000000001}'
    options = dict(
        config_file=str(root / "aw.json"),
        descriptor_file=str(root / "descriptor.json"),
        tool_cwd=lambda _: None,
        toolkit=Toolkit(),
        name="admission",
        system_prompt="fixture",
    )

    async def unexpected_prompt(*args):
        raise AssertionError("admission presented a request")

    async def reject(model, expected, **kwargs):
        try:
            async with approval_agent(model=model, **options, **kwargs):
                raise AssertionError("factory admitted an unsupported configuration")
        except AwError as error:
            assert error.code == expected, error

    admissions = []
    async with local_model([], []) as model:
        # Exercise registration on both sides of the 2 s Provider deadline.
        delay = root / "describe-delay"
        delay.write_text("1.15")
        async with approval_agent(
            model=model, on_approval_requested=unexpected_prompt, **options
        ):
            assert not delay.exists()
        delay.write_text("2.6")
        await reject(model, "preparation_failed", on_approval_requested=unexpected_prompt)
        assert not delay.exists()
        await reject(model, "approval_presenter_required", on_approval_requested=None)
        anthropic = AnthropicChatModel(
            AnthropicCredential(api_key="fixture"),
            model="local",
            stream=False,
            client_kwargs={"http_client": AnthropicHttpClient(trust_env=False)},
        )

        async def unsupported(label, primary, config=None):
            await reject(
                primary,
                "agentscope_approval_model_unsupported",
                model_config=config,
                on_approval_requested=unexpected_prompt,
            )
            admissions.append({"session": label, "prompts": 0, "executions": 0})

        try:
            await unsupported("anthropic-nonstream", anthropic)
            await unsupported(
                "anthropic-fallback", model, ModelConfig(fallback_model=anthropic)
            )
            model.stream = True
            await unsupported("openai-stream", model)
        finally:
            await anthropic.client.close()
    rows = await asyncio.gather(
        scenario(
            root,
            "batch",
            "native",
            [("same", '{"different":true}'), ("sibling", exact)],
            {"same": "reject_once", "sibling": "allow_once"},
        ),
        scenario(root, "parallel", "policy", [("same", exact)], {"same": "allow_once"}),
    )
    for close in ("active-close", "cancel-close"):
        rows.append(
            await scenario(root, close, "policy", [("slow", exact)], {"slow": "allow_once"})
        )
    for session in ("application-resume", "stream-resume", "mixed-resume"):
        rows.append(
            await scenario(root, session, "native", [("later", exact)], {"later": "allow_once"})
        )
    for tool in ("native", "policy"):
        for decision in ("reject_once", "cancelled", "expire"):
            rows.append(
                await scenario(
                    root, tool + decision, tool, [("call", exact)], {"call": decision}
                )
            )
        rows.append(
            await scenario(root, tool + "rounded", tool, [("call", rounded)], {})
        )
        rows.append(
            await scenario(
                root,
                tool + "overflow",
                tool,
                [("call", '{"n":18446744073709551616}')],
                {},
            )
        )
        rows.append(
            await scenario(
                root, tool + "cwd", tool, [("call", exact)], {"call": "change-cwd"}
            )
        )
        rows.append(
            await scenario(
                root, tool + "unknown", tool, [("call", exact)], {}, unknown_cwd=True
            )
        )
    rows.append(
        await scenario(
            root,
            "resume-veto",
            "native",
            [("veto", exact)],
            {"veto": "allow_once"},
            veto_resume=True,
        )
    )
    rows.append(await scenario(root, "native-veto", "veto", [("veto", exact)], {}))
    rows.append(await scenario(root, "live-inventory", "policy", [("call", exact)], {}))
    assert not (root / "changed/calls.jsonl").exists()
    return rows + admissions


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--aw", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="aw-as-") as tmp:
        root = Path(tmp)
        config = root / "aw.json"
        config.write_text(json.dumps(configuration(root)))
        config.chmod(0o600)

        def command(*argv):
            return subprocess.check_output(
                [args.aw.resolve(), *argv, "--config", config], timeout=20
            )

        descriptor = root / "descriptor.json"
        descriptor.write_bytes(
            command(
                "config",
                "descriptor",
                "--agent",
                "app",
                "--profile",
                "agentscope-factory-approvals",
            )
        )
        descriptor.chmod(0o600)
        with (
            (args.output / "service.log").open("w") as log,
            subprocess.Popen(
                [
                    args.aw.resolve(),
                    "service",
                    "serve",
                    "--config",
                    config,
                    "--state-dir",
                    root / "state",
                ],
                stdout=log,
                stderr=log,
            ) as child,
        ):
            try:
                deadline = time.monotonic() + 5
                while not (root / "state/aw.sock").exists():
                    assert (
                        child.poll() is None and time.monotonic() < deadline
                    ), "service startup"
                    time.sleep(0.02)
                unattended = subprocess.run(
                    [args.aw.resolve(), "run", "--config", config, "--agent", "app"],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                assert (
                    unattended.returncode
                    and "Adapter evidence lacks" in unattended.stderr
                ), unattended
                rows = asyncio.run(asyncio.wait_for(exercise(root), 60))
                status = json.loads(command("service", "status"))["result"]
                assert (
                    status["bindings"]
                    == status["events"]
                    == status["resources"]["usage"]["invocations"]
                    == 0
                ), status
                result = {
                    "scenarios": rows,
                    "prompts": sum(row["prompts"] for row in rows),
                    "executions": sum(row["executions"] for row in rows),
                    "bindings": status["bindings"],
                }
                (args.output / "result.json").write_text(
                    json.dumps(result, indent=2) + "\n"
                )
            finally:
                if child.poll() is None:
                    try:
                        command("service", "stop")
                        child.wait(5)
                    finally:
                        if child.poll() is None:
                            child.kill()


if __name__ == "__main__":
    main()
