"""Compare fresh native and AW application processes on the same runner."""

import json
import math
import os
import subprocess
from statistics import median

ENDPOINTS = {
    "pi": "createAgentSession",
    "deepseek-harness": "agent task ready",
    "codex": "thread/start",
    "hermes": "session.create",
    "qwenpaw": "first local model request",
    "qoder": "WarmQuery ready, admission prepared with AW",
}


def validate(sample, arm):
    ready, attach, session = (
        sample[key] for key in ("ready_ms", "attach_ms", "session_ms")
    )
    if arm == "native" and attach is not None:
        raise ValueError("Native samples must omit attachment time")
    wait = sample["pre_attach_wait_ms"]
    durations = [ready, session, wait]
    if arm == "aw":
        durations.append(attach)
    if not all(
        type(v) in (float, int) and math.isfinite(v) and v >= 0 for v in durations
    ):
        raise ValueError("Missing or invalid startup duration")
    if session + 1e-6 < ready + wait + (attach or 0):
        raise ValueError("Session preceded application readiness or attachment")


def summarize(name, pairs):
    def values(key):
        native = [pair["native"][key] for pair in pairs]
        aw = [pair["aw"][key] for pair in pairs]
        return [median(native), median(aw), median(a - b for a, b in zip(aw, native))]

    ready = values("ready_ms")
    session = values("session_ms")
    attach = median(pair["aw"]["attach_ms"] for pair in pairs)
    return (
        f"| {name} | {len(pairs)} | {ready[0]:.1f} | {ready[1]:.1f} | {ready[2]:+.1f} "
        f"| {attach:.1f} | {session[0]:.1f} | {session[1]:.1f} | {session[2]:+.1f} |"
    )


def measure(names, count, sample, output):
    report = {
        "commit": os.environ.get("GITHUB_SHA"),
        "image": os.environ.get("AW_SDK_IMAGE"),
        "pairs_requested": count,
        "frameworks": {},
    }
    rows = [
        "## Cold startup (ms)",
        "Medians across complete pairs. Each delta is the median of AW minus native within pairs. Session time includes readiness and attachment.",
        "",
        "| Framework | Pairs | Ready native | Ready AW | Ready Δ | Attach | Session native | Session AW | Session Δ |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    notes = []
    failed = False
    for name in names:
        pairs = []
        report["frameworks"][name] = {"endpoint": ENDPOINTS[name], "pairs": pairs}
        for index in range(count):
            order = ["native", "aw"] if index % 2 == 0 else ["aw", "native"]
            pair = {"order": order}
            pairs.append(pair)
            for arm in order:
                print(f"{name} pair {index + 1}/{count} {arm}", flush=True)
                try:
                    data = sample(name, arm)
                    validate(data, arm)
                    pair[arm] = data
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    TypeError,
                    RuntimeError,
                    subprocess.SubprocessError,
                ) as error:
                    print(f"{name} {arm} failed: {error}", flush=True)
                    pair["failed"] = arm
                    failed = True
                if "native" in pair and "aw" in pair:
                    pair["delta_ms"] = {
                        key: pair["aw"][key] - pair["native"][key]
                        for key in ("ready_ms", "session_ms")
                    }
                output.write_text(json.dumps(report, indent=2) + "\n")
                if "failed" in pair:
                    break
            if "failed" in pair:
                break
        if len(pairs) == count and all("delta_ms" in pair for pair in pairs):
            rows.append(summarize(name, pairs))
            if name == "qwenpaw":
                wait = median(pair["aw"]["pre_attach_wait_ms"] for pair in pairs)
                notes.append(
                    f"QwenPaw waited {wait:.1f} ms for the AW plugin after API readiness. "
                    "Session time includes this wait. Attachment starts after it."
                )
        else:
            rows.append(f"| {name} | Failed | — | — | — | — | — | — | — |")
    rows.extend(
        [
            "",
            *notes,
            "Fresh containers, one CPU and 2 GiB per sample. Setup and image pulls are outside the timer. Host page caches may persist.",
        ]
    )
    rows.extend(f"- {name}: {ENDPOINTS[name]}" for name in names)
    return failed, rows
