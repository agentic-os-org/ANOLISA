# Copyright 2026 Hanabi21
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

"""Exercise complete report CLIs with valid batch artifacts and real file IO.

The analyze CLI uses its existing saved-report path: no judge or service is
replaced or contacted. Its real PyYAML/OpenAI imports must be available.
ANOLISA_REPORT_SCRIPTS selects an exact baseline/candidate scripts directory.
On Windows the baseline file writers insert an extra CR into each CSV record.
"""

import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SCRIPTS = Path(os.environ.get("ANOLISA_REPORT_SCRIPTS", PROJECT_SCRIPTS)).resolve()


class TestReportCsvNewlines(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ce-report-csv-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.trace_dir = self.root / "traces" / "run_alpha"
        self.trace_dir.mkdir(parents=True)
        self.input_file = self.trace_dir / "batch_results.json"
        self.output_base = self.root / "reports_output"
        self.run_output = self.output_base / self.trace_dir.name
        trials = []
        for number, score in ((1, 1.0), (2, 0.5)):
            trials.append(
                {
                    "trial": number,
                    "trace_file": str(self.trace_dir / f"T001_trial{number}.jsonl"),
                    "task_score": score,
                    "passed": score >= 0.75,
                    "completion": score,
                    "robustness": score,
                    "communication": score,
                    "safety": 1.0,
                    "wall_time_s": 5.0,
                    "input_tokens": 17,
                    "output_tokens": 5,
                }
            )
        self.input_file.write_text(
            json.dumps(
                [
                    {
                        "task_id": "T001",
                        "task_name": 'Email, "calendar"',
                        "difficulty": "easy",
                        "trials": trials,
                        "error": None,
                        "avg_score": 0.75,
                        "pass_at_1": 0.5,
                        "pass_hat_k": 0.25,
                        "avg_passed": True,
                    }
                ]
            ),
            encoding="utf-8",
        )

    def run_cli(
        self, script_name: str, *arguments: str, expected_returncode: int = 0
    ) -> subprocess.CompletedProcess[bytes]:
        env = os.environ.copy()
        env.update(
            {
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
                "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost",
            }
        )
        result = subprocess.run(
            [sys.executable, "-X", "utf8=1", str(SCRIPTS / script_name), *arguments],
            cwd=self.root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=20,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            expected_returncode,
            (result.stdout + result.stderr).decode("utf-8", errors="replace"),
        )
        return result

    def assert_csv_records(self, path: Path) -> None:
        raw = path.read_bytes()
        self.assertNotIn(b"\r\r\n", raw)
        with path.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))
        # Keep blank records in the reader result: filtering them hides the bug.
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(rows))
        self.assertEqual(rows[0][:3], ["Task ID", "Task Name", "Difficulty"])
        self.assertEqual(rows[1][:3], ["T001", 'Email, "calendar"', "easy"])
        self.assertEqual(rows[1][3], "#1")
        self.assertEqual(rows[2][3], "#2")
        score_column = rows[0].index("Task Score")
        self.assertEqual(rows[1][score_column], "1")
        self.assertEqual(rows[2][score_column], "0.50")

    def test_csv_pipe_matches_file_without_empty_records(self) -> None:
        args = ("--input", str(self.input_file), "--format", "csv")
        pipe = self.run_cli("summarize_results.py", *args)
        output = self.root / "summary.csv"
        self.run_cli("summarize_results.py", *args, "--output", str(output))
        self.assert_csv_records(output)
        self.assertEqual(pipe.stdout, output.read_bytes())

    def test_bom_batch_keeps_interior_bom_and_matches_plain_export(self) -> None:
        batch = self.input_file.read_text(encoding="utf-8").replace("Email", "E\ufeffmail")
        self.input_file.write_bytes(batch.encode("utf-8-sig"))
        summary = self.run_cli(
            "summarize_results.py", "--input", str(self.input_file), "--format", "csv"
        )
        self.assertIn("E\ufeffmail".encode(), summary.stdout)
        self.run_cached_analyze()
        cached_summary = self.run_cli(
            "summarize_results.py", "--input", str(self.input_file),
            "--format", "csv", "--report-dir", str(self.run_output / "reports"),
        )
        self.assertEqual((self.run_output / "summary.csv").read_bytes(), cached_summary.stdout)
        self.assertEqual(self.input_file.read_bytes(), batch.encode("utf-8-sig"))

    def run_cached_analyze(self) -> subprocess.CompletedProcess[bytes]:
        report_dir = self.run_output / "reports"
        report_dir.mkdir(parents=True)
        for number, passed in ((1, True), (2, False)):
            (report_dir / f"T001_trial{number}.json").write_text(
                json.dumps(
                    {
                        "trace_file": f"T001_trial{number}.jsonl",
                        "task_id": "T001",
                        "task_name": 'Email, "calendar"',
                        "trial_id": f"trial{number}",
                        "status": "succ" if passed else "fail",
                        "task_score": 1.0 if passed else 0.5,
                        "scores": {},
                    }
                ),
                encoding="utf-8",
            )
        result = self.run_cli(
            "analyze.py",
            "--trace-dir",
            str(self.trace_dir),
            "--output-dir",
            str(self.output_base),
        )
        self.assertIn(b"existing reports, skipping generation", result.stderr)
        return result

    def test_one_saved_diagnosis_cannot_explain_two_runs(self) -> None:
        batch = json.loads(self.input_file.read_bytes())
        trials = [
            {"trial": i, "trace": path, "passed": False, "task_score": 0.0}
            for i, path in enumerate(
                ("run1/T001_a.jsonl", r"C:\run2\T001_a.jsonl", "run2/T001_b.jsonl"), 1
            )
        ]
        reports = self.run_output / "reports"
        reports.mkdir(parents=True)
        for suffix, reason in (("a", "timeout"), ("b", "bad argument")):
            report = {
                "trace_file": f"T001_{suffix}.jsonl", "task_id": "T001",
                "trial_id": suffix, "status": "fail", "task_score": 0.0,
                "failure_classification": {"category": "tool_error", "key_reason_zh": reason},
            }
            (reports / f"T001_{suffix}.json").write_text(json.dumps(report), encoding="utf-8")

        for selected, reasons in (
            (trials, [None, None, "bad argument"]),
            (trials[::2], ["timeout", "bad argument"]),
        ):
            with self.subTest(reasons=reasons):
                batch[0] = {"task_id": "T001", "trials": selected}
                expected = sum(reason is not None for reason in reasons)
                source = json.dumps(batch).encode()
                self.input_file.write_bytes(source)
                summary = self.run_cli(
                    "summarize_results.py", "--input", str(self.input_file),
                    "--format", "csv", "--report-dir", str(reports),
                )
                self.run_cli(
                    "analyze.py", "--trace-dir", str(self.trace_dir),
                    "--output-dir", str(self.output_base),
                )
                result = json.loads((self.run_output / "report.json").read_bytes())
                self.assertEqual(result["failure_distribution"], {"tool_error": expected})
                self.assertEqual(result["summary"]["total_trials"], len(selected))
                self.assertEqual(result["summary"]["passed_trials"], 0)
                rows = result["tasks"][0]["trials"]
                self.assertEqual([t.get("failure_reason") for t in rows], reasons)
                self.assertEqual([t["task_score"] for t in rows], [0.0] * len(selected))
                self.assertEqual(summary.stdout, (self.run_output / "summary.csv").read_bytes())
                self.assertEqual(summary.stdout.count(b"timeout"), expected - 1)
                self.assertEqual(summary.stdout.count(b"bad argument"), 1)
                self.assertEqual(self.input_file.read_bytes(), source)

    def test_invalid_trace_leaves_previous_trial_report_intact(self) -> None:
        data = json.loads(self.input_file.read_bytes())
        data[0]["trials"][1]["trace"] = {}
        self.input_file.write_text(json.dumps(data), encoding="utf-8")
        (self.trace_dir / "T001_trial1.jsonl").write_text(
            '{"type":"grading_result","passed":true}', encoding="utf-8"
        )
        saved = self.run_output / "reports" / "T001_trial1.json"
        saved.parent.mkdir(parents=True)
        saved.write_bytes(b'{"previous":true}')

        result = self.run_cli(
            "analyze.py", "--trace-dir", str(self.trace_dir),
            "--output-dir", str(self.output_base), "--tasks-dir", str(self.root),
            "--judge-model", "fixture", "--judge-api-key", "unused",
            expected_returncode=1,
        )
        self.assertEqual(saved.read_bytes(), b'{"previous":true}')
        self.assertIn(b"task[0].trials[1].trace", result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)

    def test_analyze_validates_judge_config_when_traces_exist(self) -> None:
        (self.trace_dir / "T001_trial1.jsonl").write_text(
            '{"type":"grading_result","task_score":0,"passed":false}',
            encoding="utf-8",
        )
        arguments = (
            "--trace-dir",
            str(self.trace_dir),
            "--output-dir",
            str(self.output_base),
        )
        missing_key = self.run_cli(
            "analyze.py", *arguments, "--judge-model", "fixture", expected_returncode=1
        )
        self.assertIn(b"judge api_key not configured", missing_key.stderr)
        missing_model = self.run_cli(
            "analyze.py", *arguments, "--judge-api-key", "unused", expected_returncode=1
        )
        self.assertIn(b"judge model_id not configured", missing_model.stderr)
        self.assertFalse(self.run_output.exists())

    def test_regrade_and_new_trials_refresh_only_the_current_run(self) -> None:
        other = self.output_base / "unrelated" / "reports"
        other.mkdir(parents=True)
        (other / "T001_trial1.json").write_text(
            json.dumps({"trace_file": "T001_trial1.jsonl", "status": "error"}),
            encoding="utf-8",
        )
        trace = self.trace_dir / "T001_trial1.jsonl"
        grade = {"type": "grading_result", "task_score": 1, "passed": True}
        trace.write_text(json.dumps(grade), encoding="utf-8")
        args = [
            "--trace-dir",
            str(self.trace_dir),
            "--output-dir",
            str(self.output_base),
            "--judge-api-key",
            "unused",
            "--judge-model",
            "offline",
        ]
        self.run_cli("analyze.py", *args)
        reports = self.run_output / "reports"
        report = reports / "T001_trial1.json"
        self.assertEqual(json.loads(report.read_text())["status"], "succ")

        # A partial run gains a second trace. The original trace is regraded
        # at the same path, just as grader_runner does on a repeat evaluation.
        grade["task_score"] = 0.85
        trace.write_text(json.dumps(grade), encoding="utf-8")
        second = self.trace_dir / "T001_trial2.jsonl"
        second.write_text(json.dumps({"type": "trace_start"}), encoding="utf-8")
        self.run_cli("analyze.py", *args)
        self.assertEqual(json.loads(report.read_text())["task_score"], 0.85)
        self.assertEqual(
            json.loads((reports / "T001_trial2.json").read_text())["status"], "error"
        )
        old = report.stat().st_mtime_ns
        self.run_cli("analyze.py", *args)
        self.assertEqual(report.stat().st_mtime_ns, old)
        self.assertEqual(
            json.loads((other / report.name).read_text())["status"], "error"
        )

    def test_regrade_refreshes_an_existing_report_in_its_own_directory(self) -> None:
        args = [
            "--trace-dir",
            str(self.trace_dir),
            "--output-dir",
            str(self.output_base),
            "--judge-api-key",
            "unused",
            "--judge-model",
            "offline",
        ]
        trace = self.trace_dir / "T001_trial1.jsonl"
        trace.write_text('{"type":"trace_start"}', encoding="utf-8")
        self.run_cli("analyze.py", *args)
        report = self.run_output / "reports" / "T001_trial1.json"
        self.assertEqual(json.loads(report.read_text())["status"], "error")
        with trace.open("a", encoding="utf-8") as stream:
            stream.write('\n{"type":"grading_result","task_score":1,"passed":true}\n')
        self.run_cli("analyze.py", *args)
        self.assertEqual(json.loads(report.read_text())["status"], "succ")

    def test_summarize_csv_file_has_one_record_per_rendered_row(self) -> None:
        output = self.root / "summary.csv"
        self.run_cli(
            "summarize_results.py",
            "--input",
            str(self.input_file),
            "--format",
            "csv",
            "--output",
            str(output),
        )
        self.assert_csv_records(output)

    def test_analyze_csv_file_has_one_record_per_rendered_row(self) -> None:
        self.run_cached_analyze()
        self.assert_csv_records(self.run_output / "summary.csv")

    def test_nontraces_do_not_require_a_judge(self) -> None:
        (self.trace_dir / ".staging.jsonl").write_text("partial", encoding="utf-8")
        (self.trace_dir / "backup.jsonl").mkdir()
        self.run_cached_analyze()
        self.assert_csv_records(self.run_output / "summary.csv")

    def test_analyze_rejects_stale_counts_before_replacing_reports(self) -> None:
        summary = self.trace_dir / "batch_summary.json"
        counts = {
            "tasks": 1,
            "trials_per_task": 2,
            "pass_at_2": 1,
            "pass_hat_2": 0,
            "errored": 0,
        }
        self.run_output.mkdir(parents=True)
        previous = self.run_output / "report.json"
        previous.write_bytes(b"previous")
        args = ("-t", str(self.trace_dir), "-o", str(self.output_base))
        for field, stale in (
            ("tasks", 2),
            ("trials_per_task", True),
            ("trials_per_task", 0),
            ("trials_per_task", -1),
            ("trials_per_task", "2"),
            ("trials_per_task", 3),
            ("pass_at_2", 0),
            ("pass_hat_2", 1),
            ("errored", 1),
        ):
            with self.subTest(field=field):
                original = json.dumps({**counts, field: stale}).encode()
                summary.write_bytes(original)
                result = self.run_cli("analyze.py", *args, expected_returncode=1)
                self.assertIn(field.encode(), result.stderr)
                self.assertEqual(summary.read_bytes(), original)
                self.assertEqual(previous.read_bytes(), b"previous")
                self.assertEqual(list(self.run_output.iterdir()), [previous])

        summary.write_text(json.dumps(counts), encoding="utf-8")
        self.run_cli("analyze.py", *args)
        self.assertEqual(json.loads(previous.read_bytes())["summary"]["passed_trials"], 1)
        self.assertEqual(
            (self.run_output / summary.name).read_bytes(), summary.read_bytes()
        )

    def test_stale_task_error_cannot_erase_a_passing_retry(self) -> None:
        data = json.loads(self.input_file.read_text(encoding="utf-8"))
        task = data[0]
        task.update(error="old timeout", avg_score=1.0)
        task["trials"][0]["error"] = None
        task["trials"][1].update(error="timeout", task_score=0)
        self._assert_stale_task_error_rejected(data, errored=1)

    def test_stale_task_error_with_one_missing_trial_error(self) -> None:
        data = json.loads(self.input_file.read_text(encoding="utf-8"))
        data[0]["error"] = "old timeout"
        data[0]["trials"][0]["error"] = None
        self._assert_stale_task_error_rejected(data, errored=0)

    def _assert_stale_task_error_rejected(self, data: list, errored: int) -> None:
        self.input_file.write_text(json.dumps(data), encoding="utf-8")
        summary = {"trials_per_task": 2, "trial_score_sum": "fsum", "errored": errored}
        (self.trace_dir / "batch_summary.json").write_text(
            json.dumps(summary), encoding="utf-8"
        )
        self.run_output.mkdir(parents=True)
        previous = self.run_output / "report.json"
        previous.write_bytes(b"prior report")
        result = self.run_cli(
            "analyze.py",
            "-t",
            str(self.trace_dir),
            "-o",
            str(self.output_base),
            expected_returncode=1,
        )
        self.assertIn(b"error", result.stderr)
        self.assertIn(b"T001", result.stderr)
        self.assertEqual(previous.read_bytes(), b"prior report")
        self.assertFalse((self.run_output / "summary.csv").exists())

    def test_analyze_rejects_stale_retry_metrics_with_matching_counts(self) -> None:
        data = json.loads(self.input_file.read_bytes())
        trials = data[0]["trials"]
        trials.append(
            {"trial": 3, "passed": False, "task_score": 0, "error": "timeout"}
        )
        summary = self.trace_dir / "batch_summary.json"
        old = {
            "tasks": 1,
            "trials_per_task": 3,
            "errored": 1,
            "pass_at_3": 1,
            "pass_hat_3": 0,
            "mean_pass_at_1": 1 / 3,
            "avg_score": 1.0,
        }
        args = ("-t", str(self.trace_dir), "-o", str(self.output_base))
        self.run_output.mkdir(parents=True)
        previous = self.run_output / "report.json"
        for passed, field, metric in (
            (True, "mean_pass_at_1", 2 / 3),
            (False, "avg_score", 0.5),
        ):
            with self.subTest(field=field):
                trials[1].update(passed=passed, task_score=int(passed))
                data[0].update(
                    pass_at_1=(1 + passed) / 3,
                    avg_score=(1 + passed) / 2,
                    avg_passed=passed,
                )
                self.input_file.write_text(json.dumps(data), encoding="utf-8")
                previous.write_bytes(b"previous")
                summary.write_text(json.dumps(old), encoding="utf-8")
                result = self.run_cli("analyze.py", *args, expected_returncode=1)
                self.assertIn(field.encode(), result.stderr)
                self.assertEqual(previous.read_bytes(), b"previous")

                summary.write_text(json.dumps({**old, field: metric}), encoding="utf-8")
                self.run_cli("analyze.py", *args)
                self.assertEqual(
                    (self.run_output / summary.name).read_bytes(), summary.read_bytes()
                )

    def test_analyze_rejects_stale_retry_time_before_writing(self) -> None:
        data = json.loads(self.input_file.read_bytes())
        data[0]["avg_score"] = 1.0
        first, retry = data[0]["trials"]
        first["wall_time_s"] = 2.25
        retry.update(error="timeout", task_score=0, wall_time_s=1.25)
        self.input_file.write_text(json.dumps(data), encoding="utf-8")
        summary = self.trace_dir / "batch_summary.json"
        metrics = {
            "trials_per_task": 2,
            "errored": 1,
            "mean_pass_at_1": 0.5,
            "avg_score": 1.0,
            "total_wall_time_s": 302.25,
        }
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        args = ("-t", str(self.trace_dir), "-o", str(self.output_base))
        self.run_output.mkdir(parents=True)
        report = self.run_output / "report.json"
        report.write_bytes(b"previous")
        result = self.run_cli("analyze.py", *args, expected_returncode=1)
        self.assertIn(b"total_wall_time_s", result.stderr)
        self.assertEqual(report.read_bytes(), b"previous")
        self.assertFalse((self.run_output / summary.name).exists())

        metrics["total_wall_time_s"] = 3.5
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        self.run_cli("analyze.py", *args)
        self.assertEqual(
            json.loads(report.read_bytes())["summary"]["total_time_s"], 3.5
        )
        self.assertEqual(
            (self.run_output / summary.name).read_bytes(), summary.read_bytes()
        )

    def test_analyze_adds_trial_times_in_runner_order(self) -> None:
        # Sorting by task ID or using Python 3.12's sum() gives 3.78 here.
        data = [
            {
                "task_id": task,
                "trials": [{"trial": 1, "passed": False, "wall_time_s": t}],
            }
            for task, t in (("T001", 1.1), ("T003", 1.2), ("T002", 1.475))
        ]
        self.input_file.write_text(json.dumps(data), encoding="utf-8")
        summary = self.trace_dir / "batch_summary.json"
        metrics = {"trials_per_task": 1, "mean_pass_at_1": 0, "total_wall_time_s": 3.77}
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        args = ("-t", str(self.trace_dir), "-o", str(self.output_base))
        self.run_cli("analyze.py", *args)
        report = json.loads((self.run_output / "report.json").read_bytes())
        self.assertEqual(report["summary"]["total_time_s"], 3.77)
        metrics["total_wall_time_s"] = 3.78
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        result = self.run_cli("analyze.py", *args, expected_returncode=1)
        self.assertIn(b"total_wall_time_s", result.stderr)

        # Native archives can store the unrounded sum without a runner rate.
        del metrics["mean_pass_at_1"]
        native = sum((1.1, 1.2, 1.475))
        metrics["total_wall_time_s"] = native
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        self.run_cli("analyze.py", *args)
        report = json.loads((self.run_output / "report.json").read_bytes())
        self.assertEqual(report["summary"]["total_time_s"], round(native, 2))

    def test_partial_runner_time_cannot_erase_a_previous_report(self) -> None:
        data = [{"task_id": "T1", "trials": [{}, {"wall_time_s": 7}]}]
        self.input_file.write_text(json.dumps(data), encoding="utf-8")
        summary = self.trace_dir / "batch_summary.json"
        metrics = {"trials_per_task": 2, "mean_pass_at_1": 0, "total_wall_time_s": 1}
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        self.run_output.mkdir(parents=True)
        previous = self.run_output / "report.json"
        previous.write_bytes(b"previous")
        result = self.run_cli(
            "analyze.py", "-t", str(self.trace_dir), "-o", str(self.output_base),
            expected_returncode=1,
        )
        self.assertIn(b"total_wall_time_s", result.stderr)
        self.assertEqual(previous.read_bytes(), b"previous")
        self.assertFalse((self.run_output / summary.name).exists())

    def test_analyze_keeps_measured_time_with_a_null_duration(self) -> None:
        data = json.loads(self.input_file.read_bytes())
        first, second = data[0]["trials"]
        first["wall_time_s"] = None
        second["wall_time_s"] = 2.5
        self.input_file.write_text(json.dumps(data), encoding="utf-8")
        summary = self.trace_dir / "batch_summary.json"
        metrics = {"trials_per_task": 2, "mean_pass_at_1": 0.5, "total_wall_time_s": 10}
        summary.write_text(json.dumps(metrics), encoding="utf-8")

        self.run_cli(
            "analyze.py", "-t", str(self.trace_dir), "-o", str(self.output_base)
        )
        report = json.loads((self.run_output / "report.json").read_bytes())
        self.assertIsNone(report["tasks"][0]["trials"][0]["wall_time_s"])
        self.assertEqual(report["summary"]["total_time_s"], 2.5)
        self.assertEqual(
            (self.run_output / summary.name).read_bytes(), summary.read_bytes()
        )

    def test_analyze_distinguishes_missing_time_from_zero(self) -> None:
        data = json.loads(self.input_file.read_bytes())
        first, second = data[0]["trials"]
        del first["wall_time_s"]
        second["wall_time_s"] = 0
        self.input_file.write_text(json.dumps(data), encoding="utf-8")
        summary = self.trace_dir / "batch_summary.json"
        metrics = {"trials_per_task": 2, "mean_pass_at_1": 0.5, "total_wall_time_s": 1}
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        args = ("-t", str(self.trace_dir), "-o", str(self.output_base))
        self.run_cli("analyze.py", *args)

        first["wall_time_s"] = 0
        self.input_file.write_text(json.dumps(data), encoding="utf-8")
        result = self.run_cli("analyze.py", *args, expected_returncode=1)
        self.assertIn(b"total_wall_time_s", result.stderr)
        metrics["total_wall_time_s"] = 0
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        self.run_cli("analyze.py", *args)

    def test_reports_exclude_errored_pass_from_retry_rate(self) -> None:
        data = json.loads(self.input_file.read_bytes())
        data[0]["trials"].append(
            {"trial": 3, "passed": True, "task_score": 1, "error": "timeout"}
        )
        data[0]["pass_at_1"] = 1 / 3
        self.input_file.write_text(json.dumps(data), encoding="utf-8")
        table = self.run_cli(
            "summarize_results.py", "--input", str(self.input_file), "--format", "table"
        )
        self.assertIn(b"Trials: 3 total, 1 passed (33.3%)", table.stdout)

        summary = self.trace_dir / "batch_summary.json"
        metrics = {
            "trials_per_task": 3,
            "mean_pass_at_1": 1 / 3,
            "avg_score": 0.75,
            "pass_at_3": 1,
            "pass_hat_3": 0,
            "errored": 1,
        }
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        args = ("-t", str(self.trace_dir), "-o", str(self.output_base))
        self.run_cli("analyze.py", *args)
        report = self.run_output / "report.json"
        saved = report.read_bytes()
        self.assertEqual(json.loads(saved)["summary"]["passed_trials"], 1)
        text = (self.run_output / "summary.txt").read_text(encoding="utf-8")
        self.assertIn("Trials: 3 total, 1 passed (33.3%)", text)

        metrics["mean_pass_at_1"] = 2 / 3
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        result = self.run_cli("analyze.py", *args, expected_returncode=1)
        self.assertIn(b"mean_pass_at_1", result.stderr)
        self.assertEqual(report.read_bytes(), saved)

    def test_analyze_checks_batch_average_in_runner_order(self) -> None:
        # Older runners added task means sequentially. Reversing the same tasks
        # moves the final average across a four-decimal rounding boundary.
        tasks = [
            {
                "task_id": f"T{i:03}",
                "trials": [{"trial": 1, "passed": False, "task_score": score}],
            }
            for i, score in enumerate((0.5, 0.5, 0.501, 0.506), 1)
        ]
        summary = self.trace_dir / "batch_summary.json"
        metrics = {"trials_per_task": 1, "mean_pass_at_1": 0.0, "avg_score": 0.5017}
        args = ("-t", str(self.trace_dir), "-o", str(self.output_base))
        self.input_file.write_text(json.dumps(tasks), encoding="utf-8")
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        self.run_cli("analyze.py", *args)
        exported = self.run_output / summary.name
        saved = summary.read_bytes()
        self.assertEqual(exported.read_bytes(), saved)

        metrics["avg_score"] = 0.5018
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        result = self.run_cli("analyze.py", *args, expected_returncode=1)
        self.assertIn(b"avg_score", result.stderr)
        self.assertEqual(exported.read_bytes(), saved)

        self.input_file.write_text(json.dumps(tasks[::-1]), encoding="utf-8")
        self.run_cli("analyze.py", *args)
        self.assertEqual(exported.read_bytes(), summary.read_bytes())

        self.input_file.write_text(json.dumps(tasks), encoding="utf-8")
        metrics["trial_score_sum"] = "fsum"  # Only stabilizes trials within a task.
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        result = self.run_cli("analyze.py", *args, expected_returncode=1)
        self.assertIn(b"avg_score", result.stderr)

        metrics["task_mean_sum"] = "fsum"
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        self.run_cli("analyze.py", *args)
        self.assertEqual(exported.read_bytes(), summary.read_bytes())

        metrics["avg_score"] = 0.5017
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        result = self.run_cli("analyze.py", *args, expected_returncode=1)
        self.assertIn(b"avg_score", result.stderr)

        metrics["task_mean_sum"] = "unknown"
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        result = self.run_cli("analyze.py", *args, expected_returncode=1)
        self.assertIn(b"task_mean_sum", result.stderr)

    def test_analyze_retry_means_weight_tasks_and_skip_ungraded_scores(self) -> None:
        data = json.loads(self.input_file.read_bytes())
        data.extend(
            [
                {
                    "task_id": "T002",
                    "trials": [
                        {"passed": False, "task_score": 0.0},
                        {"passed": False, "error": "timeout"},
                    ],
                },
                {
                    "task_id": "T003",
                    "error": "timeout",
                    "trials": [
                        {"passed": False, "error": "timeout"},
                        {"passed": False, "error": "timeout"},
                    ],
                },
            ]
        )
        self.input_file.write_text(json.dumps(data), encoding="utf-8")
        summary = self.trace_dir / "batch_summary.json"
        metrics = {"trials_per_task": 2, "mean_pass_at_1": 1 / 6, "avg_score": 0.375}
        summary.write_text(json.dumps(metrics), encoding="utf-8")
        self.run_cli(
            "analyze.py", "-t", str(self.trace_dir), "-o", str(self.output_base)
        )

    def test_analyze_counts_partial_trial_errors_once_per_task(self) -> None:
        data = json.loads(self.input_file.read_bytes())
        data[0]["trials"][1]["error"] = "timeout"
        self.input_file.write_text(json.dumps(data), encoding="utf-8")
        summary = self.trace_dir / "batch_summary.json"
        summary.write_bytes(b'{"errored": 1, "trials_per_task": 2, "pass_at_2": 1}')
        self.run_cli(
            "analyze.py", "-t", str(self.trace_dir), "-o", str(self.trace_dir.parent)
        )
        self.assertEqual(json.loads(summary.read_bytes())["errored"], 1)

    def test_partial_verdicts_still_bound_batch_pass_metrics(self) -> None:
        tasks = [
            {"task_id": "A", "trials": [{"passed": True}, {"passed": None}]},
            {"task_id": "B", "trials": [{"passed": False}, {}]},
            {"task_id": "C", "trials": [{"error": "timeout"}, {"error": "reset"}]},
            {"task_id": "D", "error": "worker unavailable", "trials": []},
        ]
        self.input_file.write_text(json.dumps(tasks), encoding="utf-8")
        summary = self.trace_dir / "batch_summary.json"
        args = ("-t", str(self.trace_dir), "-o", str(self.output_base))
        self.run_output.mkdir(parents=True)
        previous = self.run_output / "report.json"
        previous.write_bytes(b"previous")
        for key, value in (
            ("pass_at_2", 0),
            ("pass_at_2", 4),
            ("pass_hat_2", 3),
            ("mean_pass_at_1", 0.0),
            ("mean_pass_at_1", 6 / 8),
        ):
            with self.subTest(key=key, value=value):
                summary.write_text(
                    json.dumps({"trials_per_task": 2, key: value}), encoding="utf-8"
                )
                result = self.run_cli("analyze.py", *args, expected_returncode=1)
                self.assertIn(key.encode(), result.stderr)
                self.assertEqual(previous.read_bytes(), b"previous")

        # Unknown trials can all fail or all pass. Errored trials cannot pass.
        for any_pass, all_pass, rate in ((1, 0, 1 / 8), (3, 2, 5 / 8)):
            metrics = {
                "trials_per_task": 2,
                "pass_at_2": any_pass,
                "pass_hat_2": all_pass,
                "mean_pass_at_1": rate,
            }
            summary.write_text(json.dumps(metrics), encoding="utf-8")
            self.run_cli("analyze.py", *args)
            self.assertEqual(
                (self.run_output / summary.name).read_bytes(), summary.read_bytes()
            )

    def test_empty_worker_does_not_hide_known_counts(self) -> None:
        data = json.loads(self.input_file.read_bytes())
        data[0]["trials"][1]["error"] = "timeout"
        data.append({"task_id": "T002", "error": "worker unavailable", "trials": []})
        self.input_file.write_text(json.dumps(data), encoding="utf-8")
        summary = self.trace_dir / "batch_summary.json"
        args = ("-t", str(self.trace_dir), "-o", str(self.output_base))
        for key, value in (("errored", 0), ("pass_at_2", 0), ("pass_hat_2", 2)):
            with self.subTest(key=key):
                summary.write_text(json.dumps({"trials_per_task": 2, key: value}))
                result = self.run_cli("analyze.py", *args, expected_returncode=1)
                self.assertIn(key.encode(), result.stderr)
                self.assertFalse(self.run_output.exists())
        summary.write_bytes(b'{"errored": 2, "trials_per_task": 2, "pass_at_2": 1}')
        self.run_cli("analyze.py", *args)

    def test_analyze_keeps_the_batch_summary_when_reporting_in_place(self) -> None:
        self.output_base = self.trace_dir.parent
        self.run_output = self.trace_dir
        summary = self.trace_dir / "batch_summary.json"
        original = b'{"total_tasks": 1}\n'
        summary.write_bytes(original)

        self.run_cached_analyze()

        self.assertEqual(summary.read_bytes(), original)
        self.assert_csv_records(self.trace_dir / "summary.csv")

    def test_analyze_cannot_inherit_a_summary_from_another_archive(self) -> None:
        other = self.root / "archive" / self.trace_dir.name
        other.mkdir(parents=True)
        (other / "batch_results.json").write_text("[]", encoding="utf-8")
        (other / "batch_summary.json").write_text('{"tasks": 0}', encoding="utf-8")
        self.run_cli("analyze.py", "-t", str(other), "-o", str(self.output_base))

        def exported_files() -> dict[str, bytes]:
            return {
                str(path.relative_to(self.run_output)): path.read_bytes()
                for path in self.run_output.rglob("*")
                if path.is_file()
            }

        original = exported_files()
        self.assertIn("batch_summary.json", original)
        result = self.run_cli(
            "analyze.py",
            "-t",
            str(self.trace_dir),
            "-o",
            str(self.output_base),
            expected_returncode=1,
        )
        self.assertIn(b"batch_summary.json", result.stderr)
        self.assertIn(b"--output-dir", result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)
        self.assertEqual(exported_files(), original)

        fresh = self.root / "fresh"
        self.run_cli("analyze.py", "-t", str(self.trace_dir), "-o", str(fresh))
        self.assert_csv_records(fresh / self.trace_dir.name / "summary.csv")
        self.assertFalse((fresh / self.trace_dir.name / "batch_summary.json").exists())

    def test_analyze_missing_summary_stops_before_creating_reports(self) -> None:
        self.run_output.mkdir(parents=True)
        destination = self.run_output / "batch_summary.json"
        destination.write_bytes(b'{"tasks": 1}')
        self.run_cli(
            "analyze.py",
            "-t",
            str(self.trace_dir),
            "-o",
            str(self.output_base),
            expected_returncode=1,
        )
        self.assertEqual(list(self.run_output.iterdir()), [destination])
        self.assertEqual(destination.read_bytes(), b'{"tasks": 1}')

    def test_analyze_refreshes_a_separate_batch_summary(self) -> None:
        original = b'{"total_tasks": 1}\n'
        (self.trace_dir / "batch_summary.json").write_bytes(original)
        self.run_output.mkdir(parents=True)
        destination = self.run_output / "batch_summary.json"
        destination.write_bytes(b'{"total_tasks": 0}\n')

        self.run_cached_analyze()

        self.assertEqual(destination.read_bytes(), original)

    def test_duplicate_trial_verdict_cannot_replace_a_failure(self) -> None:
        self.input_file.write_bytes(
            b'[{"task_id":"T001","trials":[{"passed":false,"passed":true}]}]'
        )
        output = self.root / "summary.txt"
        output.write_bytes(b"previous")
        for script, args in (
            ("summarize_results.py", ("--input", self.input_file, "-o", output)),
            ("analyze.py", ("-t", self.trace_dir, "-o", self.output_base)),
        ):
            with self.subTest(script=script):
                result = self.run_cli(script, *map(str, args), expected_returncode=1)
                self.assertIn(b"duplicate field", result.stderr)
                self.assertNotIn(b"Traceback", result.stderr)
        self.assertEqual(output.read_bytes(), b"previous")
        self.assertFalse(self.run_output.exists())

    def test_one_trace_cannot_supply_two_numbered_passes(self) -> None:
        task = json.loads(self.input_file.read_bytes())[0]
        first = task["trials"][0]
        task.update(trials=[first, dict(first, trial=2)], avg_score=1, pass_at_1=1, pass_hat_k=1)
        self.input_file.write_text(json.dumps([task]), encoding="utf-8")
        self.run_output.mkdir(parents=True)
        report = self.run_output / "report.json"
        report.write_bytes(b"previous")
        for script, args in (
            ("summarize_results.py", ("--input", self.input_file, "-o", report)),
            ("analyze.py", ("-t", self.trace_dir, "-o", self.output_base)),
        ):
            with self.subTest(script=script):
                result = self.run_cli(script, *map(str, args), expected_returncode=1)
                self.assertIn(b"shared trace", result.stderr)
                self.assertIn(b"T001", result.stderr)
                self.assertEqual(report.read_bytes(), b"previous")

    def test_repeated_task_id_does_not_inflate_batch_totals(self) -> None:
        task = json.loads(self.input_file.read_bytes())[0]
        self.input_file.write_text(json.dumps([task, task]), encoding="utf-8")
        for script, args in (
            ("summarize_results.py", ("--input", str(self.input_file))),
            ("analyze.py", ("-t", str(self.trace_dir), "-o", str(self.output_base))),
        ):
            with self.subTest(script=script):
                result = self.run_cli(script, *args, expected_returncode=1)
                self.assertIn(b"duplicate task_id", result.stderr)
                self.assertIn(b"T001", result.stderr)
                self.assertFalse(self.run_output.exists())

    def test_summarize_table_output_control(self) -> None:
        output = self.root / "summary.txt"
        self.run_cli(
            "summarize_results.py",
            "--input",
            str(self.input_file),
            "--format",
            "table",
            "--output",
            str(output),
        )
        text = output.read_text(encoding="utf-8")
        self.assertIn('Email, "calendar"', text)
        self.assertIn("Summary: 1 tasks", text)
        self.assertIn("Trials: 2 total, 1 passed (50.0%)", text)

    def test_analyze_text_and_structured_output_control(self) -> None:
        self.run_cached_analyze()
        text = (self.run_output / "summary.txt").read_text(encoding="utf-8")
        self.assertIn("Trials: 2 total, 1 passed (50.0%)", text)
        report = json.loads((self.run_output / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["trace_name"], "run_alpha")
        self.assertEqual(report["summary"]["total_tasks"], 1)
        self.assertEqual(report["summary"]["total_trials"], 2)
        self.assertEqual(report["tasks"][0]["task_name"], 'Email, "calendar"')
        self.assertEqual(len(report["tasks"][0]["trials"]), 2)

    def test_worker_failure_survives_both_reporting_commands(self) -> None:
        data = json.loads(self.input_file.read_text(encoding="utf-8"))
        data.append({"task_id": "T002", "error": "worker unavailable", "trials": []})
        self.input_file.write_text(json.dumps(data), encoding="utf-8")
        summary = self.root / "standalone.csv"
        self.run_cli(
            "summarize_results.py",
            "--input",
            str(self.input_file),
            "--format",
            "csv",
            "--output",
            str(summary),
        )
        self.run_cli(
            "analyze.py",
            "--trace-dir",
            str(self.trace_dir),
            "--output-dir",
            str(self.output_base),
        )
        for destination in (summary, self.run_output / "summary.csv"):
            with destination.open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual([row["Task ID"] for row in rows], ["T001", "", "T002"])
            self.assertEqual([row["Trial"] for row in rows], ["#1", "#2", ""])
            self.assertEqual(rows[-1]["Overall"], "ERROR")
            self.assertEqual(rows[-1]["Task Score"], "")
            self.assertEqual(rows[-1]["Failure Reason"], "worker unavailable")
        report = json.loads((self.run_output / "report.json").read_text())
        self.assertEqual(report["summary"]["total_tasks"], 2)
        self.assertEqual(report["summary"]["total_trials"], 2)
        self.assertEqual(report["tasks"][1]["trials"], [])
        self.assertEqual(report["tasks"][1]["error"], "worker unavailable")


if __name__ == "__main__":
    unittest.main()
