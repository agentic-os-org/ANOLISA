"""Check final AgentScope request bytes and delivery against a real AW Service."""

import argparse
import asyncio
from collections import Counter
from copy import copy
from importlib.metadata import version
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sec_core"))
from runtime import Processes, await_condition, checked, save
from model_loopback import ModelLoopback

EVENT = "model.before_request"


def provider(root):
    request = json.load(sys.stdin)
    reply = {"api_version": request["api_version"], "request_id": request["request_id"], "status": "ok"}
    if request["method"] == "describe":
        reply["operations"] = [
            {"name": op, "events": [EVENT], "effects": ["observe", "block"]}
            for op in ["check", "record"]
        ]
        reply["operations"].append({
            "name": "shadow", "events": [EVENT, "input.submit"], "effects": ["observe"],
        })
    if request["method"] == "invoke":
        event = request["event"]
        if request["operation"] == "shadow":
            if event["session_id"] == "slow-shadow":
                time.sleep(1.4)
            with (root / "invocations.jsonl").open("a") as log:
                print(json.dumps({"event": event["name"], "request_id": request["request_id"],
                                  "status": reply["status"]}), file=log)
            reply.update(input_digest=request["input_digest"], effects=[])
            print(json.dumps(reply))
            return
        assert event["name"] == EVENT and event["agent"]["adapter"] == "agentscope"
        assert event["native"] == {} and "tool" not in event and event["turn_id"]
        info = event["model_request"]
        assert set(info) == {"model", "api", "body_sha256", "request_id", "attempt"}
        assert info["api"] == "chat-completions"
        with (root / (request["operation"] + ".jsonl")).open("a") as log:
            print(json.dumps(dict(info, session=event["session_id"])), file=log)
        if info["model"] == "cancel" and not (root / "waiting").exists():
            (root / "waiting").touch()
            time.sleep(15)
        if info["model"] == "fault":
            reply.update(status="error", error_code="model.failure")
        else:
            block = {"type": "block", "reason_code": "policy_denied"}
            reply.update(input_digest=request["input_digest"],
                         effects=[block] if info["model"] == "denied" or event["session_id"] == "pair-deny" else [])
    print(json.dumps(reply))


async def worker(root):
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from agentscope.agent import InjectionConfig, ModelConfig
    from agentscope.credential import OpenAICredential
    from agentscope.message import TextBlock, UserMsg
    from agentscope.permission import PermissionBehavior, PermissionDecision
    from agentscope.tool import ToolBase, ToolChunk, Toolkit
    from agentscope.model import OpenAIChatModel
    from agentscope.state import AgentState
    from aw_agentscope import AwBridge
    from aw_scope_ledger import CallbackFailure
    from aw_submission import ModelRequestDenied

    bridge = AwBridge()
    loopback = ModelLoopback()
    received = loopback.received
    caller = None
    responses = []

    class Probe(ToolBase):
        name = "probe_tool"
        description = "Return a fixed result"
        is_read_only = is_concurrency_safe = True
        input_schema = {"type": "object", "properties": {}}

        async def check_permissions(self, tool_input, context):
            return PermissionDecision(behavior=PermissionBehavior.ALLOW, message="fixture")

        async def call(self):
            return ToolChunk(content=[TextBlock(text="tool-delivered")])

    async def infer(request):
        data = await loopback.record(request)
        name = data["model"]
        if name == "retry" and sum(r["model"] == name for r in received) <= 2:
            return web.json_response({"error": {"message": "retry"}}, status=500)
        if name == "primary":
            return web.json_response({"error": {"message": "try fallback"}}, status=400)
        response = {"model": name, "id": "chatcmpl-wire", "created": 1}
        message = {"role": "assistant", "content": "done"}
        choice = {"index": 0, "finish_reason": "stop"}
        if name == "tool":
            last = data["messages"][-1]
            if last["role"] == "user":
                choice["finish_reason"] = "tool_calls"
                message.update(content=None, tool_calls=[{
                    "id": "one", "type": "function",
                    "function": {"name": "probe_tool", "arguments": "{}"},
                }])
            else:
                assert last["role"] == "tool" and "tool-delivered" in str(last)
        if data["stream"]:
            response.update(object="chat.completion.chunk", choices=[dict(choice, delta=message)])
            return web.Response(content_type="text/event-stream",
                                text="data: " + json.dumps(response) + "\n\ndata: [DONE]\n\n")
        response.update(object="chat.completion", choices=[dict(choice, message=message)])
        if caller is not None:
            responses.append(time.monotonic())
            caller.reschedule(asyncio.get_running_loop().time() + 0.8)
        return web.json_response(response)

    fallback_requests = []

    async def fallback(request):
        fallback_requests.append(request.path)
        return web.Response(status=400)

    app = web.Application()
    app.router.add_post("/fallback/chat/completions", fallback)
    app.router.add_post("/v1/chat/completions", infer)
    async with TestServer(app) as server:
        base = OpenAIChatModel(
            OpenAICredential(api_key="fixture", base_url=str(server.make_url("/v1"))),
            model="allowed", stream=False, max_retries=1, retry_delay=0.01,
        )
        base.client.max_retries = 1

        def model(name):
            result = copy(base)
            if name == "denied":
                result.client = base.client.with_options(base_url=str(server.make_url("/fallback")))
            result.model = name
            result.stream = name == "stream"
            return result

        def create_agent(session, name, fallback=None):
            return bridge.create_agent(
                name="probe", system_prompt="testing", model=model(name),
                state=AgentState(session_id=session),
                toolkit=Toolkit(tools=[Probe()] if name == "tool" else []),
                model_config=ModelConfig(fallback_model=model(fallback) if fallback else None),
                injection_config=InjectionConfig(inject_runtime_state=False),
            )

        async def dispatch(session, name="allowed", fallback=None):
            agent = create_agent(session, name, fallback)
            msg = UserMsg("user", f"request-测试 request-{session}")
            if name == "stream":
                async for _ in agent.reply_stream(msg):
                    pass
            else:
                return await agent.reply(msg)

        async def recover():
            agent = create_agent("cancel", "cancel")
            # AgentScope consumes cancellation but the calling task retains its count.
            first = await agent.reply(UserMsg("user", "interrupt"))
            assert first.finished_reason == "interrupted"
            for label in ("second", "third"):
                reply = await agent.reply(UserMsg("user", label))
                assert reply.finished_reason == "completed"

        try:
            with patch("importlib.metadata.version", return_value="unsupported"):
                try:
                    await dispatch("unsupported")
                except CallbackFailure:
                    pass
                else:
                    raise AssertionError("accepted an unsupported client stack")
            allowed, denied = await asyncio.gather(
                dispatch("pair-allow"), dispatch("pair-deny"), return_exceptions=True,
            )
            assert allowed.finished_reason == "completed" and isinstance(denied, ModelRequestDenied)
            checks = [json.loads(line) for line in (root / "check.jsonl").read_text().splitlines()]
            loopback.assert_pair((row["session"], row) for row in checks)
            assert len(received) == 1
            hooks = base.client._client.event_hooks
            with patch.dict(hooks, request=[object()]):
                try:
                    await dispatch("custom")
                except RuntimeError as error:
                    assert "default OpenAI HTTP client" in str(error)
                else:
                    raise AssertionError("accepted a custom HTTP hook")
            for _ in range(2):
                await dispatch("same")
            await dispatch("retry", "retry")
            await dispatch("tool", "tool")
            for name, fallback in [("primary", "denied"), ("denied", "allowed"), ("fault", "allowed")]:
                try:
                    await dispatch(name, name, fallback)
                except ModelRequestDenied:
                    pass
                else:
                    raise AssertionError("denial entered fallback")
            pending = asyncio.create_task(recover())
            async with asyncio.timeout(10):
                while not (root / "waiting").exists():
                    if pending.done():
                        await pending
                    await asyncio.sleep(0.02)
            pending.cancel()
            await pending
            assert pending.cancelling() == 1
            await dispatch("stream", "stream")

            # A new native model after an idle update must use the live policy.
            class OtherModel(OpenAIChatModel):
                pass

            config = root / "aw.json"
            candidate = root / "no-model.json"
            document = json.loads(config.read_text())
            document["spec"]["events"] = {}
            save(candidate, document)
            update = [bridge.config["executable"], "update", "--config", config, "--agent", "sdk", "--policy"]
            checked([*update, candidate])
            other = OtherModel(
                OpenAICredential(api_key="fixture", base_url=str(server.make_url("/v1"))),
                model="other", stream=False,
            )
            try:
                agent = bridge.create_agent(
                    name="probe", system_prompt="testing", model=other, toolkit=Toolkit(tools=[]),
                    state=AgentState(session_id="reloaded"),
                )
                reply = await agent.reply(UserMsg("user", "native"))
                assert reply.finished_reason == "completed" and received[-1]["model"] == "other"
                checked([*update, config])
                try:
                    await agent.reply(UserMsg("user", "checked"))
                except CallbackFailure as error:
                    assert "aw_unsupported_chat_model" in str(error)
                else:
                    raise AssertionError("protected reply accepted a different model class")
                assert sum(row["model"] == "other" for row in received) == 1
            finally:
                await other.client.close()
            assert not fallback_requests, fallback_requests
            save(root / "fallback.json", fallback_requests)
            save(root / "received.json", received)

            # Each turn exercises the single shadow slot with one fast loopback reply.
            for name in ("input.submit", EVENT):
                document["spec"]["events"] = {name: {"enabled": True, "required": True, "steps": [
                    {"id": "sh", "provider": "policy", "operation": "shadow", "mode": "shadow",
                     "effects": ["observe"], "on_error": "report"},
                ]}}
                save(candidate, document)
                checked([*update, candidate])
                before = len(received)
                async with asyncio.timeout(None) as caller:
                    reply = await dispatch("slow-shadow" if name == EVENT else "shadow", "shadow")
                elapsed = time.monotonic() - responses[-1]
                print(f"{name} loopback to reply: {elapsed:.3f}s", flush=True)
                assert elapsed < 0.8
                assert reply.finished_reason == "completed" and len(received) == before + 1
                if name == "input.submit":
                    # Wait outside the caller deadline before reusing the single slot.
                    async with asyncio.timeout(5):
                        while not any((root / "state").rglob("shadow/*.jsonl")):
                            await asyncio.sleep(0.01)
        finally:
            await base.client.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--aw", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    aw, output = args.aw.resolve(), args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    assert version("agentscope") == "2.0.6"
    script = str(Path(__file__).resolve())
    with tempfile.TemporaryDirectory(prefix="aw-as-model-", dir="/tmp") as tmp:
        root = Path(tmp)
        (root / "work").mkdir()
        config = root / "aw.json"
        socket = root / "state/aw.sock"
        save(config, {"apiVersion": "aw/v1alpha1", "kind": "AWConfiguration",
            "metadata": {"name": "agentscope-model"}, "spec": {
                "daemon": {"startup": "external", "endpoint": "auto", "state_dir": str(root / "state")},
                "execution": {"guarantee": "native_hook", "default_event_budget_ms": 5000},
                "audit": {"enabled": True, "payload": "metadata_only"},
                "agents": {"sdk": {"adapter": "agentscope", "argv": [sys.executable, script, "worker", tmp]}},
                "providers": {"policy": {"protocol": "aw-provider/v1alpha2", "transport": {
                    "type": "stdio", "location": "agent", "argv": [sys.executable, script, "provider", tmp]},
                    "timeout_ms": 3000, "max_output_bytes": 4096, "config": {}}},
                "events": {EVENT: {"enabled": True, "required": True, "steps": [
                    {"id": "check", "provider": "policy", "operation": "check",
                     "effects": ["observe", "block"], "on_error": "block"},
                    {"id": "record", "provider": "policy", "operation": "record",
                     "effects": ["observe"], "on_error": "report"},
                ]}}
            }})
        processes = Processes(root, output, {
            k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")
        })
        try:
            processes.start("service", [aw, "service", "serve", "--config", config, "--state-dir", root / "state"])
            await_condition(socket.exists, 10, "service startup")
            child = processes.start("worker", [aw, "run", "--config", config, "--agent", "sdk"])
            assert processes.wait(child, 90) == 0, (output / "worker.log").read_text()
            status = json.loads(checked([aw, "service", "status", "--socket", socket]).stdout)["result"]
            assert status["events"] == status["bindings"] == 0, status
        finally:
            processes.close()

        log = root / "invocations.jsonl"
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        shadows = [json.loads(line)["record"] for path in (root / "state").rglob("shadow/*.jsonl")
                   for line in path.read_text().splitlines()]
        save(output / "shadow.json", {"invocations": calls, "journal": shadows})
        assert [call["event"] for call in calls] == ["input.submit", EVENT], shadows
        assert all(call["status"] == "ok" for call in calls)
        completed = [row for row in shadows if row.get("kind") == "provider"]
        assert Counter(row["call"]["request_id"] for row in completed) == Counter(
            call["request_id"] for call in calls
        )
        assert any(row["call"]["request_id"] == calls[-1]["request_id"]
                   and row["call"]["elapsed_ms"] >= 1400 for row in completed)
        assert all(row["status"] == "ok" and row["step_trace"]["mode"] == "shadow" for row in completed)

        checks = [json.loads(line) for line in (root / "check.jsonl").read_text().splitlines()]
        recorded = [json.loads(line) for line in (root / "record.jsonl").read_text().splitlines()]
        received = json.loads((root / "received.json").read_text())
        fallback = json.loads((root / "fallback.json").read_text())
        save(output / "evidence.json", {"checks": checks, "recorded": recorded,
                                        "received": received, "fallback": fallback})
        primary = [row for row in checks if row["session"] == "primary"]
        assert [row["model"] for row in primary] == ["primary", "denied"]
        assert [row["model"] for row in received].count("primary") == 1 and not fallback
        assert len(checks) == 17 and len(recorded) == 12 and len(received) == 13
        recovery = [row for row in checks if row["session"] == "cancel"]
        assert len(recovery) == len({row["request_id"] for row in recovery}) == 3
        eligible = [row for row in checks if row["model"] not in {"denied", "fault"}
                    and row["session"] != "pair-deny" and row != recovery[0]]
        assert Counter(json.dumps(r, sort_keys=True) for r in recorded) == Counter(
            json.dumps(r, sort_keys=True) for r in eligible
        )
        assert Counter(r["body_sha256"] for r in recorded) == Counter(
            r["body_sha256"] for r in received if r["model"] != "other"
        )
        for session, attempts in [("retry", [1, 2, 3]), ("primary", [1, 2])]:
            rows = [row for row in checks if row["session"] == session]
            assert [row["attempt"] for row in rows] == attempts
            assert len({row["request_id"] for row in rows}) == 1
        for session in ["same", "tool"]:
            rows = [row for row in checks if row["session"] == session]
            assert [row["attempt"] for row in rows] == [1, 1]
            assert len({row["request_id"] for row in rows}) == 2
        assert {row["session"] for row in recorded} == {"pair-allow", "same", "tool", "retry", "primary", "cancel", "stream"}
        assert all("request-测试" not in journal.read_text() for journal in root.rglob("*.jsonl"))
        save(output / "result.json", {"checks": len(checks), "delivered": len(received), "fallback": len(fallback), "bindings": 0})


if __name__ == "__main__":
    if sys.argv[1] == "provider":
        provider(Path(sys.argv[2]))
    elif sys.argv[1] == "worker":
        asyncio.run(worker(Path(sys.argv[2])))
    else:
        main()
