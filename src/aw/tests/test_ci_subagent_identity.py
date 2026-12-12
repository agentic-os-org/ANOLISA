"""Offline regression cases for the opt-in native subagent identity probe."""

import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fixtures.subagent_model import parent_calls
from subagent_probe import check, project


def callbacks(host: str = "claude") -> list[dict]:
    records = []
    for index, (call, result) in enumerate(parent_calls(host).items()):
        parent = {"session_id": "s", "tool_name": "Agent"}
        child = {"session_id": "s"}
        if host == "claude":
            parent["tool_use_id"] = call
            child.update(agent_id=f"child-{index}", agent_type="general-purpose")
            response = {
                "tool_response": {
                    "agentId": child["agent_id"],
                    "status": "async_launched",
                }
            }
            returned = {"last_assistant_message": result}
        else:
            parent["tool_call_id"] = call
            child["agent_name"] = "coder"
            response = {"tool_output": f"agent_id: child-{index}"}
            returned = {"response": result}
        records.extend(
            [
                project({**parent, "hook_event_name": "PreToolUse"}),
                project({**child, "hook_event_name": "SubagentStart"}),
                project({**parent, "hook_event_name": "PostToolUse", **response}),
                project({**child, "hook_event_name": "SubagentStop", **returned}),
            ]
        )
    return records


class SubagentIdentityTests(unittest.TestCase):
    def test_sigterm_reaps_cli_group_and_removes_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cli = Path(temp) / "claude"
            ready = Path(temp) / "ready"
            cli.write_text(f"""#!{sys.executable} -S
import os, signal, time
probe = os.getppid()
child = os.fork()
if child:
    with open({str(ready)!r}, "w") as output:
        print(os.getpid(), child, file=output)
    os.kill(probe, signal.SIGTERM)
time.sleep(2)
""")
            cli.chmod(0o700)
            probe = Path(__file__).with_name("subagent_probe.py")
            result = subprocess.run(
                [sys.executable, "-BS", probe, "claude"],
                env={"PATH": temp, "TMPDIR": temp},
                capture_output=True,
                check=False,
                timeout=3,
            )
            self.assertTrue(ready.exists(), result.stderr)
            leader, child = map(int, ready.read_text().split())
            for pid in (leader, child):
                if Path(f"/proc/{pid}/exe").exists():
                    os.killpg(leader, signal.SIGKILL)
                    self.fail(f"process {pid} survived SIGTERM cleanup")
            self.assertEqual(result.returncode, 128 + signal.SIGTERM, result.stderr)
            self.assertFalse(list(Path(temp).glob("aw-subagent-*")))

    def test_child_results_follow_native_ids_across_callback_order(self):
        records = callbacks()
        order = [4, 0, 1, 5, 6, 2, 7, 3]
        result = check("claude", [records[index] for index in order])
        self.assertEqual(result["child_identity"], "linked")
        self.assertEqual(result["terminal_status"], "unknown")

    def test_duplicate_missing_or_crossed_evidence_cannot_pass(self):
        for index, key, value in (
            (2, "launched", "child-1"),
            (2, "launched", None),
            (2, "launched", " "),
            (6, "call", "toolu_A"),
            (7, "session", "another"),
            (7, "child", None),
            (7, "role", "another"),
        ):
            with self.subTest(index=index, key=key):
                records = callbacks()
                records[index][key] = value
                with self.assertRaises(ValueError):
                    check("claude", records)
        records = callbacks()
        records[3]["result"], records[7]["result"] = (
            records[7]["result"],
            records[3]["result"],
        )
        with self.assertRaisesRegex(ValueError, "wrong parent"):
            check("claude", records)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            check("claude", records[:-1])

    def test_unstructured_child_hint_does_not_establish_an_identity(self):
        records = callbacks("kimi")
        result = check("kimi", records)
        self.assertEqual(result["child_identity"], "unknown")
        self.assertEqual(result["terminal_status"], "unknown")
        records[1]["child"] = "unexpected"
        with self.assertRaisesRegex(ValueError, "review"):
            check("kimi", records)

    def test_unrelated_native_content_does_not_enter_the_projection(self):
        item = project(
            {
                "hook_event_name": "SubagentStop",
                "session_id": "s",
                "last_assistant_message": "private",
                "transcript_path": "private",
                "prompt": "private",
                "tool_output": "private",
            }
        )
        self.assertNotIn("private", str(item))
