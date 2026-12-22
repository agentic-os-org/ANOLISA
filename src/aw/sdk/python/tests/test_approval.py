"""AW Service approval through real SDK registration and immutable child Scopes."""

import asyncio
import os
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aw_sdk import (
    Instance,
    SingleUseAcpOptions,
    resolve_acp_permission_response,
    to_acp_permission_request,
)
from aw_sdk.transport import AwError, rpc
from aw_sdk.sources import source_capabilities
from test_source_mutation import start_aw_service, stop_service, read_provider_log


class AcpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.options = [
            {"optionId": "yes", "name": "Allow", "kind": "allow_once"},
            {"optionId": "no", "name": "Reject", "kind": "reject_once"},
        ]

    def test_response_requires_an_aw_request_id(self) -> None:
        response = {"outcome": {"outcome": "cancelled"}}
        for key in ("", " ", "a b", "a\n", "a\x7f", "é", "x" * 129, 1, None):
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(AwError, "invalid_acp_permission"),
            ):
                resolve_acp_permission_response(key, self.options, response)
        for key in ("req-1", "!", "~" * 128):
            self.assertEqual(
                resolve_acp_permission_response(key, self.options, response),
                {
                    "version": "aw-approval/v1alpha1",
                    "requestId": key,
                    "decision": "cancelled",
                },
            )

    def test_malformed_options_raise_typed_errors(self) -> None:
        response = {"outcome": {"outcome": "cancelled"}}
        for options in (
            None,
            123,
            True,
            "ab",
            {"a": 1, "b": 2},
            tuple(self.options),
            [],
            [self.options[0]],
            [*self.options, self.options[0]],
        ):
            with self.subTest(native_options=options):
                with self.assertRaises(AwError) as error:
                    SingleUseAcpOptions.from_native(options)
                self.assertEqual(error.exception.code, "invalid_acp_permission")
            with self.subTest(offered_options=options):
                with self.assertRaises(AwError) as error:
                    resolve_acp_permission_response("req-1", options, response)
                self.assertEqual(error.exception.code, "invalid_acp_permission")

    def test_response_and_outcome_must_be_objects(self) -> None:
        for response in (
            None,
            123,
            "cancelled",
            [],
            {"outcome": None},
            {"outcome": "cancelled"},
            {"outcome": []},
        ):
            with self.subTest(response=response):
                with self.assertRaises(AwError) as error:
                    resolve_acp_permission_response("req-1", self.options, response)
                self.assertEqual(error.exception.code, "invalid_acp_permission")

    def test_lossless_and_single_use(self):
        snapshot = '{"n":9007199254740993,"f":1.0000000000000001}'
        params = to_acp_permission_request(
            {
                "sessionId": "s",
                "toolCall": {
                    "toolCallId": "c",
                    "name": "read",
                    "cwd": None,
                    "rawInputJson": snapshot,
                },
            }
        )
        self.assertEqual(
            params["toolCall"]["rawInput"]["f"], Decimal("1.0000000000000001")
        )
        self.assertIn(snapshot, params["toolCall"]["content"][0]["content"]["text"])
        self.assertIn(
            "ask",
            source_capabilities(on_approval_requested=lambda *_: "cancelled")["events"][
                "permission.request"
            ],
        )
        self.assertNotIn("permission.request", source_capabilities()["events"])
        options = params["options"]
        native = SingleUseAcpOptions.from_native(
            [*options, {"kind": "allow_always", "optionId": "always", "name": "Always"}]
        )
        self.assertEqual(
            resolve_acp_permission_response(
                "r", options, native.response("allow_once")
            )["decision"],
            "allow_once",
        )


@unittest.skipUnless("AW_TEST_BINARY" in os.environ, "requires AW_TEST_BINARY")
class ApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def test_approval(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            process, endpoint, log = await asyncio.to_thread(
                start_aw_service, root, approvals=True
            )
            seen, shown, aborted = [], asyncio.Event(), asyncio.Event()

            async def present(request, cancel):
                seen.append(request)
                shown.set()
                if request["sessionId"] in ("abort", "timeout", "shutdown"):
                    try:
                        await cancel.wait()
                    finally:
                        if cancel.is_set():
                            aborted.set()
                    return "cancelled"
                if request["sessionId"] == "slow":
                    await asyncio.sleep(1.2)
                return "reject_once" if request["sessionId"] == "deny" else "allow_once"

            class Presenter:
                async def __call__(inner, request, cancel):
                    self.assertIsInstance(cancel, asyncio.Event)
                    return await present(request, cancel)

            failed_polls = set()

            async def transient(endpoint, identity, operation, timeout):
                reply = await rpc(endpoint, identity, operation, timeout)
                if operation["method"] == "approval_next" and (operation["active"] or reply["result"]["request"]):
                    active = bool(operation["active"])
                    if active not in failed_polls:
                        failed_polls.add(active)
                        raise AwError("ETIMEDOUT", unavailable=True)
                return reply

            self.enterContext(patch("aw_sdk.approval.rpc", transient))
            instance = Instance(
                endpoint=str(endpoint),
                target="app",
                availability="required",
                install=lambda _: True,
                capabilities={
                    "adapter": "sdk",
                    "version": "aw-hook-source/v1",
                    "entrypoint": "application",
                    "post_permission": True,
                    "events": {
                        "tool.before": ["block", "replace_input"],
                        "permission.request": ["block"],
                    },
                },
                on_approval_requested=Presenter(),
            )
            try:
                await instance.connect()
                task = await instance.task()

                async def emit(event, session, name="Shell"):
                    return await task.emit(
                        event,
                        {
                            "session_id": session,
                            "call_id": session,
                            "name": name,
                            "input": {"command": "raw:date"},
                            "cwd": None,
                        },
                    )

                result = await emit("tool.before", "slow")
                self.assertEqual(result["updated_input"], {"command": "safe:date"})
                self.assertEqual(await emit("permission.request", "unselected", "Read"),
                                 {"decision": "continue", "coverage": "not_configured"})
                for invalid in ({"n": 2**64}, {1: "integer key"}):
                    with self.assertRaisesRegex(AwError, "approval_input_not_lossless"):
                        await task.emit("permission.request", {"name": "Shell", "input": invalid})
                self.assertEqual(failed_polls, {False, True})
                self.assertEqual(len(seen), 1)
                self.assertEqual(seen[-1]["reasonCode"], "confirm_tool")
                self.assertEqual(
                    await emit("permission.request", "native"),
                    {"decision": "continue", "coverage": "checked"},
                )
                self.assertEqual(
                    (await emit("tool.before", "deny"))["reason_code"],
                    "approval_rejected",
                )
                self.assertEqual(
                    [r["op"] for r in read_provider_log(log)],
                    ["approval", "rewrite", "approval"],
                )
                raw = '{ "values": [-0, 1.0, 1e2, 1000.5, true], "id":9007199254740993 }'
                payload = {"session_id": "values", "call_id": "values", "name": "Shell"}
                reply = await task.emit("permission.request", {
                    **payload, "raw_input_json": raw,
                    "input": {"id": 9007199254740993, "values": [0, 1, 100, 1000.5, True]},
                })
                self.assertEqual(reply, {"decision": "continue", "coverage": "checked"})
                self.assertEqual(seen[-1]["toolCall"]["rawInputJson"], raw)
                presented = len(seen)
                for token, projected in (("true", 1), ("1.0000000000000001", 1.0),
                                         ("9007199254740993", 9007199254740992), ("1e-400", 0)):
                    with self.assertRaisesRegex(AwError, "approval_input_mismatch"):
                        await task.emit("permission.request", {
                            **payload, "session_id": "loss-" + token, "raw_input_json": '{"values":[' + token + ']}',
                            "input": {"values": [projected]},
                        })
                self.assertEqual(len(seen), presented)
                self.assertEqual(
                    (await emit("permission.request", "timeout"))["reason_code"],
                    "approval_expired",
                )
                await asyncio.wait_for(aborted.wait(), 2)
                shown.clear()
                aborted.clear()
                caller = asyncio.create_task(emit("permission.request", "abort"))
                await asyncio.wait_for(shown.wait(), 2)
                caller.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await caller
                await asyncio.wait_for(aborted.wait(), 2)
                shown.clear()
                aborted.clear()
                closing = asyncio.create_task(emit("permission.request", "shutdown"))
                await asyncio.wait_for(shown.wait(), 2)
                await instance.close()
                await asyncio.wait_for(aborted.wait(), 2)
                (result,) = await asyncio.gather(closing, return_exceptions=True)
                self.assertTrue(
                    isinstance(result, Exception) or result["decision"] == "block"
                )
            finally:
                try:
                    await instance.close()
                finally:
                    stop_service(process)
