"""Run with AW_TEST_BINARY pointing at a Service that accepts tool_sources."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aw_sdk import AwError
from aw_sdk.sources import LanguageSource, SourceDenied, current_execution_context
from source_fixture import read_provider_log
from test_source_mutation import PROVIDER_SCRIPT, start_aw_service, stop_service


ENTRY_PROVIDER = PROVIDER_SCRIPT + r"""
if r["method"] == "invoke" and r["operation"] in ("guard", "filter"):
    with LOG.with_name("entries.jsonl").open("a", encoding="utf-8") as entries:
        entries.write(json.dumps(r["event"]["tool"]) + "\n")
"""


@unittest.skipUnless("AW_TEST_BINARY" in os.environ, "requires AW_TEST_BINARY")
class ToolOwnerServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_cold_session_tool_inputs_and_ids(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aw-entry-", dir="/tmp") as tmp:
            root = Path(tmp)
            with patch("test_source_mutation.PROVIDER_SCRIPT", ENTRY_PROVIDER):
                service, endpoint, _ = start_aw_service(root)
            try:
                config = json.loads((root / "aw.json").read_text())
                events = config["spec"]["events"]
                events["tool.before"]["match"] = {"tools": ["native:sdk:run"]}
                events["tool.after"]["match"] = {"tools": ["native:sdk:after"]}
                async with LanguageSource.create(
                    endpoint=str(endpoint), target="app", config=json.dumps(config),
                    replace_input=True, replace_result=True, withhold_result=True,
                ) as source:
                    for mode in ("generated", "extracted", "direct", "after"):
                        with self.subTest(mode=mode):
                            await self.check_entry(source, root / "entries.jsonl", mode)
                    async with source.session() as session:
                        value = {"id": "original", "opaque": object()}
                        value["self"] = value
                        go = session.wrap_tool(
                            lambda arg: (arg, current_execution_context().call_id),
                            name="other", extract_call_id=lambda arg: arg["id"],
                        )
                        pending = asyncio.create_task(go(arg=value))
                        direct = asyncio.create_task(session.before_tool("other", value))
                        await asyncio.sleep(0)
                        value["id"] = "changed"
                        (arg, call_id), (_, data, _) = await asyncio.gather(pending, direct)
                        self.assertIs(arg, value)
                        self.assertIs(data, value)
                        self.assertEqual(call_id, "original")
                    async with source.session() as session:
                        id_error = ValueError("missing call ID")

                        def missing_id(_: dict) -> str:
                            raise id_error

                        selected, other, after = await asyncio.gather(
                            session.wrap_tool(self.fail, name="run", extract_call_id=missing_id)(value),
                            session.wrap_tool(self.fail, name="other", extract_call_id=missing_id)(value),
                            session.before_tool("after", value),
                            return_exceptions=True,
                        )
                        self.assertEqual(selected.code, "source_input_snapshot_required")
                        self.assertIs(other, id_error)
                        self.assertEqual(after.code, "source_invalid_payload")
            finally:
                stop_service(service)

    async def check_entry(self, source: LanguageSource, log: Path, mode: str) -> None:
        start = len(read_provider_log(log))
        async with source.session() as session:
            if mode in ("direct", "after"):
                async def go(req: dict) -> str:
                    name = "after" if mode == "after" else "run"
                    call_id, data, _ = await session.before_tool(name, req, call_id=req["id"])
                    if mode == "after":
                        await session.after_tool(name, data, "ok", call_id=call_id)
                    return data["command"]
            else:
                go = session.wrap_tool(
                    lambda req: req["command"], name="run",
                    extract_call_id=(lambda req: req["id"]) if mode == "extracted" else None,
                )
            req = {"id": "c1", "command": "first"}
            first = asyncio.create_task(go(req))
            # Run the first coroutine up to its wait for scope admission.
            await asyncio.sleep(0)
            req.update(id="c2", command="second")
            self.assertEqual(await asyncio.gather(first, go(req)), ["first", "second"])
            entries = read_provider_log(log)[start:]
            self.assertCountEqual(
                [(e["input"]["id"], e["input"]["command"]) for e in entries],
                [("c1", "first"), ("c2", "second")],
            )
            self.assertEqual(len({e["call_id"] for e in entries}), 2)
            if mode != "generated":
                for entry in entries:
                    self.assertEqual(entry["call_id"], entry["input"]["id"])

    async def test_unselected_tool_inputs_and_ids(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aw-skip-", dir="/tmp") as tmp:
            root = Path(tmp)
            service, endpoint, log = start_aw_service(root)
            try:
                config = json.loads((root / "aw.json").read_text())
                for phase in ("tool.before", "tool.after"):
                    config["spec"]["events"][phase]["match"] = {"tools": ["native:sdk:run"]}
                async with LanguageSource.create(
                    endpoint=str(endpoint), target="app", config=json.dumps(config),
                    replace_input=True, replace_result=True, withhold_result=True,
                ) as source:
                    for warm in (False, True):
                        for mode in ("plain", "mixed", "stream"):
                            with self.subTest(warm=warm, mode=mode):
                                await self.check_unselected(source, warm, mode)
                self.assertEqual(read_provider_log(log), [])
            finally:
                stop_service(service)

    async def check_unselected(self, source: LanguageSource, warm: bool, mode: str) -> None:
        async with source.session() as session:
            if warm:
                await session.prepare()
            opaque = object()

            async def other(req: dict, handle: object = None) -> tuple:
                # A warm prepare can complete synchronously. Keep the native call in flight.
                await asyncio.sleep(0)
                if mode == "mixed":
                    self.assertIs(handle, opaque)
                return req["command"], req["id"], current_execution_context().call_id, req.get("nested")

            async def stream(req: dict) -> AsyncIterator[tuple]:
                yield await other(req)

            call = session.wrap_tool(
                stream if mode == "stream" else other, name="other",
                extract_call_id=lambda req, handle=None: req["id"],
            )
            req = {"command": "first", "id": "c1"}
            if mode == "mixed":
                req["nested"] = [1]

            async def invoke() -> tuple:
                if mode == "stream":
                    [item] = [value async for value in call(req=req)]
                    return item
                return await call(req, opaque) if mode == "mixed" else await call(req)

            first = asyncio.create_task(invoke())
            await asyncio.sleep(0)
            req.update(command="second", id="c2")
            if mode == "mixed":
                req["nested"][0] = 2
            self.assertEqual(await asyncio.gather(first, invoke()), [
                ("first", "c1", "c1", [1] if mode == "mixed" else None),
                ("second", "c2", "c2", [2] if mode == "mixed" else None),
            ])

    async def test_native_preference_and_wrapper_fallback(self) -> None:
        for can_rewrite in (True, False):
            with self.subTest(can_rewrite=can_rewrite):
                with tempfile.TemporaryDirectory(prefix="aw-tools-", dir="/tmp") as tmp:
                    service, endpoint, log = start_aw_service(Path(tmp))
                    try:
                        await self.check_callbacks(endpoint, log, can_rewrite)
                    finally:
                        stop_service(service)

    async def check_callbacks(self, endpoint: Path, log: Path, can_rewrite: bool) -> None:
        effects = ["observe", "block"] + (["replace_input"] if can_rewrite else [])
        config = json.loads((log.parent / "aw.json").read_text())
        for event in ("tool.before", "tool.after"):
            config["spec"]["events"][event]["match"] = {"tools": ["native:sdk:run"]}
        async with LanguageSource.create(
            endpoint=str(endpoint), target="app", config=json.dumps(config),
            replace_input=True, replace_result=True,
            withhold_result=True, native_tool_hooks={
                "tool.before": {"mode": "control", "effects": effects, "failure_actions": []}
            },
        ) as source:
            before = "native" if can_rewrite else "python"
            async with source.session() as session:
                with patch.object(session.task, "call", side_effect=AssertionError("unexpected IPC")):
                    for wrong in (None, "python" if can_rewrite else "native"):
                        with self.assertRaisesRegex(AwError, "^sdk_tool_source_mismatch$"):
                            await session.before_tool("run", {}, tool_source=wrong)
                    for caller in ("native", "python", None):
                        call_id, data, decision = await session.before_tool("other", {}, tool_source=caller)
                        reply = await session.after_tool(
                            "other", data, object(), call_id=call_id, tool_source=caller
                        )
                        self.assertEqual(decision["coverage"], "checked" if caller == before else "not_configured")
                        self.assertEqual(reply["coverage"], "checked" if caller == "python" else "not_configured")
                self.assertEqual(read_provider_log(log), [])
                owners = session.tool_owners
                self.assertEqual(owners, {"tool.before": before, "tool.after": "python"})
                executed = []

                async def wrapped(data: dict, call_id: str) -> str:
                    if owners["tool.before"] == "python":
                        _, data, _ = await session.before_tool(
                            "run", data, call_id=call_id, tool_source="python"
                        )
                    executed.append(data["command"])
                    reply = await session.after_tool(
                        "run", data, data["command"], call_id=call_id, tool_source="python"
                    )
                    return reply.get("replaced_result", data["command"])

                async def invoke(command: str, call_id: str) -> str:
                    data = {"command": command}
                    if owners["tool.before"] == "native":
                        _, data, _ = await session.before_tool(
                            "run", data, call_id=call_id, tool_source="native"
                        )
                    return await wrapped(data, call_id)

                with self.assertRaises(SourceDenied):
                    await invoke("rewrite-to-deny", "denied")
                self.assertEqual(executed, [])
                self.assertEqual(await invoke("raw:SECRET", "allowed"), "safe:[REDACTED]")
                self.assertEqual(executed, ["safe:SECRET"])
                self.assertEqual([e["op"] for e in read_provider_log(log)], [
                    "rewrite", "guard", "rewrite", "guard", "filter",
                ])


if __name__ == "__main__":
    unittest.main()
