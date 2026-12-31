# Copyright 2026 project-nju-learner
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Offline regressions for preserving diagnostics in report output."""

import csv
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
TRACE = "T001_example_trial-one.jsonl"
REASON = 'Expected {"x":1,"y":2}, received "empty"，请重试\nsecond line'
DATA = [
    {
        "task_id": "T001",
        "task_name": "Example",
        "difficulty": "easy",
        "avg_passed": False,
        "trials": [{"trace": TRACE, "passed": False}],
    }
]


def load_script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def failure_report() -> dict:
    return {
        "trace_file": TRACE,
        "status": "fail",
        "failure_classification": {"category": "tool_error", "key_reason_zh": REASON},
    }


class ReportFailureTextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
            cls.summarize = load_script("summarize_results")
            cls.analyze = load_script("analyze")

    def test_conflicting_reports_do_not_choose_a_verdict_by_file_order(self) -> None:
        good = failure_report()
        contradicts = {"trace_file": TRACE, "status": "succ"}
        other = {"trace_file": "other.jsonl", "status": "succ"}
        for module in (self.summarize, self.analyze):
            for first, second in ((good, contradicts), (contradicts, good)):
                with (
                    self.subTest(script=module.__name__, first=first["status"]),
                    tempfile.TemporaryDirectory() as root,
                ):
                    for i, report in enumerate((first, second, first, other, other)):
                        (Path(root) / f"{i}.json").write_text(
                            json.dumps(report), encoding="utf-8"
                        )
                    with patch.object(
                        sys, "stderr", new_callable=io.StringIO
                    ) as errors:
                        reports = module.load_reports(root)
                    self.assertEqual(reports, {"other.jsonl": other})
                    self.assertEqual(errors.getvalue().count(TRACE), 1)
                    self.assertEqual(
                        module.extract_failure_info(reports.get(TRACE)), "N/A"
                    )

    def test_conflicting_copy_types_never_supply_a_diagnosis(self) -> None:
        data = deepcopy(DATA)
        data[0]["trials"][0]["completion"] = 0
        numeric = dict(failure_report(), scores={"completion": 1})
        flag = dict(failure_report(), scores={"completion": True})
        other = {"trace_file": "other.jsonl", "status": "succ"}
        for module in (self.summarize, self.analyze):
            for first, second in ((numeric, flag), (flag, numeric)):
                with (
                    self.subTest(script=module.__name__, first=first["scores"]),
                    tempfile.TemporaryDirectory() as root,
                    patch.object(sys, "stderr", new_callable=io.StringIO) as errors,
                ):
                    paths = [Path(root) / f"{i}.json" for i in range(4)]
                    for path, report in zip(paths, (first, second, first, other)):
                        path.write_text(json.dumps(report), encoding="utf-8")
                    with patch.object(Path, "glob", return_value=iter(paths)):
                        reports = module.load_reports(root)
                    result = self.analyze.build_structured_data(
                        data, reports, "example"
                    )
                    self.assertEqual(result["failure_distribution"], {})
                    self.assertEqual(
                        self.summarize.build_table(data, reports)[1][-1], "N/A"
                    )
                    self.assertEqual(reports, {"other.jsonl": other})
                    self.assertEqual(errors.getvalue().count(TRACE), 1)

    def test_nested_copy_types_distinguish_zero_and_false(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            for i, value in enumerate((0.0, False)):
                report = dict(failure_report(), details=[{"evidence": [value]}])
                (Path(root) / f"{i}.json").write_text(
                    json.dumps(report), encoding="utf-8"
                )
            self.assertEqual(self.summarize.load_reports(root), {})

    def test_equivalent_report_copies_keep_numeric_equality_and_key_order(self) -> None:
        first = dict(failure_report(), scores={"completion": 1, "other": [0.0, False]})
        second = dict(failure_report(), scores={"other": [0, False], "completion": 1.0})
        with tempfile.TemporaryDirectory() as root:
            for i, report in enumerate((first, second)):
                (Path(root) / f"{i}.json").write_text(
                    json.dumps(report), encoding="utf-8"
                )
            for module in (self.summarize, self.analyze):
                self.assertEqual(module.load_reports(root), {TRACE: first})

    def test_passing_retry_drops_old_diagnostics(self) -> None:
        data = deepcopy(DATA)
        data[0]["avg_passed"] = True
        data[0]["trials"][0].update(passed=True, task_score=1.0)
        legacy = failure_report()
        del legacy["status"]
        missing = {"status": "error", "failure_reason": [{"message": "Missing grade"}]}
        for report in (missing, legacy, {**legacy, "status": None}):
            reports = {TRACE: report}
            with self.subTest(report=report):
                for build in (
                    self.summarize.build_table,
                    self.analyze.build_summary_table,
                ):
                    header, row = build(data, reports)
                    self.assertEqual(row[header.index("Passed")], "Y")
                    self.assertEqual(row[header.index("Failure Reason")], "N/A")
                result = self.analyze.build_structured_data(data, reports, "retry")
                trial = result["tasks"][0]["trials"][0]
                self.assertTrue(trial["passed"])
                self.assertEqual(trial["task_score"], 1.0)
                self.assertNotIn("failure_reason", trial)
                self.assertNotIn("failure_category", trial)
                self.assertEqual(result["failure_distribution"], {})

    def test_legacy_classification_without_a_verdict_is_still_usable(self) -> None:
        data = deepcopy(DATA)
        del data[0]["trials"][0]["passed"]
        legacy = failure_report()
        del legacy["status"]
        reports = {TRACE: legacy}
        result = self.analyze.build_structured_data(data, reports, "legacy")
        self.assertEqual(result["failure_distribution"], {"tool_error": 1})
        self.assertEqual(
            self.summarize.build_table(data, reports)[1][-1], f"tool_error | {REASON}"
        )

    def test_both_csv_reports_preserve_classified_reason(self) -> None:
        for module, builder in (
            (self.summarize, self.summarize.build_table),
            (self.analyze, self.analyze.build_summary_table),
        ):
            with self.subTest(script=module.__name__):
                rows = builder(DATA, {TRACE: failure_report()})
                parsed = list(csv.reader(io.StringIO(module.render_csv(rows))))
                self.assertEqual(len(parsed), 2)
                self.assertEqual(len(parsed[1]), len(parsed[0]))
                index = parsed[0].index("Failure Reason")
                self.assertEqual(parsed[1][index], f"tool_error | {REASON}")

    def test_both_extractors_preserve_fallback_reason(self) -> None:
        report = {"status": "fail", "failure_reason": [{"reasoning": REASON}]}
        for module in (self.summarize, self.analyze):
            with self.subTest(script=module.__name__):
                self.assertEqual(module.extract_failure_info(report), REASON)

    def test_structured_json_keeps_unclassified_diagnostics(self) -> None:
        for status, reasons, expected in (
            ("fail", [{"reasoning": REASON}], REASON),
            ("error", [{"message": "Missing grade"}], "Missing grade"),
            (
                "fail",
                [{"reasoning": "x" * 100}, {"message": "y"}, {"message": "z"}],
                "x" * 80 + "; y",
            ),
        ):
            with self.subTest(status=status, reason=expected):
                reports = {TRACE: {"status": status, "failure_reason": reasons}}
                result = self.analyze.build_structured_data(DATA, reports, "example")
                trial = result["tasks"][0]["trials"][0]
                self.assertEqual(trial["failure_reason"], expected)
                self.assertEqual(self.summarize.build_table(DATA, reports)[1][-1], expected)
                self.assertFalse(trial["passed"])
                self.assertNotIn("failure_category", trial)
                self.assertEqual(result["failure_distribution"], {})

    def test_structured_json_omits_unusable_fallback(self) -> None:
        for reasons in (None, "invalid", [{"task_score": 0.2}]):
            with self.subTest(reasons=reasons):
                reports = {TRACE: {"status": "fail", "failure_reason": reasons}}
                result = self.analyze.build_structured_data(DATA, reports, "example")
                self.assertNotIn("failure_reason", result["tasks"][0]["trials"][0])

    def test_structured_json_preserves_classified_reason(self) -> None:
        result = self.analyze.build_structured_data(
            DATA,
            {TRACE: {**failure_report(), "failure_reason": [{"message": "fallback"}]}},
            "example",
        )
        result = json.loads(json.dumps(result))
        self.assertEqual(result["tasks"][0]["trials"][0]["failure_reason"], REASON)
        self.assertEqual(result["failure_distribution"], {"tool_error": 1})

    def test_csv_and_json_ignore_a_report_for_another_task(self) -> None:
        for task_id in ("T001", "T002"):
            attached = task_id == DATA[0]["task_id"]
            reports = {TRACE: {**failure_report(), "task_id": task_id}}
            for builder in (self.summarize.build_table, self.analyze.build_summary_table):
                with self.subTest(task_id=task_id, builder=builder.__name__):
                    rows = builder(DATA, reports)
                    expected = f"tool_error | {REASON}" if attached else "N/A"
                    self.assertEqual(rows[1][rows[0].index("Failure Reason")], expected)

            with self.subTest(task_id=task_id, builder="structured"):
                result = self.analyze.build_structured_data(DATA, reports, "example")
                trial = result["tasks"][0]["trials"][0]
                if attached:
                    self.assertEqual(trial["failure_reason"], REASON)
                    self.assertEqual(result["failure_distribution"], {"tool_error": 1})
                else:
                    self.assertNotIn("failure_reason", trial)
                    self.assertEqual(result["failure_distribution"], {})

    def test_mixed_results_preserve_only_the_failed_trial_error(self) -> None:
        data = [
            {
                "task_id": "T001",
                "avg_score": 1.0,
                "avg_passed": True,
                "pass_at_1": 1.0,
                "pass_hat_k": 0.5,
                "trials": [
                    {"trial": 0, "task_score": 0.0, "passed": False, "error": REASON},
                    {
                        "trial": 1,
                        "trace": TRACE,
                        "task_score": 1.0,
                        "passed": True,
                        "input_tokens": 17,
                        "output_tokens": 5,
                        "wall_time_s": 2.5,
                    },
                ],
            },
            {"task_id": "T002", "trials": [], "error": "worker did not start"},
        ]
        without_error = deepcopy(data)
        del without_error[0]["trials"][0]["error"]
        for reports in ({}, {"unrelated.jsonl": failure_report()}):
            with self.subTest(reports=reports):
                for module, builder in (
                    (self.summarize, self.summarize.build_table),
                    (self.analyze, self.analyze.build_summary_table),
                ):
                    rows = builder(data[:1], reports)
                    self.assertEqual(rows[0][-1], "Failure Reason")
                    self.assertEqual(rows[1][-1], REASON)
                    self.assertEqual(rows[2][-1], "N/A")
                    lines = module.render_table(rows).splitlines()
                    self.assertTrue(lines[3].endswith(f" {REASON.splitlines()[0]} |"))
                    self.assertEqual(lines[4].replace("|", "").strip(), "second line")
                    self.assertEqual(lines[5], lines[0])
                    baseline = builder(without_error[:1], reports)
                    self.assertEqual(
                        [row[:-1] for row in rows],
                        [row[:-1] for row in baseline] if reports else baseline,
                    )
                    rows = builder(data, reports)
                    csv_bytes = module.render_csv(rows).encode("utf-8")
                    with io.TextIOWrapper(
                        io.BytesIO(csv_bytes), encoding="utf-8", newline=""
                    ) as stream:
                        parsed = list(csv.reader(stream))
                    self.assertEqual(parsed, rows)
                    self.assertTrue(all(len(row) == len(rows[0]) for row in rows))
                    self.assertEqual([row[3] for row in rows[1:]], ["#1", "#2", ""])
                    self.assertEqual(rows[3][-1], "worker did not start")

                expected = self.analyze.build_structured_data(
                    without_error, reports, "example"
                )
                result = self.analyze.build_structured_data(data, reports, "example")
                result = json.loads(json.dumps(result, ensure_ascii=False))
                self.assertEqual(result["tasks"][0]["trials"][0].pop("error"), REASON)
                self.assertNotIn("error", result["tasks"][0])
                self.assertEqual(result["tasks"][1]["trials"], [])
                self.assertEqual(result, expected)

    def test_execution_error_takes_priority_over_matching_judge_report(self) -> None:
        data = deepcopy(DATA)
        data[0]["trials"][0]["error"] = "worker timeout"
        classification_unavailable = failure_report()
        classification_unavailable["failure_classification"] = {
            "category": "other",
            "key_reason_zh": "LLM error: judge unavailable",
        }
        for report in (failure_report(), classification_unavailable):
            with self.subTest(report=report):
                reports = {TRACE: report}
                rows = self.summarize.build_table(data, reports)
                self.assertEqual(rows[1][-1], "worker timeout")
                parsed = list(csv.reader(io.StringIO(self.summarize.render_csv(rows))))
                self.assertEqual(parsed[1][-1], "worker timeout")
                # A stale judge report cannot explain a worker timeout.
                # Compare against the same failed execution without a report.
                expected = self.analyze.build_structured_data(data, {}, "example")
                result = self.analyze.build_structured_data(data, reports, "example")
                trial = result["tasks"][0]["trials"][0]
                self.assertEqual(trial["error"], "worker timeout")
                self.assertNotIn("failure_category", trial)
                self.assertNotIn("failure_reason", trial)
                self.assertNotIn("classification_error", trial)
                self.assertEqual(result["failure_distribution"], {})
                self.assertEqual(result, expected)

    def test_empty_and_missing_errors_do_not_add_diagnostics(self) -> None:
        for trial in (
            {"passed": True},
            {"passed": True, "error": ""},
            {"passed": True, "error": None},
        ):
            with self.subTest(trial=trial):
                data = [{"task_id": "T001", "trials": [trial]}]
                self.assertNotIn(
                    "Failure Reason", self.summarize.build_table(data, {})[0]
                )
                result = self.analyze.build_structured_data(data, {}, "example")
                self.assertNotIn("error", result["tasks"][0]["trials"][0])

    def test_text_reports_preserve_punctuation(self) -> None:
        for module, builder in (
            (self.summarize, self.summarize.build_table),
            (self.analyze, self.analyze.build_summary_table),
        ):
            with self.subTest(script=module.__name__):
                rows = builder(DATA, {TRACE: failure_report()})
                lines = module.render_table(rows).splitlines()
                first, second = REASON.splitlines()
                self.assertTrue(lines[3].endswith(f" tool_error | {first} |"))
                self.assertEqual(lines[4].replace("|", "").strip(), second)

    def test_missing_and_successful_reports_keep_sentinels(self) -> None:
        for module in (self.summarize, self.analyze):
            with self.subTest(script=module.__name__):
                self.assertEqual(module.extract_failure_info(None), "N/A")
                self.assertEqual(module.extract_failure_info({"status": "succ"}), "-")
                self.assertEqual(
                    module.extract_failure_info({"status": "fail"}), "unknown"
                )

    def test_fallback_keeps_existing_summary_limits(self) -> None:
        first = "x" * 100
        report = {
            "status": "fail",
            "failure_reason": [
                {"reasoning": first},
                {"message": "second"},
                {"reasoning": "third"},
            ],
        }
        for module in (self.summarize, self.analyze):
            with self.subTest(script=module.__name__):
                self.assertEqual(
                    module.extract_failure_info(report), first[:80] + "; second"
                )

    def test_invalid_fallback_reason_keeps_other_trials_in_the_summary(self) -> None:
        neighbor_trace = "T002_other_trial-one.jsonl"
        data = deepcopy(DATA)
        data.append({
            "task_id": "T002",
            "trials": [{"trace": neighbor_trace, "passed": False}],
        })
        builders = (
            ("summarize", self.summarize.build_table),
            ("analyze", self.analyze.build_summary_table),
        )
        for name, builder in builders:
            for invalid in (True, 17, 0.5, "legacy reason", {"message": "legacy reason"}):
                with self.subTest(summary=name, failure_reason=invalid):
                    rows = builder(data, {
                        TRACE: {"status": "fail", "failure_reason": invalid},
                        neighbor_trace: {
                            "status": "fail",
                            "failure_reason": [{"message": "keep this reason"}],
                        },
                    })
                    column = rows[0].index("Failure Reason")
                    self.assertEqual(
                        [row[column] for row in rows[1:]],
                        ["unknown", "keep this reason"],
                    )

    def test_summary_cli_csv_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            batch = work / "batch_results.json"
            reports = work / "reports"
            reports.mkdir()
            batch.write_text(json.dumps(DATA), encoding="utf-8")
            (reports / "trial.json").write_text(
                json.dumps(failure_report()), encoding="utf-8"
            )
            environment = dict(os.environ, PYTHONUTF8="1")
            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "summarize_results.py"),
                    "--input",
                    str(batch),
                    "--report-dir",
                    str(reports),
                    "--format",
                    "csv",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=environment,
                check=False,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = list(csv.DictReader(io.StringIO(result.stdout)))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["Failure Reason"], f"tool_error | {REASON}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
