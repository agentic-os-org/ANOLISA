"""Require successful ws-ckpt Btrfs acceptance in the AW integration summary."""

import json

from test_ci_checks import GateFixture
from native_summary import summarize


class BtrfsSummaryTests(GateFixture):
    def test_only_successful_btrfs_acceptance_passes(self) -> None:
        # Keep the native report valid so only the Btrfs job can change the verdict.
        sha = "a" * 40
        case = {"name": "smoke", "report": "unittest", "tests": 1}
        manifest = {"agents": {"fixture": {"boundary": "native", "cases": [case]}}}
        directory = self.root / "fixture"
        directory.mkdir()
        (directory / "smoke.log").write_text("Ran 1 test in 0.1s\n\nOK\n")
        report = {
            "agent": "fixture",
            "candidate_sha": sha,
            "status": "passed",
            "cases": [{"name": "smoke", "status": "passed", "log": "smoke.log"}],
        }
        (directory / "result.json").write_text(json.dumps(report))

        outcomes = {name: "success" for name in ("plan", "packages", "native")}
        self.assertFalse(summarize(manifest, self.root, sha, outcomes)[1])
        for outcome in ("success", None, "failure", "cancelled", "skipped"):
            with self.subTest(ws_ckpt_btrfs=outcome):
                jobs = {**outcomes, "ws-ckpt-btrfs": outcome}
                summary, passed = summarize(manifest, self.root, sha, jobs)
                self.assertEqual(passed, outcome == "success", summary)
