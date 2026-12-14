"""Measure warm Python tool calls against the local SDK mutation fixture."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
from pathlib import Path
import sys
import tempfile
from time import perf_counter_ns
from unittest.mock import patch

from aw_sdk.profile_source import ProfileSource
from aw_sdk.sources import SourceDenied, SourceSession
from test_profile_eval import document, field
from test_profile_service import submit_target
from test_profile_source import MODULE, load_module, tool_target
from test_source_mutation import start_aw_service, stop_service

MODES = ("direct", "wrapper", "profile")
# One Scope records 256 observations. Each SDK path emits a before/after pair.
MAX_ROUNDS = 256 // 4
DISPATCH = [("tool.before", "rewrite"), ("tool.before", "guard"), ("tool.after", "filter")]


def check_rounds(samples: int, warmup: int) -> None:
    if samples < 1 or warmup < 0:
        raise ValueError("samples must be positive and warmup must be nonnegative")
    if samples + warmup > MAX_ROUNDS:
        raise ValueError(f"warmup plus samples must not exceed {MAX_ROUNDS} rounds per Scope")


def percentiles(values: list[int]) -> dict[str, int]:
    ordered = sorted(values)
    return {
        f"p{p}": ordered[math.ceil(len(ordered) * p / 100) - 1]
        for p in (50, 95)
    }


def summarize(rounds: list[dict[str, int]]) -> dict:
    summary = {}
    for mode in MODES:
        elapsed = [row[mode] for row in rounds]
        summary[mode] = {"latency_ns": percentiles(elapsed)}
        if mode != "direct":
            paired = [row[mode] - row["direct"] for row in rounds]
            summary[mode]["added_ns"] = percentiles(paired)
    return summary


async def compare(
    session: SourceSession,
    calls: dict,
    executed: list[str],
    log: Path,
    samples: int,
    warmup: int,
    observe_only: bool,
) -> dict:
    rounds = []
    offset = dispatches = denials = 0
    events = []
    emit = session.task.emit

    async def recorded(event, payload, **options):
        result = await emit(event, payload, **options)
        if result["coverage"] != "checked":
            raise RuntimeError(f"{event} was not checked")
        events.append(event)
        return result

    def verify(expected_events: list[str], expected_steps: list[tuple[str, str]]) -> None:
        nonlocal offset, dispatches
        if events != expected_events:
            raise RuntimeError(f"expected {expected_events}, received {events}")
        events.clear()
        if observe_only:
            if log.exists():
                raise RuntimeError("unexpected Provider log")
            return
        with log.open("rb") as stream:
            stream.seek(offset)
            entries = [json.loads(line) for line in stream]
            offset = stream.tell()
        actual = [(e["event"], e["op"]) for e in entries]
        if actual != expected_steps or any(e["tool"] != "run" for e in entries):
            raise RuntimeError(f"expected {expected_steps}, received {entries}")
        dispatches += len(entries)

    with patch.object(session.task, "emit", recorded):
        if not observe_only:
            for mode in ("wrapper", "profile"):
                try:
                    await calls[mode]({"command": "rewrite-to-deny"})
                except SourceDenied as error:
                    if error.event != "tool.before" or executed:
                        raise RuntimeError(f"{mode} failed to deny before execution") from error
                else:
                    raise RuntimeError(f"{mode} missed denial")
                verify(["tool.before"], DISPATCH[:2])
                denials += 1

        for index in range(-warmup, samples):
            row = {}
            # Rotate the first path and keep all three observations paired.
            start = index % len(MODES)
            for mode in MODES[start:] + MODES[:start]:
                executed.clear()
                payload = {"command": "raw:SECRET"}
                begin = perf_counter_ns()
                result = await calls[mode](payload)
                row[mode] = perf_counter_ns() - begin
                direct = mode == "direct"
                rewrite = not direct and not observe_only
                expected_input = "safe:SECRET" if rewrite else "raw:SECRET"
                expected_result = "safe:[REDACTED]" if rewrite else "raw:SECRET"
                if executed != [expected_input] or result != expected_result:
                    raise RuntimeError(f"{mode} tool invocation or delivery mismatch")
                verify([] if direct else ["tool.before", "tool.after"], DISPATCH if rewrite else [])
            if index >= 0:
                rounds.append(row)

    return {
        "verified_calls_per_mode": samples + warmup,
        "verified_denials": denials,
        "verified_provider_calls": dispatches,
        "summary": summarize(rounds),
        "rounds_ns": rounds,
    }


async def measure(root: Path, samples: int, warmup: int, observe_only: bool) -> dict:
    check_rounds(samples, warmup)
    executed = []

    async def run(payload: dict) -> str:
        executed.append(payload["command"])
        return payload["command"]

    async def prompt(text: str, session_id: str, turn_id: str) -> str:
        return text

    service, endpoint, log = start_aw_service(root, observe_only=observe_only)
    try:
        module = load_module()
        module.run, module.prompt = run, prompt
        spec = document(submit_target(), tool_target(result=field("result")))
        # Only the in-memory test package lacks distribution metadata.
        with patch("aw_sdk.profile_source.version", return_value="1.4"):
            profile = ProfileSource.for_deployment(spec, binding=None, availability="required")
        try:
            await profile.activate(endpoint=str(endpoint), target="app")
            async with profile.request() as session:
                calls = {
                    "direct": run,
                    "wrapper": session.wrap_tool(run, name="run"),
                    "profile": module.run,
                }
                report = await compare(session, calls, executed, log, samples, warmup, observe_only)
        finally:
            await profile.teardown()
        if module.run is not run:
            raise RuntimeError("profile did not restore the tool")
        return report
    finally:
        sys.modules.pop(MODULE, None)
        stop_service(service)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=50)
    parser.add_argument("--warmup", type=int, default=5)
    args = parser.parse_args()
    try:
        check_rounds(args.samples, args.warmup)
    except ValueError as error:
        parser.error(str(error))
    if not os.environ.get("AW_TEST_BINARY"):
        parser.error("set AW_TEST_BINARY to the local aw executable")
    report = {"samples_per_mode": args.samples, "warmup_per_mode": args.warmup}
    for policy in ("observe", "mutation"):
        with tempfile.TemporaryDirectory(prefix="aw-latency-", dir="/tmp") as tmp:
            report[policy] = asyncio.run(
                measure(Path(tmp), args.samples, args.warmup, policy == "observe")
            )
    print(json.dumps(report))


if __name__ == "__main__":
    main()
