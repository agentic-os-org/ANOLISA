"""Pinned native Coordinator through real CLI scope transport and the AW service."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import MethodType, SimpleNamespace
import unittest

import native_resident as native
from native_resident_policy import ResidentPolicyTests
from native_model import ResidentModelTests


class NativeResidentServiceTests(ResidentPolicyTests, ResidentModelTests, unittest.IsolatedAsyncioTestCase):
    async def command(self, *args, operation=None):
        process = await asyncio.create_subprocess_exec(
            str(self.binary), *map(str, args), cwd=self.root,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            return await asyncio.wait_for(process.communicate(
                json.dumps(operation).encode() if operation is not None else None
            ), 8), process.returncode
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()

    async def rpc(self, method, **fields):
        (stdout, stderr), code = await self.command(
            "request", "--socket", self.socket, operation={"method": method, **fields}
        )
        self.assertEqual(code, 0, stderr.decode())
        return json.loads(stdout)["result"]

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="", dir=native.OUTPUT)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.socket = self.root / "s/aw.sock"
        document = {
            "apiVersion": "aw/v1alpha1", "kind": "AWConfiguration",
            "metadata": {"name": "native-resident"}, "spec": {
                "daemon": {"startup": "external", "endpoint": "auto", "state_dir": str(self.root / "s")},
                "execution": {"guarantee": "native_hook", "default_event_budget_ms": 5000},
                "audit": {"enabled": True, "payload": "metadata_only"},
                "agents": {"native": {"adapter": "qwenpaw", "argv": [sys.executable]}},
                "providers": {"policy": {
                    "protocol": "aw-provider/v1alpha2",
                    "transport": {"type": "stdio", "location": "agent", "argv": [sys.executable, str(Path(__file__).with_name("action.py")), str(self.root), "provider", "policy"]},
                    "timeout_ms": 3000, "max_output_bytes": 65536, "config": {},
                }},
                "events": {
                    event: {"enabled": True, "steps": [{"id": step, "provider": "policy", "operation": step,
                        "effects": ["observe", "block"] if event == "tool.before" else ["observe"],
                        "on_error": "block" if event == "tool.before" else "report"}]}
                    for event, step in [("tool.before", "check"), ("tool.after", "record")]
                },
            },
        }
        if self._testMethodName == "test_unmatched_steps_preserve_before_and_after_host_order":
            (self.root / "skipped").mkdir()
            document["spec"]["providers"]["skipped"] = json.loads(json.dumps(document["spec"]["providers"]["policy"]))
            document["spec"]["providers"]["skipped"]["transport"]["argv"][2] = str(self.root / "skipped")
            for event in ("tool.before", "tool.after"):
                steps = document["spec"]["events"][event]["steps"]
                skipped = {**steps[0], "id": "skipped", "provider": "skipped", "match": {"tools": ["native:qwenpaw:another"]}}
                steps.insert(0, skipped)
        config = self.root / "aw.json"
        if self._testMethodName == "test_nonempty_split_reaches_the_provider_in_the_reply_scope":
            hooks = {}
            for event, rule in document["spec"]["events"].items():
                step, = rule["steps"]
                mode = "enforce" if step.pop("on_error") == "block" else "best_effort"
                hooks[event] = [{**step, "mode": mode}]
            document["spec"]["events"] = {}
            manifest = {
                "apiVersion": "aw-provider-capabilities/v1alpha1", "version": "1",
                "capabilities": {"save_context": {
                    "modes": ["best_effort"], "tool_class": "all",
                    "bindings": [{"id": "before", "event": "compact.before",
                                  "operation": "compact", "effects": ["observe"]}],
                }},
            }
            binding = self.root / "aw.deployment.json"
            binding.write_text(json.dumps({"apiVersion": "aw-deployment/v1alpha1",
                                           "configuration": document, "capabilities": {"policy": manifest}}))
            binding.chmod(0o600)
            config.write_text(json.dumps({"apiVersion": "aw/v1alpha2",
                                          "providers": {"policy": {"save_context": "best_effort"}},
                                          "hooks": hooks}))
            config.chmod(0o600)
            (out, err), code = await self.command("config", "show", "--config", config)
            self.assertEqual(code, 0, err.decode())
            document = json.loads(out)
        else:
            config.write_text(json.dumps(document))
        log = native.OUTPUT / f"{self._testMethodName}.service.log"
        command = [str(self.binary), "service", "serve", "--config", str(config), "--state-dir", str(self.root / "s")]
        with log.open("wb") as stream:
            self.service = await asyncio.create_subprocess_exec(*command, cwd=self.root, stdout=stream, stderr=stream)
        self.addAsyncCleanup(self.stop)
        (native.OUTPUT / f"{self._testMethodName}.process.json").write_text(json.dumps({
            "command": command, "cwd": str(self.root), "pid": self.service.pid,
            "ports": [], "log": str(log), "expected_lifetime_seconds": 30,
            "stop": f"kill -TERM {self.service.pid}",
        }))
        deadline = time.monotonic() + 5
        while not self.socket.exists():
            self.assertIsNone(self.service.returncode, log.read_text())
            self.assertLess(time.monotonic(), deadline, "service startup timeout")
            await asyncio.sleep(0.02)
        binding = await self.rpc("bind", target="native", cwd=str(self.root), environment={}, capabilities={
            "adapter": "qwenpaw", "version": "2.2.2.post1", "entrypoint": "app",
            "events": {"tool.before": ["observe", "block"], "tool.after": ["observe", "replace_result"],
                       "compact.before": ["observe"],
                       "model.before_request": ["observe", "block"]},
            "failure_actions": {"tool.after": ["withhold_result"]},
        })
        self.parent = binding["instance_id"]
        await self.rpc("own_instance", instance_id=self.parent, pid=os.getpid())
        binding_path = self.root / "binding.json"
        hooks = []
        for event, rule in document["spec"]["events"].items():
            steps = rule["steps"] if event == "tool.before" else list(reversed(rule["steps"]))
            hooks.extend({"event": event, "step": step["id"], "on_error": step["on_error"],
                          "budget_ms": 5000, "event_tools": ["*"], "step_tools": step.get("match", {}).get("tools", ["*"])}
                         for step in steps)
        binding_path.write_text(json.dumps({
            "adapter": "qwenpaw", "binding": binding, "socket": str(self.socket), "cwd": str(self.root),
            "events": {h["event"]: {"budget_ms": 5000, "steps": {step["id"]: step["on_error"] for step in document["spec"]["events"][h["event"]]["steps"]}, "replacement_step": None} for h in hooks},
        }))
        binding_path.chmod(0o600)
        self.middleware = native.ResidentMiddleware({
            "executable": str(self.binary), "binding": str(binding_path), "hooks": hooks,
        }, native.PLUGIN.AwToolMiddleware, SimpleNamespace(workspace_dir=self.root))

    async def stop(self):
        if self.service.returncode is None:
            self.service.terminate()
        try:
            await asyncio.wait_for(self.service.wait(), 5)
        finally:
            if self.service.returncode is None:
                self.service.kill()
                await self.service.wait()
        self.assertFalse(self.socket.exists(), "service left its socket behind")

    async def run_native(self, deny, reason="security policy denied the tool", *, compact=False):
        executed, finalized = [], []
        async def tool(tool_call):
            try:
                executed.append(True)
                yield native.response()
            finally:
                finalized.append(True)
        coordinator = native.ToolCoordinator()
        native.bind_coordinator(coordinator)
        mw = self.middleware
        async def available(name, groups):
            return SimpleNamespace(input_schema={})
        async def call_tool(tool_call, state):
            async for item in tool(tool_call):
                yield item
        agent = SimpleNamespace(
            toolkit=SimpleNamespace(check_tool_available=available, call_tool=call_tool),
            _reply_middlewares=[mw], _acting_middlewares=[mw, native.ToolCoordinatorMiddleware(coordinator)],
            _acting_impl=tool, state=SimpleNamespace(session_id="session", context=[], tool_context=SimpleNamespace(activated_groups=[])),
            _request_context={"session_id": "session", "agent_id": "agent"},
        )
        agent.reply_stream = MethodType(native.Agent.reply_stream, agent)
        agent.reply = MethodType(native.Agent.reply, agent)
        agent.close = MethodType(native.QwenPawAgent.close, agent)
        agent._reply = MethodType(native.Agent._reply, agent)
        native.bind_agent(agent)
        async def reply():
            if compact:
                from unittest.mock import AsyncMock
                from agentscope.message import UserMsg

                from agentscope.state import AgentState

                agent.name = "fixture"
                agent.state = AgentState(session_id="session", reply_id="native-reply")
                agent.state.context.append(UserMsg("user", "private"))
                agent._get_system_prompt = AsyncMock(return_value="private")
                agent.model = SimpleNamespace(count_tokens=AsyncMock(return_value=1))
                agent._split_context_for_compression = MethodType(
                    native.Agent._split_context_for_compression, agent
                )
                agent._compress_context_middlewares = [mw]

                async def split(**kwargs):
                    await agent._split_context_for_compression(100, [])
                    self.assertFalse((self.root / "compact.before-provider.json").exists())
                    await agent._split_context_for_compression(0, [])

                agent._compress_context_impl = split
                await native.Agent.compress_context(agent)
                event = json.loads((self.root / "compact.before-provider.json").read_text())
                self.assertEqual(event["session_id"], "session")
                self.assertEqual(event["turn_id"], "native-reply")
                self.assertEqual(event["compaction"]["trigger"], "unknown")
                self.assertEqual(event["native"], {})
                self.assertNotIn("private", json.dumps(event))
            call = native.ToolCallBlock(id="original-native-id", name="tool", input=json.dumps({"deny": deny, "reason": reason}))
            async for item in native.Agent._acting(agent, call):
                yield item
        result = [item async for item in mw.on_reply(agent, {}, reply)]
        self.assertEqual(len(result), 1)
        if deny:
            self.assertEqual(result[0].content[0].text, reason)
        self.assertEqual(bool(executed), not deny)
        self.assertEqual(bool(finalized), not deny)
        self.assertTrue(mw.scope.closed)
        self.assertEqual(mw.active, {})
        self.assertEqual(coordinator._entries, {})
        event = json.loads((self.root / "tool.after-provider.json").read_text())
        self.assertEqual(event["tool"]["result"]["state"], "denied" if deny else "success")
        self.assertNotEqual(event["tool"]["call_id"], "original-native-id")
        status = await self.rpc("status")
        self.assertEqual(len(status["instances"]), 1)
        await self.rpc("release_instance", instance_id=self.parent)
        self.assertEqual((await self.rpc("status"))["instances"], [])
        await coordinator.shutdown()

    async def check_slow_model_validation(self, agent, *, report_first):
        import signal
        from unittest.mock import patch
        from agentscope.message import UserMsg
        from aw_resident_test.aw_submission import SubmissionDenied

        await self.install_model_policy(report_first=report_first, budget_ms=100)
        before = len(self.received)
        spawn = asyncio.create_subprocess_exec
        callbacks = []
        started = delayed = None

        async def delay_check(*args, **kwargs):
            nonlocal started, delayed
            if "--action" in args:
                action = args[args.index("--action") + 1]
                if action == "check" and started is None:
                    # Let the periodic monitor run normally during the first check.
                    started = time.monotonic()
                    delayed = await spawn(
                        sys.executable, "-c",
                        "import os, sys, time; time.sleep(3.3); os.execv(sys.argv[1], sys.argv[1:])",
                        *args, **kwargs,
                    )
                    return delayed
                if action == "invoke":
                    callbacks.append(args[args.index("--on-error") + 1])
                    if report_first:
                        return await spawn(sys.executable, "-c", "import time; time.sleep(10)", **kwargs)
            return await spawn(*args, **kwargs)

        with patch.object(asyncio, "create_subprocess_exec", delay_check), self.assertLogs(
            "aw_resident_test.aw_submission", level="ERROR",
        ) as log:
            with self.assertRaisesRegex(SubmissionDenied, "AW model check failed"):
                await asyncio.wait_for(agent.reply(UserMsg("user", "slow check")), 5)
        self.assertIsNotNone(started)
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 3.0)
        self.assertLess(elapsed, 4)
        self.assertEqual(delayed.returncode, -signal.SIGKILL)
        self.assertEqual([record.getMessage().split("on_error=")[-1] for record in log.records],
                         ["report", "block"] if report_first else ["block"])
        self.assertEqual(callbacks, [])
        self.assertEqual(len(self.received), before)
        self.assertFalse(self.middleware.failed)
        self.assertTrue(self.middleware.scope.closed and self.middleware.request_released)
        await self.install_model_policy()
        await agent.reply(UserMsg("user", "recover"))
        self.assertEqual(len(self.received), before + 1)

    async def test_same_agent_recovers_after_model_preflight_failures(self):
        from importlib.metadata import version
        from unittest.mock import patch
        from agentscope.message import UserMsg
        from aw_resident_test.aw_submission import SubmissionDenied

        await self.start_resident_policy()
        mw = self.middleware
        agent = await self.factory_agent("allowed")
        await agent.reply(UserMsg("user", "before"))
        self.assertEqual(len(self.received), 1)
        await self.install_model_policy()

        def changed(name):
            return "unsupported" if name == "openai" else version(name)

        with patch("importlib.metadata.version", changed):
            with self.assertRaisesRegex(SubmissionDenied, "QwenPaw model stack"):
                await agent.reply(UserMsg("user", "denied"))
            self.assertEqual(len(self.received), 1)
            self.assertFalse(mw.failed)
            self.assertTrue(mw.scope.closed and mw.request_released)
            await self.update_policy(self.document)
            await agent.reply(UserMsg("user", "restored"))
            self.assertEqual(len(self.received), 2)
        for report_first in (False, True):
            with self.subTest(report_first=report_first):
                await self.check_slow_model_validation(agent, report_first=report_first)
        await self.rpc("release_instance", instance_id=self.parent)

    async def test_idle_seam_loss_blocks_next_dispatch_and_preserves_sibling(self):
        config = {**self.middleware.root_config, "adapter": "qwenpaw"}
        failed, sibling = native.SCOPE.Scope(config), native.SCOPE.Scope(config)
        installed = True
        def probe():
            if not installed:
                raise RuntimeError("native seam removed")
        failed.probe = probe
        try:
            await failed.open(str(self.root), {})
            await sibling.open(str(self.root), {})
            await failed.register(1, "first", "tool", {})
            await failed.finish(1, "first")
            installed = False
            deadline = asyncio.get_running_loop().time() + 4
            while not failed.failed:
                self.assertLess(asyncio.get_running_loop().time(), deadline)
                await asyncio.sleep(0.05)
            # Join the original failure report before reading service status.
            await asyncio.wait_for(asyncio.shield(failed.monitor), 7)
            status = await self.rpc("status")
            task = next(row for row in status["instances"]
                        if row["instance_id"] == failed.handle["binding"]["instance_id"])
            self.assertEqual(task["scope_validity"], {"native_alive": True, "covered_bridge": "failed"})
            with self.assertRaises(RuntimeError):
                await failed.register(2, "blocked", "tool", {})
            await sibling.register(1, "independent", "tool", {})
            await sibling.finish(1, "independent")
        finally:
            await failed.close()
            await sibling.close()
        self.assertTrue(failed.monitor.done())
        self.assertTrue(sibling.monitor.done())
        await self.rpc("release_instance", instance_id=self.parent)
        self.assertEqual((await self.rpc("status"))["instances"], [])

    async def test_unmatched_steps_preserve_before_and_after_host_order(self):
        await self.run_native(False)
        self.assertEqual(list((self.root / "skipped").iterdir()), [])
        recent = await self.rpc("recent_executions")
        completed = [item for item in reversed(recent["items"]) if item["method"] == "invoke"]
        self.assertEqual([item["step_id"] for item in completed], ["skipped", "check", "skipped", "record"])
        self.assertEqual([item["kind"] for item in completed], ["skipped", "provider", "skipped", "provider"])
        self.assertTrue(all(item["status"] == "ok" and item["failure"] is None for item in completed))
        sequences = []
        for path in (self.root / "s/journal").glob("*.jsonl"):
            records = [json.loads(line)["record"] for line in path.read_text().splitlines()]
            steps = [record["call"]["step_id"] for record in records
                     if record.get("phase") == "completed" and record.get("call", {}).get("method") == "invoke"]
            if steps:
                sequences.append(steps)
        self.assertCountEqual(sequences, [["skipped", "check"], ["skipped", "record"]])

    async def test_provider_denial_prevents_native_handler_and_releases_scope(self):
        await self.run_native(True)

    async def test_tokenless_retry_text_reaches_native_denial(self):
        await self.run_native(True, '[tokenless:rewrite] Retry this tool with arguments: {"command":"rtk git status"}')

    async def test_nonempty_split_reaches_the_provider_in_the_reply_scope(self):
        await self.run_native(False, compact=True)

    async def test_native_completion_drains_real_scope_and_provider_callbacks(self):
        await self.run_native(False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, required=True)
    args, remaining = parser.parse_known_args()
    NativeResidentServiceTests.binary = args.bin.resolve() / "aw"
    unittest.main(argv=[sys.argv[0], *remaining])
