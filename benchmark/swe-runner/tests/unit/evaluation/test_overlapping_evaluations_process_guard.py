# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import json
import sys
import threading
import types
from pathlib import Path

import pytest

from swe_runner.evaluation import PredictionInputError, run_evaluation
from swe_runner.evaluation import service as evaluation_service


def _prediction(label: str) -> dict[str, str]:
    return {
        "instance_id": "i1",
        "model_name_or_path": "model",
        "model_patch": f"diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+{label}\n",
    }


def test_overlapping_evaluations_in_one_process_fail_before_relative_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    dataset = Path("fixtures/cases.jsonl")
    dataset.parent.mkdir()
    dataset.write_text(
        json.dumps({"instance_id": "i1", "base_commit": "abc"}) + "\n",
        encoding="utf-8",
    )
    Path("one.json").write_text(json.dumps({"i1": _prediction("one")}), encoding="utf-8")
    Path("two.json").write_text(json.dumps({"i1": _prediction("two")}), encoding="utf-8")
    out_a = tmp_path / "out-a"
    out_b = tmp_path / "out-b"
    out_a.mkdir()
    (out_a / "two.json").write_text(
        json.dumps({"i1": _prediction("wrong")}), encoding="utf-8"
    )

    entered_a = threading.Event()
    release_a = threading.Event()
    observed = []

    def callback(*, run_id: str, **kwargs: object) -> None:
        observed.append((run_id, Path.cwd()))
        if run_id == "one":
            entered_a.set()
            assert release_a.wait(timeout=10)
        Path(f"{run_id}.marker").write_text("ok", encoding="utf-8")

    fake_swebench = types.ModuleType("swebench")
    fake_swebench.__path__ = []
    fake_swebench.run_evaluation = callback
    fake_harness = types.ModuleType("swebench.harness")
    fake_harness.__path__ = []
    fake_constants = types.ModuleType("swebench.harness.constants")
    fake_constants.RUN_EVALUATION_LOG_DIR = "logs/run_evaluation"
    fake_constants.LOG_REPORT = "report.json"
    fake_constants.LOG_INSTANCE = "run_instance.log"
    fake_constants.LOG_TEST_OUTPUT = "test_output.txt"
    fake_harness.constants = fake_constants
    fake_swebench.harness = fake_harness
    monkeypatch.setitem(sys.modules, "swebench", fake_swebench)
    monkeypatch.setitem(sys.modules, "swebench.harness", fake_harness)
    monkeypatch.setitem(sys.modules, "swebench.harness.constants", fake_constants)
    monkeypatch.setattr(
        evaluation_service, "_install_swebench_rootless_copy_patch", lambda: None
    )
    monkeypatch.setattr(
        evaluation_service, "_ensure_docker_host_for_rootless_context", lambda: None
    )

    errors_a: list[BaseException] = []
    errors_b: list[BaseException] = []

    def run_a() -> None:
        try:
            run_evaluation(
                str(tmp_path / "one.json"),
                out_a,
                subset=str(dataset),
                run_id="one",
            )
        except BaseException as exc:  # noqa: BLE001
            errors_a.append(exc)

    thread_a = threading.Thread(target=run_a)
    thread_a.start()
    assert entered_a.wait(timeout=10), errors_a

    def run_b() -> None:
        try:
            run_evaluation(
                "two.json",
                out_b,
                subset=str(dataset),
                run_id="two",
            )
        except BaseException as exc:  # noqa: BLE001
            errors_b.append(exc)

    thread_b = threading.Thread(target=run_b)
    thread_b.start()
    thread_b.join(timeout=10)
    assert not thread_b.is_alive()
    assert len(errors_b) == 1
    assert isinstance(errors_b[0], PredictionInputError)
    assert "already active" in str(errors_b[0])
    assert not out_b.exists()
    assert not (tmp_path / "two.marker").exists()

    release_a.set()
    thread_a.join(timeout=10)
    assert not thread_a.is_alive()
    assert errors_a == []
    assert observed == [("one", out_a)]
    assert (out_a / "one.marker").read_text(encoding="utf-8") == "ok"
    assert Path.cwd() == tmp_path

    run_evaluation(
        "two.json",
        out_b,
        subset=str(dataset),
        run_id="two",
    )
    assert observed == [("one", out_a), ("two", out_b)]
    assert (out_b / "two.marker").read_text(encoding="utf-8") == "ok"
    assert Path.cwd() == tmp_path
