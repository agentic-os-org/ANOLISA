"""Regression tests for UTF-8 I/O, input validation, and atomic writes in ClawEval reporting scripts."""

from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"


def _import_script(module_name: str, *, stub_openai: bool = False):
    added_path = False
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
        added_path = True
    prev_openai = sys.modules.get("openai")
    if stub_openai and "openai" not in sys.modules:
        fake_openai = types.ModuleType("openai")
        fake_openai.OpenAI = object
        sys.modules["openai"] = fake_openai
    try:
        if module_name in sys.modules:
            return importlib.reload(sys.modules[module_name])
        return importlib.import_module(module_name)
    finally:
        if stub_openai and prev_openai is None:
            sys.modules.pop("openai", None)
        if added_path and str(SCRIPTS_DIR) in sys.path:
            sys.path.remove(str(SCRIPTS_DIR))


class ClawEvalReportingUtf8AtomicTest(unittest.TestCase):
    def test_report_evidence_handles_blank_lines_non_dict_jsonl_and_malformed_yaml(self) -> None:
        report_evidence = _import_script("report_evidence")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # Blank lines and non-dict JSONL lines must not crash load_grading_result.
            trace = base / "T01_trial1.jsonl"
            trace.write_text(
                "\n"
                '["not-an-object"]\n'
                '{"type": "grading_result", "task_id": "T01", "passed": true, "task_score": 1.0}\n'
                "   \n"
                '{"type": "trace_end", "total_turns": 3, "wall_time_s": 12.5}\n'
                "\n",
                encoding="utf-8",
            )
            grading, trace_end = report_evidence.load_grading_result(str(trace))
            self.assertEqual(grading["task_id"], "T01")
            self.assertTrue(grading["passed"])
            self.assertEqual(trace_end["total_turns"], 3)

            # Empty / non-dict task.yaml must return structured error instead of AttributeError.
            tasks_dir = base / "tasks"
            (tasks_dir / "T_EMPTY").mkdir(parents=True)
            (tasks_dir / "T_EMPTY" / "task.yaml").write_text("", encoding="utf-8")
            empty_info = report_evidence.load_task_info("T_EMPTY", str(tasks_dir))
            self.assertEqual(empty_info["error"], "task.yaml must contain a mapping")

            (tasks_dir / "T_LIST").mkdir(parents=True)
            (tasks_dir / "T_LIST" / "task.yaml").write_text("- a\n- b\n", encoding="utf-8")
            list_info = report_evidence.load_task_info("T_LIST", str(tasks_dir))
            self.assertEqual(list_info["error"], "task.yaml must contain a mapping")

            # Non-dict prompt / non-str reference_solution + Chinese UTF-8 content must project cleanly.
            (tasks_dir / "T_ZH").mkdir(parents=True)
            (tasks_dir / "T_ZH" / "task.yaml").write_text(
                "task_id: T_ZH\ntask_name: 中文任务验证\nprompt: raw-string\nreference_solution: 123\n",
                encoding="utf-8",
            )
            zh_info = report_evidence.load_task_info("T_ZH", str(tasks_dir))
            self.assertEqual(zh_info["task_name"], "中文任务验证")
            self.assertEqual(zh_info["prompt"], "")
            self.assertEqual(zh_info["reference_solution"], "")

    def test_analyze_write_text_atomic_preserves_target_and_cleans_temp_on_failure(self) -> None:
        analyze = _import_script("analyze", stub_openai=True)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "summary.txt"
            target.write_text("existing-summary", encoding="utf-8")

            with patch.object(analyze.os, "replace", side_effect=OSError("simulated replace error")):
                with self.assertRaises(OSError):
                    analyze._write_text_atomic(target, "new-content-中文")

            self.assertEqual(target.read_text(encoding="utf-8"), "existing-summary")
            self.assertEqual([p for p in base.iterdir() if p.name.endswith(".tmp")], [])

            analyze._write_text_atomic(target, "更新成功-中文\n")
            self.assertEqual(target.read_text(encoding="utf-8"), "更新成功-中文\n")
            self.assertEqual([p for p in base.iterdir() if p.name.endswith(".tmp")], [])

    def test_analyze_main_rejects_non_list_batch_results_and_writes_utf8_outputs_atomically(self) -> None:
        analyze = _import_script("analyze", stub_openai=True)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            trace_dir = base / "batch_zh"
            out_dir = base / "out"
            trace_dir.mkdir()

            # Non-array JSON in batch_results.json should exit cleanly instead of raising KeyError/TypeError.
            (trace_dir / "batch_results.json").write_text('{"not": "a list"}\n', encoding="utf-8")
            with patch.object(sys, "argv", ["analyze.py", "--trace-dir", str(trace_dir), "--output-dir", str(out_dir)]):
                with self.assertRaises(SystemExit) as ctx:
                    analyze.main()
            self.assertIn("JSON array", str(ctx.exception))

            # Valid Chinese batch_results.json (without raw .jsonl traces) must produce UTF-8 outputs atomically.
            batch_data = [
                {
                    "task_id": "C01zh_demo",
                    "task_name": "中文分析任务",
                    "difficulty": "medium",
                    "avg_score": 1.0,
                    "pass_at_1": 1.0,
                    "pass_hat_k": 1.0,
                    "avg_passed": True,
                    "trials": [
                        {
                            "trace": "C01zh_demo_abc123.jsonl",
                            "input_tokens": 100,
                            "output_tokens": 50,
                            "wall_time_s": 2.5,
                            "task_score": 1.0,
                            "passed": True,
                        }
                    ],
                }
            ]
            (trace_dir / "batch_results.json").write_text(
                json.dumps(batch_data, ensure_ascii=False),
                encoding="utf-8",
            )
            with patch.object(sys, "argv", ["analyze.py", "--trace-dir", str(trace_dir), "--output-dir", str(out_dir)]):
                analyze.main()

            dest = out_dir / "batch_zh"
            self.assertIn("C01zh_demo", (dest / "summary.txt").read_text(encoding="utf-8"))
            self.assertIn("C01zh_demo", (dest / "summary.csv").read_text(encoding="utf-8"))
            report_json = json.loads((dest / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(report_json["tasks"][0]["task_name"], "中文分析任务")
            self.assertEqual([p for p in dest.iterdir() if p.name.endswith(".tmp")], [])

    def test_compare_session_trace_tokens_atomic_csv_and_input_protection(self) -> None:
        compare = _import_script("compare_session_trace_tokens")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "traces"
            run_dir = root / "run1"
            sess_dir = run_dir / "sessions"
            sess_dir.mkdir(parents=True)

            session_file = sess_dir / "T01_a.session.jsonl"
            session_file.write_text(
                json.dumps(
                    {
                        "message": {
                            "role": "assistant",
                            "usage": {
                                "input": 10,
                                "output": 5,
                                "totalTokens": 15,
                                "cacheRead": 0,
                                "cacheWrite": 0,
                            },
                        }
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            trace_file = run_dir / "T01_a.jsonl"
            trace_file.write_text(
                json.dumps({"type": "trace_start"}) + "\n"
                + json.dumps(
                    {
                        "type": "message",
                        "message": {"role": "assistant"},
                        "usage": {"input_tokens": 10, "output_tokens": 5},
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "type": "trace_end",
                        "model_input_tokens": 10,
                        "model_output_tokens": 5,
                        "total_tokens": 15,
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            csv_out = base / "compare.csv"
            csv_out.write_text("prior-csv-content\n", encoding="utf-8")

            # Simulated failure during os.replace must preserve existing CSV untouched.
            with patch.object(compare.os, "replace", side_effect=OSError("disk full")):
                with patch.object(
                    sys,
                    "argv",
                    ["compare_session_trace_tokens.py", "--root", str(root), "--run", "run1", "--csv", str(csv_out)],
                ):
                    with self.assertRaises(SystemExit) as err:
                        compare.main()
                    self.assertNotEqual(err.exception.code, 0)
            self.assertEqual(csv_out.read_text(encoding="utf-8"), "prior-csv-content\n")
            self.assertEqual([p for p in base.iterdir() if p.name.endswith(".tmp")], [])

            # Normal run publishes complete CSV atomically.
            with patch.object(
                sys,
                "argv",
                ["compare_session_trace_tokens.py", "--root", str(root), "--run", "run1", "--csv", str(csv_out)],
            ):
                compare.main()
            content = csv_out.read_text(encoding="utf-8")
            self.assertIn("run1,T01_a,ok", content)
            self.assertEqual([p for p in base.iterdir() if p.name.endswith(".tmp")], [])

            # Overwriting an input trace file must still be rejected cleanly.
            with patch.object(
                sys,
                "argv",
                ["compare_session_trace_tokens.py", "--root", str(root), "--run", "run1", "--csv", str(trace_file)],
            ):
                with self.assertRaises(SystemExit) as ctx:
                    compare.main()
            self.assertNotEqual(ctx.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
