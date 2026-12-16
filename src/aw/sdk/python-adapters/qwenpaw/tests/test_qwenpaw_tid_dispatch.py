"""Verify source-pinned dispatchers and execution-leaf attribution."""

import asyncio
from hashlib import sha256
from importlib.machinery import ModuleSpec
import mmap
import os
from pathlib import Path
import struct
import tempfile
import threading
from types import FunctionType, ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from aw_sdk import AwError
from aw_sdk.tid_carrier import SLOTS, STRIDE, TidCarrier


@unittest.skipUnless(os.environ.get("AW_TID_NATIVE_TEST"), "requires QwenPaw")
class DispatchSource(unittest.IsolatedAsyncioTestCase):
    def test_live_code_must_match_the_pinned_source_snapshot(self):
        from aw_sdk_qwenpaw._carrier_middleware import (
            _DISPATCH_SOURCES,
            _stock_dispatch,
        )

        source = "def sample(value):\n    return value\n"
        previous = "def sample(value):\n    return value is None\n"
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "fixture.py"
        path.write_text(source)
        current = compile(source, str(path), "exec", dont_inherit=True)
        stale = compile(previous, str(path), "exec", dont_inherit=True)
        expected, installed = current.co_consts[0], stale.co_consts[0]
        self.assertEqual(installed.co_filename, expected.co_filename)
        self.assertEqual(installed.co_firstlineno, expected.co_firstlineno)
        self.assertNotEqual(installed.co_code, expected.co_code)

        module = ModuleType("fixture")
        loader = Mock()
        module.__spec__ = ModuleSpec(module.__name__, loader, origin=str(path))
        module.sample = FunctionType(installed, vars(module))
        loader.get_code.return_value = stale
        loader.get_source.return_value = source
        self.addCleanup(_stock_dispatch.cache_clear)
        with patch.dict(
            _DISPATCH_SOURCES, sample={sha256(source.encode()).hexdigest()}
        ):
            with self.assertRaisesRegex(AwError, "tid_carrier_unsupported_tool"):
                _stock_dispatch(module, "sample")
            loader.get_source.assert_called_once_with(module.__name__)
            loader.get_code.assert_not_called()
            module.sample = FunctionType(expected, vars(module))
            original, code = _stock_dispatch(module, "sample")
            self.assertIs(original, module.sample)
            self.assertIs(code, expected)

    async def test_policy_retry_and_driver_approval_leaf(self):
        import json
        from uuid import uuid4
        from agentscope.message import ToolCallBlock, ToolResultState
        from agentscope.permission import PermissionBehavior
        from agentscope.state import AgentState
        from agentscope.tool import FunctionTool, ToolChunk, Toolkit
        from qwenpaw.app.approvals import get_approval_service
        from qwenpaw.app.approvals.driver_gate import QwenPawDriverApprovalGate
        from qwenpaw.drivers import capabilities, manager as driver_manager
        from qwenpaw.drivers.adapters.agentscope_tool import DriverCapabilityTool
        from qwenpaw.drivers.contracts import DriverCard, DriverPolicy
        from qwenpaw.drivers.credentials.types import ResolvedCredential
        from qwenpaw.drivers.handlers import mcp as mcp_handler
        from qwenpaw.governance import tool_adapter
        from qwenpaw.security.tool_guard.approval import ApprovalDecision
        from qwenpaw.utils.io_utils import run_sync_io
        from aw_sdk_qwenpaw._carrier_middleware import ToolBindings, _stock_dispatch

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        file = self.enterContext(tempfile.TemporaryFile())
        file.truncate(SLOTS * STRIDE)
        view = self.enterContext(mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ))
        carrier = TidCarrier.from_fd(
            file.fileno(), SimpleNamespace(resolve=lambda _: 7)
        )
        bindings = ToolBindings(carrier)
        self.addAsyncCleanup(bindings.close)
        carrier.install_executor()
        observed = []

        def record(step):
            (state,) = struct.unpack_from(
                "=Q", view, threading.get_native_id() % SLOTS * STRIDE + 8
            )
            observed.append((step, state))

        async def body(sandbox_config: str = "") -> ToolChunk:
            """Return a fixture decision from the initial and approved executions."""
            record("tool")
            await run_sync_io(record, "worker")
            state = (
                ToolResultState.DENIED if sandbox_config else ToolResultState.SUCCESS
            )
            return ToolChunk(content=[], is_last=True, state=state)

        governor = SimpleNamespace(
            audit=lambda *_: record("audit"), workspace_dir="/fixture"
        )
        guarded = tool_adapter.PolicyGuardedTool(body, governor=governor)
        guarded._qp_sandbox_config = "fixture"
        guarded._qp_sandbox_mode = True

        async def approve(**kwargs):
            await asyncio.sleep(0)
            record("approval")
            return SimpleNamespace(behavior=PermissionBehavior.ALLOW)

        service = get_approval_service()
        notified = asyncio.Event()

        async def notify_channel(**kwargs):
            record("driver_notify")
            await run_sync_io(record, "driver_notify_worker")
            await service.resolve_request(
                kwargs["request_id"], ApprovalDecision.APPROVED
            )
            notified.set()

        async def resolve_credential():
            record("driver_credential")
            await run_sync_io(record, "driver_credential_worker")
            return ResolvedCredential(kind="none")

        async def call_mcp_tool(name, arguments):
            record("driver_execute")
            await run_sync_io(record, "driver_execute_worker")
            self.assertEqual((name, arguments), ("probe", {"value": 5}))
            return "done"

        gate = QwenPawDriverApprovalGate()
        card = DriverCard(
            name="fixture",
            protocol="mcp",
            endpoint={"transport": "stdio", "command": "/bin/true"},
            policy=DriverPolicy(default_effect="ask"),
        )
        handler = mcp_handler.MCPDriverHandler(
            card,
            SimpleNamespace(resolve=resolve_credential, close=asyncio.sleep),
            approval_gate=gate,
        )
        handler._client = SimpleNamespace(call_tool=call_mcp_tool)
        manager = driver_manager.DriverManager(
            root / "cards", credential_store=None, approval_gate=gate
        )
        manager._handlers["fixture"] = handler
        capability = capabilities.DriverCapability(
            capabilities.format_capability_id(
                "mcp", "fixture", "tool", "invoke", "probe"
            ),
            "fixture",
            "mcp",
            "tool",
            "invoke",
            "probe",
        )
        driver = DriverCapabilityTool(
            capability,
            manager.invoke_capability,
            {
                "session_id": "session-1",
                "approval_level": "auto",
                "channel": "webhook",
                "_channel_instance": SimpleNamespace(
                    send_approval_notification=notify_channel
                ),
            },
        )

        class CustomDriver(DriverCapabilityTool):
            pass

        with self.assertRaisesRegex(AwError, "tid_carrier_unsupported_tool"):
            bindings._bind_tool(CustomDriver(capability, manager.invoke_capability))
        with self.assertRaisesRegex(AwError, "tid_carrier_unsupported_tool"):
            bindings._bind_tool(DriverCapabilityTool(capability, lambda _: None))

        async def replacement(*args, **kwargs):
            self.fail("replacement dispatch executed")

        for warmed in (False, True):
            _stock_dispatch.cache_clear()
            if warmed:
                bindings._bind_tool(driver)
                bindings._bind_tool(guarded)
            for target_obj, attr in (
                (DriverCapabilityTool, "__call__"),
                (driver_manager.DriverManager, "invoke_capability"),
                (driver_manager.DriverManager, "_get_handler"),
                (capabilities, "parse_capability_id"),
                (mcp_handler.MCPDriverHandler, "invoke_capability"),
                (mcp_handler.MCPDriverHandler, "_guarded_execute"),
            ):
                with self.subTest(warmed=warmed, attr=attr), patch.object(
                    target_obj, attr, replacement
                ):
                    with self.assertRaisesRegex(
                        AwError, "tid_carrier_unsupported_tool"
                    ):
                        bindings._bind_tool(driver)
                        await driver()
            with self.subTest(warmed=warmed, tool="policy"), patch.object(
                tool_adapter, "_policy_tool_call", replacement
            ):
                for policy_tool in (guarded, tool_adapter.PolicyGuardedTool(body)):
                    with self.assertRaisesRegex(
                        AwError, "tid_carrier_unsupported_tool"
                    ):
                        bindings._bind_tool(policy_tool)
                        await policy_tool()

        bindings._bind_tool(driver)
        bindings._bind_tool(guarded)

        async def keyword_tool(
            enter: str, slot: str, context: str, invoke: str
        ) -> str:
            """Exercise SDK-internal parameter names through Toolkit dispatch."""
            await asyncio.sleep(0)
            record("keyword_tool")
            return f"{enter}:{slot}:{context}:{invoke}"

        async def guarded_keyword_tool(
            enter: str, slot: str, context: str, invoke: str
        ) -> str:
            """Exercise SDK-internal parameter names through governed Toolkit dispatch."""
            await asyncio.sleep(0)
            record("guarded_keyword_tool")
            return f"{enter}:{slot}:{context}:{invoke}"

        toolkit = Toolkit(
            tools=[
                FunctionTool(keyword_tool),
                tool_adapter.PolicyGuardedTool(guarded_keyword_tool),
            ]
        )
        bindings.bind(toolkit)
        state = AgentState(session_id="request")
        state.tool_context.activated_groups.append("basic")
        payload = json.dumps(
            {"enter": "door", "slot": "s", "context": "c", "invoke": "i"}
        )
        with carrier.request("request"), patch.object(
            tool_adapter, "_ask_user_approval", approve
        ):
            for name in ("keyword_tool", "guarded_keyword_tool"):
                call = ToolCallBlock(id=uuid4().hex, name=name, input=payload)
                chunks = [v async for v in toolkit.call_tool(call, state)]
                self.assertEqual(chunks[-1].content[0].text, "door:s:c:i")
            self.assertEqual((await guarded()).state, ToolResultState.SUCCESS)
            self.assertEqual((await driver(value=5)).content[0].text, "done")
        await notified.wait()
        tool = (7 << 32) | 1
        self.assertEqual(
            observed,
            [
                ("keyword_tool", tool),
                ("guarded_keyword_tool", tool),
                ("tool", tool),
                ("worker", tool),
                ("audit", 0),
                ("approval", 0),
                ("tool", tool),
                ("worker", tool),
                ("driver_notify", 0),
                ("driver_notify_worker", 0),
                ("driver_credential", 0),
                ("driver_credential_worker", 0),
                ("driver_execute", tool),
                ("driver_execute_worker", tool),
            ],
        )
        await bindings.close()
        self.assertIs(guarded._func, body)
        self.assertNotIn("_execute", vars(handler))
        self.assertEqual(
            handler._execute,
            mcp_handler.MCPDriverHandler._execute.__get__(
                handler, mcp_handler.MCPDriverHandler
            ),
        )
