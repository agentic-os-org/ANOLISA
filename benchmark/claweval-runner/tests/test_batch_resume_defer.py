"""Regression tests for deferring discarded trial copies during resume."""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock


RUNNER_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = RUNNER_ROOT / "src" / "ce_runner" / "batch_resume.py"
SPEC = importlib.util.spec_from_file_location(
    "batch_resume_defer_under_test", MODULE_PATH
)
assert SPEC is not None and SPEC.loader is not None
batch_resume = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = batch_resume
SPEC.loader.exec_module(batch_resume)


def _nested_list(depth: int) -> object:
    value: object = 0
    for _ in range(depth):
        value = [value]
    return value


def _trial(
    number: int, *, error: str | None = None, meta: object = None
) -> dict[str, object]:
    return {
        "trial": number,
        "passed": error is None,
        "task_score": 1.0 if error is None else 0.0,
        "error": error,
        "meta": meta,
    }


class BatchResumeDeferTests(unittest.TestCase):
    def _state_payload(
        self,
        source: str,
        trials: list[dict[str, object]],
    ) -> object:
        if source == "checkpoint":
            return {
                "schema_version": 1,
                "trials_per_task": max(trial["trial"] for trial in trials),
                "entries": [
                    {"task_id": "T001", "trial": trial} for trial in trials
                ],
            }
        return [{"task_id": "T001", "trials": trials}]

    def _write_state(
        self,
        root: Path,
        source: str,
        trials: list[dict[str, object]],
    ) -> None:
        payload = self._state_payload(source, trials)
        if source == "checkpoint":
            path = root / "batch_checkpoint.json"
        else:
            path = root / "batch_results.json"
        path.write_text(json.dumps(payload), encoding="utf-8")

    def test_retry_failed_skips_deep_copy_for_both_state_formats(self) -> None:
        for source in ("checkpoint", "legacy"):
            with self.subTest(source=source), TemporaryDirectory() as directory:
                root = Path(directory)
                self._write_state(
                    root,
                    source,
                    [_trial(1, error="timeout", meta=_nested_list(650))],
                )

                retained, pending = batch_resume.load_resume_state(
                    root, ["T001"], trials=1, retry_failed=True
                )

                self.assertEqual(retained, [])
                self.assertEqual(pending, {"T001": [1]})

    def test_retry_keeps_completed_trial_and_retries_deep_failed_trial(self) -> None:
        for source in ("checkpoint", "legacy"):
            with self.subTest(source=source), TemporaryDirectory() as directory:
                root = Path(directory)
                self._write_state(
                    root,
                    source,
                    [
                        _trial(1, meta={"note": "kept"}),
                        _trial(2, error="timeout", meta=_nested_list(650)),
                    ],
                )

                retained, pending = batch_resume.load_resume_state(
                    root, ["T001"], trials=2, retry_failed=True
                )

                self.assertEqual(
                    [(item["task_id"], item["trial"]["trial"]) for item in retained],
                    [("T001", 1)],
                )
                self.assertEqual(pending, {"T001": [2]})

    def test_latest_successful_entry_replaces_deep_failed_duplicate(self) -> None:
        for source in ("checkpoint", "legacy"):
            with self.subTest(source=source), TemporaryDirectory() as directory:
                root = Path(directory)
                self._write_state(
                    root,
                    source,
                    [
                        _trial(1, error="first attempt", meta=_nested_list(650)),
                        _trial(1, meta={"winner": True}),
                    ],
                )

                retained, pending = batch_resume.load_resume_state(
                    root, ["T001"], trials=1, retry_failed=True
                )

                self.assertEqual(len(retained), 1)
                self.assertTrue(retained[0]["trial"]["meta"]["winner"])
                self.assertEqual(pending, {"T001": []})

    def test_retry_copies_each_winner_once_and_isolates_nested_data(self) -> None:
        for source in ("checkpoint", "legacy"):
            with self.subTest(source=source), TemporaryDirectory() as directory:
                root = Path(directory)
                discarded = _trial(
                    1, error="timeout", meta={"discarded": [{"value": 1}]}
                )
                winner = _trial(
                    1, meta={"nested": [{"value": "original"}]}
                )
                payload = self._state_payload(source, [discarded, winner])
                state_name = (
                    "batch_checkpoint.json"
                    if source == "checkpoint"
                    else "batch_results.json"
                )
                (root / state_name).write_text(
                    json.dumps(payload), encoding="utf-8"
                )

                original_deepcopy = batch_resume.copy.deepcopy
                with mock.patch.object(
                    batch_resume, "_read_json_file", return_value=payload
                ), mock.patch.object(
                    batch_resume.copy,
                    "deepcopy",
                    side_effect=original_deepcopy,
                ) as copied:
                    retained, pending = batch_resume.load_resume_state(
                        root, ["T001"], trials=1, retry_failed=True
                    )

                self.assertEqual(copied.call_count, 1)
                self.assertEqual(
                    [(item["task_id"], item["trial"]["trial"]) for item in retained],
                    [("T001", 1)],
                )
                self.assertEqual(pending, {"T001": []})
                retained[0]["trial"]["meta"]["nested"].append(
                    {"value": "changed"}
                )
                self.assertEqual(
                    winner["meta"], {"nested": [{"value": "original"}]}
                )

    def test_invalid_record_is_rejected_even_when_a_later_duplicate_would_win(
        self,
    ) -> None:
        for source in ("checkpoint", "legacy"):
            with self.subTest(source=source), TemporaryDirectory() as directory:
                root = Path(directory)
                invalid = _trial(1, meta={"latest": True})
                invalid["passed"] = "false"
                self._write_state(
                    root,
                    source,
                    [_trial(1, meta={"earlier": True}), invalid],
                )

                with self.assertRaisesRegex(ValueError, "expected boolean 'passed'"):
                    batch_resume.load_resume_state(
                        root, ["T001"], trials=1, retry_failed=True
                    )

    def test_retained_copy_failure_preserves_cause_and_unexpected_type_error(
        self,
    ) -> None:
        entry = {"task_id": "T001", "trial": _trial(1)}
        for error_type in (MemoryError, RecursionError):
            error = error_type("copy failed")
            with self.subTest(error=error_type.__name__), mock.patch.object(
                batch_resume.copy, "deepcopy", side_effect=error
            ):
                with self.assertRaises(ValueError) as caught:
                    batch_resume._copy_retained_entry(entry, "batch_checkpoint.json")

            self.assertIs(caught.exception.__cause__, error)
            self.assertIn("copy failed", str(caught.exception))

        error = TypeError("unsupported object")
        with mock.patch.object(batch_resume.copy, "deepcopy", side_effect=error):
            with self.assertRaises(TypeError) as caught:
                batch_resume._copy_retained_entry(entry, "batch_checkpoint.json")
        self.assertIs(caught.exception, error)

    def test_ordinary_resume_reports_source_for_retained_copy_failure(self) -> None:
        for source in ("checkpoint", "legacy"):
            with self.subTest(source=source), TemporaryDirectory() as directory:
                root = Path(directory)
                self._write_state(
                    root,
                    source,
                    [_trial(1, error="timeout")],
                )

                error = RecursionError("copy depth")
                with mock.patch.object(
                    batch_resume,
                    "_read_json_file",
                    wraps=batch_resume._read_json_file,
                ) as read_json, mock.patch.object(
                    batch_resume.copy, "deepcopy", side_effect=error
                ):
                    with self.assertRaises(ValueError) as caught:
                        batch_resume.load_resume_state(root, ["T001"], trials=1)

                filename = (
                    "batch_checkpoint.json"
                    if source == "checkpoint"
                    else "batch_results.json"
                )
                message = str(caught.exception)
                self.assertIn(filename, message)
                self.assertIn("T001", message)
                self.assertIn("trial 1", message)
                self.assertIn("copy depth", message)
                self.assertIs(caught.exception.__cause__, error)
                self.assertEqual(read_json.call_args.args[0].name, filename)

    def test_shallow_retry_selection_still_retains_grades_and_drops_errors(
        self,
    ) -> None:
        for source in ("checkpoint", "legacy"):
            with self.subTest(source=source), TemporaryDirectory() as directory:
                root = Path(directory)
                self._write_state(
                    root,
                    source,
                    [_trial(1, meta={"score": 0.8}), _trial(2, error="failed")],
                )

                retained, pending = batch_resume.load_resume_state(
                    root, ["T001"], trials=2, retry_failed=True
                )

                self.assertEqual([item["trial"]["trial"] for item in retained], [1])
                self.assertEqual(pending, {"T001": [2]})

if __name__ == "__main__":
    unittest.main()
