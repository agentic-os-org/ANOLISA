"""Batch exports and the local collector must account for the same inferences."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


BATCH = Path(__file__).resolve().parents[2] / "batch-analyze.py"


class BatchRequestIdentityTests(unittest.TestCase):
    def export(self, source, first_request, last_request, last_message="msg"):
        def reply(request, message, output):
            record = {
                "type": "assistant",
                "message": {
                    "id": message,
                    "content": [{"type": "text", "text": f"part {output}"}],
                    "usage": {
                        "input_tokens": 100,
                        "cache_read_input_tokens": 50,
                        "cache_creation_input_tokens": 20,
                        "output_tokens": output,
                    },
                },
            }
            if request is not None:
                record["requestId"] = request
            return record

        call = reply(first_request, "msg", 1)
        call["message"]["content"] = [
            {"type": "tool_use", "id": "call", "name": "Read", "input": {}}
        ]
        records = [
            call,
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "call",
                            "content": "read OK",
                        }
                    ]
                },
            },
            reply(last_request, last_message, 9),
        ]
        steps = self.export_steps(source, records)
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[0]["observation"]["results"][0]["content"], "read OK")
        self.assertEqual(steps[1]["message"], "part 9")
        return [s["metrics"] for s in steps if "metrics" in s]

    def export_steps(self, source, records):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            projects = (
                root / (".qoder" if source == "qoder" else ".claude") / "projects"
            )
            projects.mkdir(parents=True)
            path = projects / "session.jsonl"
            path.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    str(BATCH),
                    "--file",
                    str(path),
                    "--export-atif",
                    str(root / "exports"),
                    "--min-steps",
                    "2",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            artifact = Path(json.loads(result.stdout)["_atif_file"])
            return json.loads(artifact.read_text(encoding="utf-8"))["steps"]

    def test_interleaved_sparse_updates_merge_counters_only_within_each_request(self):
        def part(request, usage):
            return {
                "type": "assistant",
                "requestId": request,
                "message": {"id": "msg", "content": request, "usage": usage},
            }

        records = [
            part("A", {"input_tokens": 10, "cache_read_input_tokens": 4}),
            part("B", {"input_tokens": 30, "cache_read_input_tokens": 8}),
            part("A", {"output_tokens": 7}),
            part("B", {"cache_read_input_tokens": 0, "output_tokens": 2}),
        ]
        steps = self.export_steps("claude-code", records)
        self.assertEqual([step["message"] for step in steps], ["A", "B", "A", "B"])
        self.assertEqual(
            [step.get("metrics") for step in steps],
            [
                None,
                None,
                {"prompt_tokens": 14, "cached_tokens": 4, "completion_tokens": 7},
                {"prompt_tokens": 30, "cached_tokens": 0, "completion_tokens": 2},
            ],
        )

    def test_usage_only_steps_keep_their_message_and_request_model(self) -> None:
        def part(message: str, request: str, **fields: object) -> dict:
            return {
                "type": "assistant",
                "requestId": request,
                "message": {"id": message, **fields},
            }

        # Some transcripts reuse an ID. Neither ID alone identifies a snapshot.
        for other in [("m", "B"), ("n", "A")]:
            with self.subTest(other=other):
                records = [
                    part("m", "A", model="opus", usage={"input_tokens": 10}),
                    part(*other, model="sonnet", usage={"input_tokens": 30}),
                    part("m", "A", usage={"output_tokens": 7}),
                    part(*other, usage={"output_tokens": 2}),
                ]
                steps = self.export_steps("claude-code", records)
                self.assertEqual(
                    [(s["model_name"], s["metrics"]) for s in steps if "metrics" in s],
                    [
                        ("opus", {"prompt_tokens": 10, "completion_tokens": 7}),
                        ("sonnet", {"prompt_tokens": 30, "completion_tokens": 2}),
                    ],
                )

    def test_model_precedence_with_unmetered_content_and_late_source(self) -> None:
        messages = [
            {"id": "a", "model": "opus", "content": "a"},
            {"id": "b", "model": "sonnet", "content": "b"},
            {"id": "a", "usage": {"output_tokens": 7}},
            {"usage": {"output_tokens": 2}},
            {"id": "b", "model": "new", "usage": {"output_tokens": 3}},
        ]
        records = [{"type": "assistant", "message": msg} for msg in messages]
        for agent, first in [("claude-code", "opus"), ("qoder", "sonnet")]:
            with self.subTest(agent=agent):
                config = {"type": "runtime-config", "entrypoint": agent}
                steps = self.export_steps("claude-code", [*records, config])
                self.assertEqual(
                    [s["model_name"] for s in steps if "metrics" in s],
                    [first, "sonnet", "new"],
                )

    def test_independent_requests_keep_prompt_completion_and_cache_usage(self):
        for first, last in [("req-A", "req-B"), ("req-A", None), (None, "req-B")]:
            with self.subTest(first=first, last=last):
                measurements = self.export("claude-code", first, last)
                self.assertEqual(
                    [
                        (m["prompt_tokens"], m["completion_tokens"], m["cached_tokens"])
                        for m in measurements
                    ],
                    [(170, 1, 50), (170, 9, 50)],
                )

    def test_one_message_in_one_request_keeps_only_the_terminal_snapshot(self):
        for request in ("req-A", None):
            with self.subTest(request=request):
                self.assertEqual(
                    self.export("claude-code", request, request),
                    [
                        {
                            "prompt_tokens": 170,
                            "completion_tokens": 9,
                            "cached_tokens": 50,
                        }
                    ],
                )

    def test_distinct_messages_and_partial_qoder_records_stay_independent(self):
        for source, message in [("claude-code", "different"), ("qoder", "msg")]:
            with self.subTest(source=source):
                metrics = self.export(source, "req-A", "req-A", message)
                self.assertEqual([m["completion_tokens"] for m in metrics], [1, 9])
