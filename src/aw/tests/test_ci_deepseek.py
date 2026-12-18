"""Check DeepSeek audit export without launching the native runtime."""

import io
import json
import runpy
from contextlib import redirect_stderr

from test_ci_checks import AW, GateFixture

FIXTURE = AW / "crates/aw-cli/tests/fixtures/deepseek-harness/native.py"
archive_evidence = runpy.run_path(str(FIXTURE))["archive_evidence"]


class DeepSeekAuditTests(GateFixture):
    def setUp(self) -> None:
        super().setUp()
        self.journal = self.root / "state/journal"
        self.journal.mkdir(parents=True)
        self.evidence = self.root / "evidence"
        self.evidence.mkdir()

    def test_incomplete_tail_preserves_completed_calls_and_other_journals(self) -> None:
        call = {"provider": "security", "method": "invoke", "elapsed_ms": 4008}
        outcome = {
            "status": "error",
            "failure": "transport",
            "failure_detail": "deadline_exceeded",
            "failure_action": "withhold_result",
            "policy_block": False,
        }
        for step in ("first", "second"):
            record = {
                "kind": "provider",
                "phase": "completed",
                "call": {**call, "step_id": step, "process": "private"},
                **outcome,
            }
            (self.journal / f"{step}.jsonl").write_text(
                json.dumps({"record": record}) + "\n"
            )
        with (self.journal / "first.jsonl").open("ab") as stream:
            stream.write(b'{"record":"private\xe4')

        with redirect_stderr(io.StringIO()) as errors:
            archive_evidence(self.root, self.evidence)

        self.assertIn("first.jsonl:2: incomplete journal record", errors.getvalue())
        self.assertNotIn("private", errors.getvalue())
        lines = (self.evidence / "provider-audit.jsonl").read_text().splitlines()
        self.assertEqual(
            [json.loads(line) for line in lines],
            [{**call, **outcome, "step_id": step} for step in ("first", "second")],
        )

    def test_malformed_complete_line_still_fails(self) -> None:
        (self.journal / "bad.jsonl").write_bytes(b'{"record":\n')
        with self.assertRaises(json.JSONDecodeError):
            archive_evidence(self.root, self.evidence)
