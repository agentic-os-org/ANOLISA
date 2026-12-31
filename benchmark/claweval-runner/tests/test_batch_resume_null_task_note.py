"""Regression tests for null task_note entries in batch_resume.write_batch_checkpoint."""

from __future__ import annotations

import json
from pathlib import Path

from ce_runner.batch_resume import SEARCH_WARNING, write_batch_checkpoint


def test_write_batch_checkpoint_handles_null_task_note(tmp_path: Path) -> None:
    batch_results = [
        {
            "task_id": "T1",
            "trial": {"trial": 1, "passed": True},
            "web_real_warned": False,
        },
        {
            "task_id": "T2",
            "trial": {"trial": 1, "passed": True},
            "web_real_warned": True,
        },
    ]
    task_meta = {
        "T1": {"task_name": "Task 1", "category": "cat"},
        "T2": {"task_name": "Task 2", "category": "cat"},
    }
    final_results = [
        {"task_id": "T1", "task_note": None},
        {"task_id": "T2", "task_note": None},
    ]

    write_batch_checkpoint(
        tmp_path,
        batch_results,
        task_meta=task_meta,
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
        final_results=final_results,
    )

    written = json.loads((tmp_path / "batch_results.json").read_text(encoding="utf-8"))
    by_id = {entry["task_id"]: entry for entry in written}
    assert by_id["T1"]["task_note"] == []
    assert by_id["T2"]["task_note"] == [SEARCH_WARNING]
