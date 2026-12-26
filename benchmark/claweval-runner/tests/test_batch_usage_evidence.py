# Copyright 2026 Alibaba Cloud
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

"""Follow converted session usage through grading and batch reporting."""

import json
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from ce_runner import batch_resume, batch_runner, pipeline, sandbox
from ce_runner.session_trace_converter import convert_session_to_trace


def convert_trial(directory, usage):
    session = directory / "session.jsonl"
    messages = [
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "done"}],
                "usage": {"input": incoming, "output": outgoing},
            },
        }
        for incoming, outgoing in usage
    ]
    session.write_text(
        "".join(json.dumps(m) + "\n" for m in messages), encoding="utf-8"
    )
    trace = directory / "T001_trial.jsonl"
    convert_session_to_trace(
        str(session), {"task_id": "T001"}, str(trace), preloaded_audit_data={}
    )
    return trace


@pytest.mark.parametrize("usage", [[("8", 3), (5, "4")], [(8.0, 3.0), (5, 4)]])
def test_conversion_keeps_integral_counts_through_grading(tmp_path, usage):
    trace = convert_trial(tmp_path, usage)
    events = [
        json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()
    ]
    turns = [event["usage"] for event in events if event["type"] == "message"]
    assert turns == [
        {"input_tokens": 8, "output_tokens": 3},
        {"input_tokens": 5, "output_tokens": 4},
    ]
    assert all(type(count) is int for turn in turns for count in turn.values())
    scores, _ = pipeline._read_grading_scores(str(trace))
    assert (scores["input_tokens"], scores["output_tokens"]) == (13, 7)
    assert events[-1]["total_tokens"] == 20


@pytest.mark.parametrize("value", [True, -1, "-1", 1.5, None, "unavailable"])
@pytest.mark.parametrize("field", ["input", "output"])
def test_invalid_usage_does_not_publish_a_trace(tmp_path, field, value):
    invalid = (value, 1) if field == "input" else (1, value)
    with pytest.raises(ValueError, match=rf"usage\.{field}"):
        convert_trial(tmp_path, [(10, 5), invalid])
    assert not (tmp_path / "T001_trial.jsonl").exists()


def grader_config():
    return {"model": "test", "api_key": "offline", "base_url": "http://localhost"}


def grade_process(cmd: list[str], **kwargs: object) -> SimpleNamespace:
    trace = Path(cmd[cmd.index("--trace") + 1])
    result = {
        "type": "grading_result",
        "grading_attempt_id": cmd[cmd.index("--grading-attempt-id") + 1],
        "task_score": 1,
        "passed": True,
    }
    with trace.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(result) + "\n")
    return SimpleNamespace(returncode=0)


@pytest.mark.parametrize(
    "delay, failure", [(0, None), (60, None), (60, "grade"), (60, "pool")]
)
def test_batch_publishes_converted_usage_for_the_offline_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delay: int, failure: str | None
) -> None:
    now = 100.0
    clock = SimpleNamespace(time=lambda: now, monotonic=lambda: now, sleep=lambda _: None)
    monkeypatch.setattr(batch_runner, "time", clock)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from analyze import build_structured_data
    from report_formatting import build_table

    task = tmp_path / "T001"
    task.mkdir()
    (task / "task.yaml").write_text("task_id: T001\n", encoding="utf-8")
    trace = convert_trial(tmp_path, [(8, 3), (5, 4)])
    results_dir = tmp_path / "batch"
    results_dir.mkdir()

    def grade(task_id, session, yaml_path, output, judge, *args, **kwargs):
        nonlocal now
        now += 2
        if failure == "grade":
            raise RuntimeError("grade failed")
        return {
            **pipeline.phase_grade(str(trace), yaml_path, judge),
            "trace_file": str(trace),
        }

    class OfflineWorkers(ThreadPoolExecutor):
        def submit(self, fn, *args, **kwargs):
            nonlocal now
            if fn.__name__ != "_execute_task_all_trials":
                if failure == "pool":
                    future = Future()
                    future.set_exception(RuntimeError("worker unavailable"))
                    now += delay
                    return future
                now += 1  # Time queued before the worker starts.
                future = super().submit(fn, *args, **kwargs)
                future.exception()  # Finish before advancing the collector clock.
                now += delay
                return future
            future = Future()
            future.set_result(
                [{"task_id": "T001", "trial": 1, "wall_time_s": 4, "session_file": "session.jsonl"}]
            )
            return future

    monkeypatch.setattr(pipeline.subprocess, "run", grade_process)
    monkeypatch.setattr(batch_runner, "ThreadPoolExecutor", OfflineWorkers)
    monkeypatch.setattr(batch_runner, "atexit", SimpleNamespace(register=lambda _: None, unregister=lambda _: None))
    monkeypatch.setattr(batch_runner, "convert_and_grade_sandbox", grade)
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda prefix: str(results_dir))
    monkeypatch.setattr(batch_runner, "check_gateway", lambda *args: 18789)
    monkeypatch.setattr(batch_runner, "restart_gateway", lambda *args: True)
    monkeypatch.setattr(
        batch_runner, "setup_parallel_workers", lambda *a, **kw: {"task_slots": {}}
    )
    for name in (
        "stop_gateway",
        "cleanup_mock_services",
        "cleanup_parallel_workers",
        "kill_mcp_bridges",
        "reap_orphan_agent_processes",
        "ensure_user_session_persistent",
    ):
        monkeypatch.setattr(batch_runner, name, lambda *args, **kwargs: None)
    args = SimpleNamespace(
        tasks_dir=str(tmp_path),
        tag=None,
        parallel=1,
        config=None,
        timeout=60,
        trials=1,
        tasks_string="T001",
        skip_preflight=True,
    )
    monkeypatch.setenv("JUDGE_API_KEY", "offline")
    monkeypatch.setenv("MODEL_API_KEY", "offline")
    batch_runner.run_batch(
        args,
        lambda cfg: grader_config(),
        lambda cfg: {
            "model_id": "test",
            "api_key": "offline",
            "base_url": "http://localhost",
        },
        lambda cfg: {},
        None,
    )
    tasks = json.loads((results_dir / "batch_results.json").read_text(encoding="utf-8"))
    report = json.loads((results_dir / "batch_summary.json").read_text(encoding="utf-8"))
    trial = tasks[0]["trials"][0]
    expected = 4 if failure == "pool" else 7
    assert trial["wall_time_s"] == report["total_wall_time_s"] == expected
    if failure:
        assert trial["error"] == ("worker unavailable" if failure == "pool" else "grade failed")
        assert not trial["passed"]
        return
    summary = build_structured_data(tasks, {}, "batch")["summary"]
    assert (
        summary["total_input_tokens"],
        summary["total_output_tokens"],
        summary["total_tokens"],
    ) == (13, 7, 20)
    header, row = build_table(tasks)
    assert (row[header.index("Input Toks")], row[header.index("Output Toks")]) == (
        "13",
        "7",
    )
    assert tasks[0]["trials"][0]["passed"] is True


@pytest.mark.parametrize("usage", [[(0, 0)], [(8, 3), (5, 4)]])
def test_failed_regrade_preserves_usage_without_reusing_verdict(
    tmp_path, monkeypatch, usage
):
    trace = convert_trial(tmp_path, usage)
    with trace.open("a", encoding="utf-8") as stream:
        stream.write(
            json.dumps({"type": "grading_result", "task_score": 1, "passed": True})
            + "\n"
        )
    monkeypatch.setattr(
        pipeline.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=2)
    )
    scores = pipeline.phase_grade(str(trace), "task.yaml", grader_config())
    assert scores["error"] == "grader_rc_2" and scores["passed"] is False
    assert (scores["input_tokens"], scores["output_tokens"]) == tuple(
        map(sum, zip(*usage))
    )


def test_legacy_trace_without_usage_keeps_measurements_absent(tmp_path, monkeypatch):
    trace = tmp_path / "old.jsonl"
    trace.write_text('{"type": "trace_end"}\n', encoding="utf-8")
    monkeypatch.setattr(pipeline.subprocess, "run", grade_process)
    scores = pipeline.phase_grade(str(trace), "task.yaml", grader_config())
    assert scores["passed"] is True
    assert "input_tokens" not in scores and "output_tokens" not in scores


@pytest.mark.parametrize("change", ["unchanged", "replaced", "rewritten"])
def test_grader_launch_failure_keeps_only_original_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    trace = convert_trial(tmp_path, [(83, 0)])
    session = tmp_path / "session.jsonl"
    task = tmp_path / "task.yaml"
    task.write_text("task_id: T001\n", encoding="utf-8")

    # A previous grade must never count as the result of a failed launch.
    with trace.open("a", encoding="utf-8") as stream:
        stream.write('{"type":"grading_result","task_score":1,"passed":true}\n')

    def convert(source: str, task: str, target: str, **kwargs: object) -> bool:
        trace.rename(target)
        return True

    def fail_launch(cmd: list[str], **kwargs: object) -> None:
        path = Path(cmd[cmd.index("--trace") + 1])
        if change == "replaced":
            # Even a competing regrade with the same trace ID is a new file.
            copy = path.with_suffix(".tmp")
            copy.write_bytes(path.read_bytes())
            copy.replace(path)
        elif change == "rewritten":
            path.write_text(
                '{"type":"trace_start","trace_id":"other"}\n'
                '{"type":"trace_end","input_tokens":999}\n',
                encoding="utf-8",
            )
        raise BlockingIOError("grader unavailable")

    monkeypatch.setattr(pipeline, "phase_convert", convert)
    monkeypatch.setattr(pipeline.subprocess, "run", fail_launch)
    trial = sandbox.convert_and_grade_sandbox(
        "T001", str(session), str(task), str(tmp_path), grader_config()
    )
    assert trial["error"] == "grader unavailable"
    assert trial["passed"] is False and trial["task_score"] == 0
    if change != "unchanged":
        assert trial["trace_file"] is None
        assert "input_tokens" not in trial and "output_tokens" not in trial
        return

    assert (trial["input_tokens"], trial["output_tokens"]) == (83, 0)
    trial.update(trial=1, wall_time_s=1)
    batch_resume.write_batch_checkpoint(
        tmp_path,
        [{"task_id": "T001", "trial": trial}],
        task_meta={"T001": {}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
    )
    (task_row,) = json.loads((tmp_path / "batch_results.json").read_bytes())
    (recorded,) = task_row["trials"]
    assert (recorded["input_tokens"], recorded["output_tokens"]) == (83, 0)
    (entry,) = json.loads((tmp_path / "session_map.json").read_bytes())["entries"]
    saved = tmp_path / entry["trace_file"]
    assert saved.is_file() and saved == Path(recorded["trace_file"])
    retained, pending = batch_resume.load_resume_state(
        tmp_path, ["T001"], 1, retry_failed=True
    )
    assert not retained and pending == {"T001": [1]}
