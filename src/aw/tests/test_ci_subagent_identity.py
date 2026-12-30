"""Offline contracts for the opt-in native subagent probe."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

from subagent_model import PROMPT, RESULTS, Model, agent_input
from subagent_probe import ProbeError, Record, check, project


def callbacks(host: str = "claude") -> list[Record]:
    records = []
    for index, token in enumerate(("A", "B")):
        result = "result-" + token
        parent = {"tool_name": "Agent"}
        if host == "claude":
            parent["tool_use_id"] = "toolu_" + token
            child = {"agent_id": f"child-{index}", "agent_type": "general-purpose"}
            launch = {"agentId": child["agent_id"], "status": "async_launched"}
            after = {**parent, "tool_response": launch}
            stop = {**child, "last_assistant_message": result}
        else:
            parent["tool_call_id"] = "call_" + token
            child = {"agent_name": "coder"}
            after = {**parent, "tool_output": f"agent_id: child-{index}"}
            stop = {**child, "response": result}
        for event, fields in (
            ("PreToolUse", parent),
            ("SubagentStart", child),
            ("PostToolUse", after),
            ("SubagentStop", stop),
        ):
            record = {"hook_event_name": event, "session_id": "s", **fields}
            records.append(project(host, record))
    return records


class SubagentIdentityTests(unittest.TestCase):
    def test_reordered_siblings_follow_native_ids(self) -> None:
        records = callbacks()
        order = [4, 0, 1, 5, 6, 2, 7, 3]
        result = check("claude", [records[i] for i in order])
        self.assertEqual(result["child_identity"], "linked")
        self.assertEqual(result["terminal_status"], "unknown")
        records[3]["result"], records[7]["result"] = RESULTS[::-1]
        with self.assertRaisesRegex(ProbeError, "wrong parent"):
            check("claude", records)

    def test_incomplete_duplicate_or_inconsistent_evidence_fails(self) -> None:
        for index, key, value in (
            (0, "tool", "other"),
            (0, "call", "toolu_B"),
            (1, "child", "child-1"),
            (2, "launched", "child-1"),
            (2, "launched", " "),
            (3, "result", "result-B"),
            (6, "call", "toolu_A"),
            (7, "session", "another"),
            (7, "child", ""),
            (7, "role", "other"),
        ):
            with self.subTest(index=index, key=key, value=value):
                records = callbacks()
                records[index][key] = value
                with self.assertRaises(ProbeError):
                    check("claude", records)
        records = callbacks()
        for invalid in (records[:-1], records + [records[0]]):
            with self.assertRaisesRegex(ProbeError, "incomplete or duplicate"):
                check("claude", invalid)

    def test_same_name_and_textual_id_leave_identity_unknown(self) -> None:
        records = callbacks("kimi")
        result = check("kimi", records[::-1])
        self.assertEqual(result["child_identity"], "unknown")
        self.assertEqual(result["terminal_status"], "unknown")
        # A replay in place of a lost start preserves both the count and the fields.
        self.assertEqual(records[1], records[5])
        records[5] = records[1].copy()
        self.assertEqual(check("kimi", records), result)
        records[1]["child"] = "unexpected"
        with self.assertRaisesRegex(ProbeError, "review"):
            check("kimi", records)

    def test_unverified_failure_or_cancel_text_is_discarded(self) -> None:
        for text in ("failed", "cancelled", "success"):
            stop = project(
                "claude",
                {
                    "hook_event_name": "SubagentStop",
                    "last_assistant_message": text,
                    "transcript_path": "private",
                    "prompt": "private",
                },
            )
            self.assertNotIn("private", str(stop))
            self.assertEqual(stop["result"], "")
            records = callbacks()
            records[3]["result"] = stop["result"]
            with self.assertRaisesRegex(ProbeError, "child result"):
                check("claude", records)

    def test_both_model_protocols_require_distinct_concurrent_requests(self) -> None:
        for host, path, prefix in (
            ("claude", "/v1/messages", "toolu_"),
            ("kimi", "/v1/chat/completions", "call_"),
        ):
            with self.subTest(host=host), Model(host) as model:

                def request(prompt: str) -> str:
                    messages = [{"role": "user", "content": prompt}]
                    body = json.dumps({"messages": messages, "stream": True})
                    with closing(
                        HTTPConnection("127.0.0.1", model.server_port, timeout=3)
                    ) as conn:
                        conn.request("POST", path, body)
                        return conn.getresponse().read().decode()

                launch = request(PROMPT)
                for token in ("A", "B"):
                    self.assertIn(prefix + token, launch)
                with ThreadPoolExecutor(2) as pool:
                    first, second = [agent_input(r)["prompt"] for r in RESULTS]
                    pending = pool.submit(request, first)
                    self.assertIn(RESULTS[1], request(second))
                    self.assertIn(RESULTS[0], pending.result(timeout=2))
                self.assertTrue(model.overlap.is_set())
                self.assertNotIn(RESULTS[0], request(first))

    def test_sequential_requests_do_not_prove_overlap(self) -> None:
        with Model("claude", overlap_timeout=0) as model:
            model.respond([{"role": "user", "content": PROMPT}])
            for result in RESULTS:
                reply = model.respond(
                    [{"role": "user", "content": agent_input(result)["prompt"]}]
                )
                self.assertNotIn(result, reply)
            self.assertFalse(model.overlap.is_set())

    def test_interrupt_during_startup(self) -> None:
        # Signal just before the caller can install its cleanup guard.
        script = """
import os, signal, subprocess, sys
import subagent_probe as probe

def interrupt(frame, event, value):
    global model
    if event != "return":
        return
    if frame.f_code is probe.Model.__enter__.__code__:
        model = value
        if stage == "model":
            os.kill(os.getpid(), signal.SIGINT)
    elif frame.f_code is subprocess.Popen.__init__.__code__ and stage == "cli":
        os.kill(os.getpid(), signal.SIGTERM)

stage = sys.argv.pop()
sys.setprofile(interrupt)
status = probe.main()
sys.setprofile(None)
assert model.fileno() == -1 and not model.thread.is_alive()
try:
    os.waitpid(-1, os.WNOHANG)
except ChildProcessError:
    sys.exit(status)
raise AssertionError("unreaped CLI")
"""
        for stage, signum in (("model", signal.SIGINT), ("cli", signal.SIGTERM)):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as temp:
                cli = Path(temp) / "claude"
                cli.write_text(f"#!{sys.executable} -S\nimport time\ntime.sleep(6)\n")
                cli.chmod(0o700)
                run = subprocess.run(
                    [sys.executable, "-BS", "-c", script, "claude", stage],
                    cwd=Path(__file__).parent,
                    env={"PATH": temp, "TMPDIR": temp},
                    capture_output=True,
                    timeout=5,
                )
                self.assertEqual(run.returncode, 128 + signum, run.stderr)
                self.assertEqual(json.loads(run.stdout)["error"], "interrupted")
                self.assertFalse(list(Path(temp).glob("aw-subagent-*")))

    def test_cli_failure_and_interruption_report_unknown_and_clean_up(self) -> None:
        for detached in (None, False, True):
            exit_code = 1 if detached is None else 128 + signal.SIGTERM
            with (
                self.subTest(detached=detached),
                tempfile.TemporaryDirectory() as temp,
            ):
                cli = Path(temp) / "claude"
                ready = Path(temp) / "ready"
                cli.write_text(f"""#!{sys.executable} -S
import os, signal, time
print("private", flush=True)
if {exit_code} == 1:
    raise SystemExit(7)
probe = os.getppid()
if not os.fork():
    if {detached}:
        os.setsid()
    with open({str(ready)!r}, "w") as output:
        print(os.getppid(), os.getpid(), file=output)
    os.kill(probe, signal.SIGTERM)
time.sleep(6)
""")
                cli.chmod(0o700)
                probe = Path(__file__).with_name("subagent_probe.py")
                run = subprocess.run(
                    [sys.executable, "-BS", probe, "claude"],
                    env={"PATH": temp, "TMPDIR": temp},
                    capture_output=True,
                    timeout=5,
                )
                self.assertEqual(run.returncode, exit_code, run.stderr)
                self.assertNotIn(b"private", run.stdout + run.stderr)
                report = json.loads(run.stdout)
                self.assertEqual(report["child_identity"], "unknown")
                self.assertEqual(report["terminal_status"], "unknown")
                self.assertFalse(list(Path(temp).glob("aw-subagent-*")))
                if exit_code == 128 + signal.SIGTERM:
                    leader, child = map(int, ready.read_text().split())
                    for pid in (leader, child):
                        self.assertFalse(Path(f"/proc/{pid}").exists(), pid)
