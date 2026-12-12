"""Run the Kimi command example against a real AW Service with synthetic stdin."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from test_source_mutation import stop_service

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/kimi_pre_tool.py"
CALLBACK = {
    "hook_event_name": "PreToolUse",
    "client_type": "kimi_code_cli",
    "session_id": "session_1",
    "tool_call_id": "call_1",
    "tool_name": "Read",
    "tool_input": {"path": "sample.txt"},
    "session_title": "private title",
}
PROVIDER = r"""import json, sys
request = json.load(sys.stdin)
out = {k:request[k] for k in ("api_version", "request_id")}
out["status"] = "ok"
if request["method"] == "describe":
    out["operations"] = [{"name":"record", "events":["tool.before"], "effects":["observe","block"]}]
elif request["method"] == "invoke":
    with open(sys.argv[1], "a") as log:
        log.write(json.dumps(request["event"]) + "\n")
    out.update(input_digest=request["input_digest"], effects=[])
print(json.dumps(out))
"""


def start_service(
    root: Path, *, enforce: bool = False
) -> tuple[subprocess.Popen, Path]:
    state = root / "state"
    state.mkdir(mode=0o700)
    provider = root / "observer.py"
    provider.write_text(PROVIDER)
    step = {
        "id": "record",
        "provider": "observer",
        "operation": "record",
        "effects": ["block"] if enforce else ["observe"],
        "on_error": "block" if enforce else "report",
    }
    config = {
        "apiVersion": "aw/v1alpha1",
        "kind": "AWConfiguration",
        "metadata": {"name": "kimi-example"},
        "spec": {
            "daemon": {
                "startup": "external",
                "endpoint": "auto",
                "state_dir": str(state),
            },
            "execution": {"guarantee": "native_hook", "default_event_budget_ms": 3000},
            "audit": {"enabled": True, "payload": "metadata_only"},
            "agents": {"app": {"adapter": "sdk", "argv": ["/bin/true"]}},
            "providers": {
                "observer": {
                    "protocol": "aw-provider/v1alpha2",
                    "transport": {
                        "type": "stdio",
                        "location": "agent",
                        "argv": [
                            sys.executable,
                            str(provider),
                            str(root / "events.jsonl"),
                        ],
                    },
                    "timeout_ms": 2000,
                    "max_output_bytes": 4096,
                    "config": {},
                }
            },
            "events": {
                "tool.before": {"enabled": True, "required": True, "steps": [step]}
            },
        },
    }
    path = root / "aw.json"
    path.write_text(json.dumps(config))
    endpoint = state / "aw.sock"
    with (root / "service.log").open("wb") as log:
        process = subprocess.Popen(
            [
                os.environ["AW_TEST_BINARY"],
                "service",
                "serve",
                "--config",
                str(path),
                "--state-dir",
                str(state),
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    deadline = time.monotonic() + 10
    while not endpoint.exists():
        if process.poll() is not None or time.monotonic() > deadline:
            stop_service(process)
            raise RuntimeError((root / "service.log").read_text())
        time.sleep(0.01)
    return process, endpoint


def run_hook(endpoint: Path, payload: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(EXAMPLE), str(endpoint)],
        input=json.dumps(payload),
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )


@unittest.skipUnless("AW_TEST_BINARY" in os.environ, "requires AW_TEST_BINARY")
class KimiExampleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="kimi-aw-"))
        )

    def test_only_native_tool_requests_reach_the_provider(self) -> None:
        process, endpoint = start_service(self.root)
        self.addCleanup(stop_service, process)
        for change in (
            {"hook_event_name": "PostToolUse"},
            {"tool_input": []},
            {"tool_input": {"path": "a" * 1024 * 1024}},
            {"session_id": None},
            {"tool_call_id": ""},
            {"client_type": "other"},
        ):
            result = run_hook(endpoint, {**CALLBACK, **change})
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("private title", result.stderr)
        for session in ("session_1", "session_2"):
            result = run_hook(endpoint, {**CALLBACK, "session_id": session})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")
        lines = (self.root / "events.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        for index, line in enumerate(lines, 1):
            event = json.loads(line)
            self.assertEqual(event["name"], "tool.before")
            self.assertEqual(event["session_id"], f"session_{index}")
            self.assertEqual(event["tool"]["name"], "Read")
            self.assertEqual(event["tool"]["call_id"], "call_1")
            self.assertEqual(event["tool"]["input"], CALLBACK["tool_input"])
            self.assertNotIn("private title", line)

    def test_missing_service_reports_without_blocking_the_tool(self) -> None:
        result = run_hook(self.root / "unavailable.sock", CALLBACK)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("sample.txt", result.stderr)

    def test_blocking_policy_is_not_admitted(self) -> None:
        process, endpoint = start_service(self.root, enforce=True)
        self.addCleanup(stop_service, process)
        result = run_hook(endpoint, CALLBACK)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertFalse((self.root / "events.jsonl").exists())
