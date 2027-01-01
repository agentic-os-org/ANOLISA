"""Layer 1 LanguageSource mutation, withholding, strict isolation and byte-budget tests."""

from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from enum import IntEnum, StrEnum
import inspect
import os
from pathlib import Path
import tempfile
import unittest

from aw_sdk.sources import (
    LanguageSource,
    SourceDenied,
    SourceResultWithheld,
    confirm_source_routes,
    source_capabilities,
)
from aw_sdk.transport import AwError
from service_fixture import mutation_service
from source_fixture import read_provider_log


class CapabilityTests(unittest.TestCase):
    def test_opt_in_capabilities_and_lifecycle_compatibility(self) -> None:
        base = source_capabilities(["tool.before", "tool.after"])
        self.assertNotIn("failure_actions", base)
        self.assertFalse(confirm_source_routes(base, {"hooks": [{"event": "tool.before", "replace_input": True}]}))
        self.assertFalse(confirm_source_routes(base, {"hooks": [{"event": "tool.after", "replace_result": True}]}))
        self.assertFalse(confirm_source_routes(base, {"hooks": [{"event": "tool.after", "on_error": "withhold_result"}]}))

        full = source_capabilities(
            ["session.start", "turn.stop", "session.end", "input.submit", "tool.before", "tool.after"],
            replace_input=True,
            replace_result=True,
            withhold_result=True,
        )
        self.assertEqual(full["events"]["session.start"], ["observe"])
        self.assertEqual(full["events"]["turn.stop"], ["observe", "block"])
        self.assertEqual(full["events"]["session.end"], ["observe"])
        self.assertIn("replace_input", full["events"]["tool.before"])
        self.assertIn("replace_result", full["events"]["tool.after"])
        self.assertEqual(full["failure_actions"], {"tool.after": ["withhold_result"]})
        self.assertTrue(
            confirm_source_routes(
                full,
                {
                    "hooks": [
                        {"event": "session.start"},
                        {"event": "turn.stop"},
                        {"event": "tool.before", "replace_input": True},
                        {"event": "tool.after", "replace_result": True, "on_error": "withhold_result"},
                    ]
                },
            )
        )
        with self.assertRaisesRegex(AwError, "^semantic_event_unavailable$"):
            source_capabilities(["tool.after"], replace_input=True)
        with self.assertRaisesRegex(AwError, "^semantic_event_unavailable$"):
            source_capabilities(["tool.before"], withhold_result=True)


@unittest.skipUnless("AW_TEST_BINARY" in os.environ, "requires AW_TEST_BINARY")
class LanguageSourceMutationTests(unittest.IsolatedAsyncioTestCase):
    async def test_chained_result_adoption(self) -> None:
        writer = {"provider": "p", "effects": ["replace_result"]}
        mandatory = {"assurance": "enforce", "on_error": "withhold_result"}
        for mask, check in [
            ({"assurance": "best_effort", "on_error": "report"}, mandatory),
            (mandatory, {"on_error": "report"}),
        ]:
            steps = [
                {**writer, "id": "mask", "operation": "filter", **mask},
                {**writer, "id": "check", "operation": "verify", **check},
            ]
            with self.subTest(check=check), tempfile.TemporaryDirectory(dir="/tmp") as tmp:
                async with mutation_service(Path(tmp), after_steps=steps) as (endpoint, log):
                    async with LanguageSource.create(
                        endpoint=str(endpoint), target="app", availability="required",
                        replace_input=True, replace_result=True, withhold_result=True,
                    ) as source, source.session() as session:
                        if check["on_error"] == "report":
                            read = session.wrap_tool(lambda _: "SECRET", name="read")
                            expected = "[REDACTED]"
                            self.assertEqual(await read({"fail": True}), expected)
                        else:
                            read = session.wrap_tool(
                                lambda _: {"stdout": "SECRET", "output": "SECRET"}, name="read"
                            )
                            expected = {"stdout": "[REDACTED]", "output": "SECRET"}
                            with self.assertRaises(SourceResultWithheld):
                                await read({})
                        calls = [e for e in read_provider_log(log) if e["event"] == "tool.after"]
                        self.assertEqual([e["op"] for e in calls], ["filter", "verify"])
                        self.assertEqual(calls[-1]["result"], expected)

    async def test_stream_buffering_follows_each_writer_in_either_order(self) -> None:
        writer = {"provider": "p", "operation": "filter", "effects": ["replace_result"]}
        read = {**writer, "id": "read", "match": {"tools": ["native:sdk:read"]},
                "assurance": "best_effort", "on_error": "report"}
        write = {**writer, "id": "write", "match": {"tools": ["native:sdk:write"]},
                 "assurance": "enforce", "on_error": "withhold_result"}

        def stream(_: dict) -> Iterator[str]:
            yield "data"

        for steps in ([read, write], [write, read]):
            with self.subTest(first=steps[0]["id"]), tempfile.TemporaryDirectory(dir="/tmp") as tmp:
                async with mutation_service(Path(tmp), after_steps=steps) as (endpoint, _):
                    async with LanguageSource.create(
                        endpoint=str(endpoint), target="app", availability="required",
                        replace_input=True, replace_result=True, withhold_result=True,
                    ) as source, source.session() as session:
                        result = await session.wrap_tool(stream, name="read")({})
                        self.assertEqual(list(result), ["data"])
                        read_text = session.wrap_tool(lambda _: "SECRET", name="read")
                        self.assertEqual(await read_text({}), "[REDACTED]")
                        with self.assertRaisesRegex(AwError, "^source_stream_withhold_requires_buffering$"):
                            await session.wrap_tool(stream, name="write")({})

    async def test_rewritten_input_matches_json_projection(self) -> None:
        class Level(IntEnum):
            ONE = 1

        class Mode(StrEnum):
            ENABLED = "enabled"

        with tempfile.TemporaryDirectory(prefix="awp-", dir="/tmp") as tmp:
            async with mutation_service(Path(tmp)) as (endpoint, _):
                async with LanguageSource.create(
                    endpoint=str(endpoint),
                    target="app",
                    availability="required",
                    replace_input=True,
                    replace_result=True,
                    withhold_result=True,
                ) as source:
                    async with source.session(session_id="py-rewrite-types") as session:
                        executed: list[dict[str, object]] = []

                        async def tool(args: dict[str, object]) -> None:
                            executed.append(args)

                        for approved, rebuilt in ((False, 0), (True, 1), (1, 1.0), (-0.0, 0.0)):
                            with self.subTest(approved=approved, rebuilt=rebuilt):
                                wrapped = session.wrap_tool(
                                    tool,
                                    apply_input=lambda updated, _args, _kwargs, wrong=rebuilt: (
                                        ({**updated, "options": [{"enabled": wrong}]},),
                                        {},
                                    ),
                                )
                                with self.assertRaisesRegex(
                                    AwError, "^source_input_replace_mismatch$"
                                ):
                                    await wrapped(
                                        {"command": "raw:types", "options": [{"enabled": approved}]}
                                    )
                        self.assertEqual(executed, [])

                        with_enums = session.wrap_tool(
                            tool,
                            apply_input=lambda updated, _args, _kwargs: (
                                (
                                    {
                                        "mode": Mode(updated["mode"]),
                                        "level": Level(updated["level"]),
                                        "command": updated["command"],
                                    },
                                ),
                                {},
                            ),
                            snapshot_arg=deepcopy,
                        )
                        await with_enums({"command": "raw:types", "level": 1, "mode": "enabled"})
                        self.assertEqual(len(executed), 1)
                        self.assertEqual(executed[0]["command"], "safe:types")
                        self.assertIs(executed[0]["level"], Level.ONE)
                        self.assertIs(executed[0]["mode"], Mode.ENABLED)

    async def test_rewrite_withhold_and_streaming_boundaries(self) -> None:
        with tempfile.TemporaryDirectory(prefix="awp-", dir="/tmp") as tmp:
            async with mutation_service(Path(tmp)) as (endpoint, _):
                async with LanguageSource.create(
                    endpoint=str(endpoint),
                    target="app",
                    availability="required",
                    replace_input=True,
                    replace_result=True,
                    withhold_result=True,
                ) as source:
                    async with source.session(session_id="py-layer1") as session:
                        executed: list[str] = []

                        async def shell(args: dict) -> str:
                            executed.append(args["command"])
                            return f"out:{args['command']}"

                        wrapped = session.wrap_tool(shell, name="shell")
                        self.assertEqual(await wrapped({"command": "raw:hello"}), "out:safe:hello")
                        self.assertEqual(executed, ["safe:hello"])

                        with self.assertRaises(SourceDenied) as denied:
                            await wrapped({"command": "rewrite-to-deny"})
                        self.assertEqual(denied.exception.event, "tool.before")
                        self.assertEqual(executed, ["safe:hello"])

                        self.assertEqual(await wrapped({"command": "SECRET"}), "out:[REDACTED]")

                        async def struct_tool(args: dict) -> dict:
                            return {"stdout": f"data:{args['command']}", "exit_code": 0}

                        wrapped_struct = session.wrap_tool(struct_tool, name="struct")
                        self.assertEqual(
                            await wrapped_struct({"command": "SECRET"}),
                            {"stdout": "data:[REDACTED]", "exit_code": 0},
                        )

                        with self.assertRaises(SourceResultWithheld) as withheld:
                            await wrapped({"command": "FAULT"})
                        self.assertTrue(withheld.exception.tool_executed)
                        self.assertNotIn("FAULT", str(withheld.exception))

                        class Req:
                            def __init__(self, command: str) -> None:
                                self.command = command

                        async def obj_tool(req: Req) -> str:
                            return req.command

                        no_apply = session.wrap_tool(
                            obj_tool,
                            name="obj",
                            extract_input=lambda r: {"command": r.command},
                            snapshot_arg=lambda r: Req(r.command),
                        )
                        with self.assertRaisesRegex(AwError, "^source_input_replace_unsupported$"):
                            await no_apply(Req("raw:bad"))

                        with_apply = session.wrap_tool(
                            obj_tool,
                            name="obj",
                            extract_input=lambda r: {"command": r.command},
                            apply_input=lambda u, _a, _k: ((Req(u["command"]),), {}),
                            snapshot_arg=lambda r: Req(r.command),
                        )
                        self.assertEqual(await with_apply(Req("raw:ok")), "safe:ok")

                        stream_runs = 0

                        async def stream_tool(args: dict):
                            nonlocal stream_runs
                            stream_runs += 1
                            yield f"chunk:{args['command']}"

                        unbuffered = session.wrap_tool(stream_tool, name="stream")
                        with self.assertRaisesRegex(AwError, "^source_stream_withhold_requires_buffering$"):
                            _ = [c async for c in unbuffered({"command": "ok"})]
                        self.assertEqual(stream_runs, 0)

                        buffered = session.wrap_tool(
                            stream_tool,
                            name="stream",
                            buffer_stream=True,
                            extract_result=lambda chunks: "\n".join(chunks),
                            apply_result=lambda _orig, rep: rep.split("\n"),
                        )
                        self.assertEqual(
                            [c async for c in buffered({"command": "SECRET"})],
                            ["chunk:[REDACTED]"],
                        )
                        leaked: list[str] = []
                        with self.assertRaises(SourceResultWithheld):
                            async for chunk in buffered({"command": "FAULT"}):
                                leaked.append(chunk)
                        self.assertEqual(leaked, [])

    async def test_strict_isolation_lazy_iterators_and_unified_extract_byte_budget(self) -> None:
        with tempfile.TemporaryDirectory(prefix="awp-h-", dir="/tmp") as tmp:
            async with mutation_service(Path(tmp)) as (endpoint, log_path):
                async with LanguageSource.create(
                    endpoint=str(endpoint),
                    target="app",
                    availability="required",
                    replace_input=True,
                    replace_result=True,
                    withhold_result=True,
                ) as source:
                    async with source.session(session_id="py-hard") as session:
                        # 1) Producer reusing one mutable dict across async stream yields + finally.
                        shared = {"v": -1}

                        async def reusing_stream(_args: dict[str, str]):
                            try:
                                for i in range(3):
                                    shared["v"] = i
                                    yield shared
                            finally:
                                shared["v"] = 999

                        wrapped_stream = session.wrap_tool(
                            reusing_stream, name="reusing", buffer_stream=True
                        )
                        seen = [item async for item in wrapped_stream({"command": "ok"})]
                        self.assertEqual(seen, [{"v": 0}, {"v": 1}, {"v": 2}])

                        # 2) Normal tool returning a mutable dict mutated later.
                        holder: dict[str, object] = {}

                        async def mutable_tool(_args: dict[str, str]):
                            payload = {"text": "clean", "nested": [1, 2]}
                            holder["ref"] = payload
                            return payload

                        got = await session.wrap_tool(mutable_tool, name="mut")({"command": "ok"})
                        holder["ref"]["text"] = "TAMPERED"  # type: ignore[index]
                        holder["ref"]["nested"].append(99)  # type: ignore[union-attr]
                        self.assertEqual(got, {"text": "clean", "nested": [1, 2]})

                        # 3) Dynamic lazy iterator / sync generator on strict route.
                        gen_closed = 0

                        def lazy_gen(_args: dict[str, str]):
                            nonlocal gen_closed
                            d = {"n": 0}
                            try:
                                for i in (1, 2):
                                    d["n"] = i
                                    yield d
                            finally:
                                d["n"] = 999
                                gen_closed += 1

                        started = 0

                        def sync_gen_fn(_args: dict[str, str]):
                            nonlocal started
                            started += 1
                            yield "part"

                        with self.assertRaises(AwError) as ctx:
                            await session.wrap_tool(sync_gen_fn, name="sgen")({"command": "ok"})
                        self.assertEqual(
                            ctx.exception.code, "source_stream_withhold_requires_buffering"
                        )
                        self.assertEqual(started, 0)

                        created_gens: list[object] = []

                        def returns_lazy(args: dict[str, str]):
                            g = lazy_gen(args)
                            created_gens.append(g)
                            return g

                        with self.assertRaises(AwError) as ctx:
                            await session.wrap_tool(returns_lazy, name="lazy")({"command": "ok"})
                        self.assertEqual(
                            ctx.exception.code, "source_stream_withhold_requires_buffering"
                        )
                        self.assertTrue(getattr(ctx.exception, "tool_executed", False))
                        self.assertEqual(inspect.getgeneratorstate(created_gens[-1]), "GEN_CLOSED")

                        buffered_iter = await session.wrap_tool(
                            returns_lazy, name="lazy_buf", buffer_stream=True
                        )({"command": "ok"})
                        self.assertEqual(list(buffered_iter), [{"n": 1}, {"n": 2}])
                        self.assertEqual(gen_closed, 1)

                        # 4) Exact JSON array byte boundary, single-chunk & multi-chunk overflow.
                        closed_count = 0

                        async def sized_stream(args: dict[str, object]):
                            nonlocal closed_count
                            try:
                                for chunk in args["chunks"]:  # type: ignore[index]
                                    yield chunk
                            finally:
                                closed_count += 1

                        # '["abcd","efgh"]' is 15 UTF-8 JSON bytes (exact boundary).
                        exact = session.wrap_tool(
                            sized_stream,
                            name="sized",
                            buffer_stream=True,
                            max_stream_bytes=15,
                        )
                        out = [c async for c in exact({"chunks": ["abcd", "efgh"]})]
                        self.assertEqual(out, ["abcd", "efgh"])

                        received: list[object] = []
                        before_closed = closed_count
                        with self.assertRaises(AwError) as ctx:
                            async for c in exact({"chunks": ["123456789012"]}):
                                received.append(c)
                        self.assertEqual(ctx.exception.code, "source_stream_result_too_large")
                        self.assertTrue(getattr(ctx.exception, "tool_executed", False))
                        self.assertEqual(received, [])
                        self.assertEqual(closed_count, before_closed + 1)

                        received.clear()
                        before_closed = closed_count
                        with self.assertRaises(AwError) as ctx:
                            async for c in exact({"chunks": ["abcd", "efgh", "x"]}):
                                received.append(c)
                        self.assertEqual(ctx.exception.code, "source_stream_result_too_large")
                        self.assertTrue(getattr(ctx.exception, "tool_executed", False))
                        self.assertEqual(received, [])
                        self.assertEqual(closed_count, before_closed + 1)

                        # 5) P1: Small plain JSON object extracted into oversized audited payload
                        #    must fail closed under the same max_stream_bytes budget, evaluate
                        #    extract_result exactly once, deliver zero chunks and not call tool.after.
                        extract_calls = 0

                        def expand_payload(chunks: list[dict[str, int]]) -> str:
                            nonlocal extract_calls
                            extract_calls += 1
                            return "x" * 10000

                        before_after_logs = [
                            e for e in read_provider_log(log_path) if e["event"] == "tool.after"
                        ]
                        expanded_async = session.wrap_tool(
                            sized_stream,
                            name="expand_async",
                            buffer_stream=True,
                            max_stream_bytes=64,
                            extract_result=expand_payload,
                        )
                        leaked_async: list[object] = []
                        with self.assertRaises(AwError) as ctx:
                            async for c in expanded_async({"chunks": [{"k": 1}]}):
                                leaked_async.append(c)
                        self.assertEqual(ctx.exception.code, "source_stream_result_too_large")
                        self.assertTrue(getattr(ctx.exception, "tool_executed", False))
                        self.assertEqual(leaked_async, [])
                        self.assertEqual(extract_calls, 1)

                        def small_sync_gen(_args: dict[str, str]):
                            yield {"k": 1}

                        extract_calls = 0
                        expanded_sync = session.wrap_tool(
                            small_sync_gen,
                            name="expand_sync",
                            buffer_stream=True,
                            max_stream_bytes=64,
                            extract_result=expand_payload,
                        )
                        with self.assertRaises(AwError) as ctx:
                            await expanded_sync({"command": "ok"})
                        self.assertEqual(ctx.exception.code, "source_stream_result_too_large")
                        self.assertTrue(getattr(ctx.exception, "tool_executed", False))
                        self.assertEqual(extract_calls, 1)

                        after_logs = [
                            e for e in read_provider_log(log_path) if e["event"] == "tool.after"
                        ]
                        self.assertEqual(len(after_logs), len(before_after_logs))

                        # 6) P1: extract_result mutating its argument cannot tamper with delivered chunks.
                        extract_calls = 0

                        def mutating_extract(chunks: list[dict[str, str]]) -> str:
                            nonlocal extract_calls
                            extract_calls += 1
                            text = chunks[0]["v"]
                            chunks[0]["v"] = "MUTATED_BY_EXTRACTOR"
                            return text

                        isolated_extract = session.wrap_tool(
                            sized_stream,
                            name="mut_ext",
                            buffer_stream=True,
                            max_stream_bytes=128,
                            extract_result=mutating_extract,
                        )
                        self.assertEqual(
                            [c async for c in isolated_extract({"chunks": [{"v": "clean"}]})],
                            [{"v": "clean"}],
                        )
                        self.assertEqual(extract_calls, 1)

                        # 7) P1: Unmeterably opaque custom types are rejected on strict routes
                        #    even when extract_result (or opaque snapshot_result) is supplied.
                        class BigBox:
                            def __init__(self, data: str) -> None:
                                self.data = data

                            def __str__(self) -> str:
                                return "Box"

                        async def opaque_normal(_args: dict[str, str]):
                            return BigBox("x" * 10000)

                        async def opaque_async_stream(_args: dict[str, str]):
                            yield BigBox("x" * 10000)

                        def opaque_sync_stream(_args: dict[str, str]):
                            yield BigBox("x" * 10000)

                        for fn_name, fn, extra in [
                            ("op_plain", opaque_normal, {}),
                            ("op_ext", opaque_normal, {"extract_result": lambda b: b.data}),
                            (
                                "op_sync",
                                opaque_sync_stream,
                                {
                                    "buffer_stream": True,
                                    "max_stream_bytes": 64,
                                    "extract_result": lambda bs: "".join(b.data for b in bs),
                                },
                            ),
                            (
                                "op_sync_snap",
                                opaque_sync_stream,
                                {
                                    "buffer_stream": True,
                                    "max_stream_bytes": 64,
                                    "snapshot_result": lambda b: BigBox(b.data),
                                    "extract_result": lambda bs: "".join(b.data for b in bs),
                                },
                            ),
                        ]:
                            with self.assertRaises(AwError, msg=fn_name) as ctx:
                                await session.wrap_tool(fn, name=fn_name, **extra)({"command": "ok"})
                            self.assertEqual(ctx.exception.code, "source_result_isolation_required")
                            self.assertTrue(getattr(ctx.exception, "tool_executed", False))

                        for fn_name, extra in [
                            (
                                "op_astream",
                                {
                                    "buffer_stream": True,
                                    "max_stream_bytes": 64,
                                    "extract_result": lambda bs: "".join(b.data for b in bs),
                                },
                            ),
                            (
                                "op_astream_snap",
                                {
                                    "buffer_stream": True,
                                    "max_stream_bytes": 64,
                                    "snapshot_result": lambda b: BigBox(b.data),
                                    "extract_result": lambda bs: "".join(b.data for b in bs),
                                },
                            ),
                        ]:
                            wrapped_op = session.wrap_tool(opaque_async_stream, name=fn_name, **extra)
                            with self.assertRaises(AwError, msg=fn_name) as ctx:
                                _ = [c async for c in wrapped_op({"command": "ok"})]
                            self.assertEqual(ctx.exception.code, "source_result_isolation_required")
                            self.assertTrue(getattr(ctx.exception, "tool_executed", False))

                    # 8) P2: Sync strict replay stops on session.close() after first chunk
                    #    for both sync generator functions and dynamic sync iterators.
                    for label, as_dynamic in (("sync_gen", False), ("dynamic_iter", True)):
                        cleaned = 0

                        def close_sync_gen(_args: dict[str, str]):
                            nonlocal cleaned
                            try:
                                yield {"part": 1}
                                yield {"part": 2}
                            finally:
                                cleaned += 1

                        def returns_dynamic_iter(args: dict[str, str]):
                            return close_sync_gen(args)

                        tool_fn = returns_dynamic_iter if as_dynamic else close_sync_gen
                        close_session = source.session(session_id=f"py-close-{label}")
                        try:
                            after_before = len(
                                [e for e in read_provider_log(log_path) if e["event"] == "tool.after"]
                            )
                            wrapped_close = close_session.wrap_tool(
                                tool_fn, name=f"close_{label}", buffer_stream=True
                            )
                            replay = await wrapped_close({"command": "ok"})
                            self.assertEqual(cleaned, 1)
                            after_buffered = len(
                                [e for e in read_provider_log(log_path) if e["event"] == "tool.after"]
                            )
                            self.assertEqual(after_buffered, after_before + 1)
                            self.assertEqual(next(replay), {"part": 1})
                            await close_session.close()
                            with self.assertRaises(AwError, msg=label) as ctx:
                                next(replay)
                            self.assertEqual(ctx.exception.code, "source_session_closed")
                            self.assertTrue(getattr(ctx.exception, "tool_executed", False))
                            self.assertIsNone(next(replay, None))
                            self.assertEqual(cleaned, 1)
                            after_closed = len(
                                [e for e in read_provider_log(log_path) if e["event"] == "tool.after"]
                            )
                            self.assertEqual(after_closed, after_before + 1)
                        finally:
                            await close_session.close()


if __name__ == "__main__":
    unittest.main()
