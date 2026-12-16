"""Check the arguments seen by a wrapped tool and its input policy."""

import unittest
from unittest.mock import AsyncMock

from aw_sdk import AwError
from aw_sdk._source_helpers import snapshot_input_arg
from source_fixture import fake_source


class SourceSnapshotTests(unittest.IsolatedAsyncioTestCase):
    def test_numeric_arguments_keep_their_identity(self) -> None:
        for value in (float("nan"), complex(1, 2)):
            self.assertIs(snapshot_input_arg(value, None), value)

    async def test_binary_arguments_require_a_snapshot(self) -> None:
        class SubBytes(bytes):
            pass

        handler = AsyncMock(return_value={"decision": "continue"})
        source, _ = fake_source(handler, events=["tool.before"])
        native = AsyncMock(return_value="ok")
        async with source.session() as session:
            for snapshot, blobs in (
                (None, (b"", b"\xff", bytearray(b"x"), memoryview(b"x"))),
                (lambda v: v, (b"\xff", SubBytes(b""), bytearray(b""))),
            ):
                wrapped = session.wrap_tool(native, name="read", snapshot_arg=snapshot)
                for blob in blobs:
                    with (
                        self.subTest(blob=blob, snapshot=snapshot),
                        self.assertRaisesRegex(
                            AwError, "source_input_snapshot_required"
                        ),
                    ):
                        await wrapped(blob=blob)
            handler.assert_not_called()
            native.assert_not_called()

    async def test_bytes_snapshot_and_plain_json_reach_the_tool(self) -> None:
        source, tasks = fake_source(
            AsyncMock(return_value={"decision": "continue"}), events=["tool.before"]
        )
        native = AsyncMock(return_value="ok")
        async with source.session() as session:
            wrapped = session.wrap_tool(native, name="read")
            args = dict(n=1.5, count=1, text="a", flag=True, opt=None, ids=[], data={})
            await wrapped(**args)
            native.assert_awaited_once_with(**args)
            self.assertEqual(tasks[0].events[0][1]["input"], args)

            wrapped = session.wrap_tool(
                native,
                name="read",
                snapshot_arg=lambda value: memoryview(value).tobytes(),
                extract_input=lambda blob: {"hex": blob.hex()},
            )
            for blob, expected in ((b"", ""), (b"\xff", "ff")):
                with self.subTest(blob=blob):
                    await wrapped(blob=blob)
                    native.assert_awaited_with(blob=blob)
                    if blob:
                        self.assertIsNot(native.await_args.kwargs["blob"], blob)
                    self.assertEqual(tasks[0].events[-1][1]["input"], {"hex": expected})
