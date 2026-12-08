"""AW policy and stdio Provider for the QwenPaw approval fixture."""

import asyncio
import json
from pathlib import Path
import sys


def model_arguments(key, raw):
    """Pair model text with the arguments expected at native dispatch."""
    if key == "ordinary-empty":
        return "", {}
    if key in ("ordinary-repaired", "tool-repaired"):
        return '{"integer":"42","value":1,}', {"integer": 42, "value": 1}
    if key in ("mixed-block", "tool-coerced"):
        return '{"integer":"42","value":1}', {"integer": 42, "value": 1}
    if key.endswith("rounded"):
        raw = raw.replace("1000.5", "1.0000000000000001")
    if key in ("ordinary-unselected", "driver-no-gate"):
        raw = raw.replace("1000.5", "0.1")
    return raw, json.loads(raw)


def provider():
    request = json.load(sys.stdin)
    reply = dict(api_version="aw-provider/v1alpha1", request_id=request["request_id"], status="ok")
    if request["method"] == "describe":
        reply["operations"] = [
            {"name": name, "events": ["tool.before"], "effects": [effect]}
            for name, effect in (("review", "ask"), ("observe", "observe"), ("deny", "block"))
        ]
    elif request["method"] == "invoke":
        effects = []
        if request["operation"] == "review":
            effects.append(dict(type="ask", reason_code="review_tool", text="Review ordinary tool"))
        elif request["operation"] == "deny" and request["event"]["tool"]["input"]["integer"] == 42:
            effects.append(dict(type="block", reason_code="tool_denied"))
        reply.update(input_digest=request["input_digest"], effects=effects)
    print(json.dumps(reply))


def config(root):
    return {
        "apiVersion": "aw/v1alpha1",
        "kind": "AWConfiguration",
        "metadata": {"name": "approvals"},
        "spec": {
            "daemon": {"startup": "external", "endpoint": "auto", "state_dir": str(root / "s")},
            "execution": {"guarantee": "native_hook", "default_event_budget_ms": 5000},
            "audit": {"enabled": True, "payload": "metadata_only"},
            "agents": {"app": {"adapter": "qwenpaw", "argv": [sys.executable]}},
            "providers": {
                "p": {
                    "protocol": "aw-provider/v1alpha1",
                    "transport": {
                        "type": "stdio",
                        "location": "agent",
                        "argv": [sys.executable, str(Path(__file__).resolve())],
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
                    "approval_timeout_ms": 1500,
                    "steps": [
                        {
                            "id": "review",
                            "match": {"tools": ["native:qwenpaw:record"]},
                            "provider": "p",
                            "operation": "review",
                            "effects": ["ask"],
                            "on_error": "block",
                        }
                    ],
                },
                "permission.request": {
                    "match": {
                        "tools": ["native:qwenpaw:fixture__record", "native:qwenpaw:ordinary"]
                    },
                    "enabled": True,
                    "required": True,
                    "approval_timeout_ms": 1500,
                    "steps": [],
                },
            },
        },
    }


def routing_config(root, mixed):
    document = config(root)
    before = document["spec"]["events"]["tool.before"]
    review = dict(before["steps"][0], match={"tools": ["native:qwenpaw:unused"]})
    observer = dict(review, operation="observe", effects=["observe"], mode="shadow")
    record = dict(observer, id="record", match={"tools": ["native:qwenpaw:record"]})
    before["steps"] = [dict(observer, id="unused"), record]
    if mixed:
        before["steps"] = [
            review,
            dict(
                review,
                id="deny",
                operation="deny",
                effects=["block"],
                match={"tools": ["native:qwenpaw:ordinary"]},
            ),
            dict(observer, id="all", match={"tools": ["native:qwenpaw:*"]}),
        ]
    return document


async def check_shadow(key, journal, previous):
    if key == "shadow-unrelated":
        assert set(journal.glob("*.jsonl")) == previous
        return
    # A reply can finish before the asynchronous shadow. Keep its Scope open
    # until Service records the result, including skipped selectors.
    expected = {
        "shadow-record": {"unused": "skipped", "record": "provider"},
        "mixed-shadow": {"all": "provider"},
        "mixed-block": {"all": "provider"},
    }[key]
    async with asyncio.timeout(4):
        while True:
            for path in set(journal.glob("*.jsonl")) - previous:
                lines = path.read_text().splitlines()
                if not lines or not lines[-1].endswith("}"):
                    continue
                if json.loads(lines[-1])["record"].get("phase") != "closed":
                    continue
                records = [json.loads(line)["record"] for line in lines]
                steps = [r for r in records if "step_trace" in r]
                assert all(
                    r["status"] == "ok" and r["step_trace"]["mode"] == "shadow" for r in steps
                ), steps
                assert {r["call"]["step_id"]: r["kind"] for r in steps} == expected, steps
                return
            await asyncio.sleep(0.02)


if __name__ == "__main__":
    provider()
