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

"""A score belongs to the prompt files that were present at execution."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from ce_runner import batch_runner, run_task, sandbox
from tests.test_batch_resume import _make_batch_args, _make_task_dir, _patch_batch_env


@pytest.fixture
def batch(tmp_path, monkeypatch):
    tasks, traces = tmp_path / "tasks", tmp_path / "traces"
    directory = _make_task_dir(tasks, "T001", "T001")
    traces.mkdir()
    task = directory / "task.yaml"
    with task.open("a", encoding="utf-8") as stream:
        stream.write(
            "prompt:\n  text: Read both\n  attachments: [report.txt, chart.png]\n"
        )
    (directory / "report.txt").write_bytes(b"pass")
    (directory / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\xff")
    work, gateway, outcomes = [], [], {}
    _patch_batch_env(
        monkeypatch,
        executed_calls=work,
        setup_chunks=[],
        gateway_calls=gateway,
        score_by_call=outcomes,
    )
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(traces))
    monkeypatch.setattr(
        "ce_runner._common._agent_sessions_dir", lambda _: str(tmp_path / "sessions")
    )

    def run(*, resume=False, retry=False, trials=1):
        args = _make_batch_args(
            tasks,
            trials=trials,
            resume_from=str(traces) if resume else None,
            retry_failed=retry,
        )
        batch_runner.run_batch(
            args,
            get_judge_config=lambda _: {
                "model": "judge",
                "api_key": "k",
                "base_url": "offline",
            },
            get_model_config=lambda _: {
                "model_id": "agent",
                "api_key": "k",
                "base_url": "offline",
            },
            get_user_agent_config=lambda _: {},
            discover_tasks=run_task.discover_tasks,
        )

    return directory, traces, work, gateway, outcomes, run


def snapshot(traces: Path):
    return {p.name: p.read_bytes() for p in traces.glob("*.json")}


@pytest.mark.parametrize("change", ["same-size", "binary", "removed", "restored"])
def test_resume_does_not_reuse_a_score_for_different_prompt_files(batch, change):
    task, traces, work, gateway, _, run = batch
    report, image = task / "report.txt", task / "chart.png"
    if change == "restored":
        report.unlink()
    run()
    before = snapshot(traces)
    assert json.loads(before["batch_results.json"])[0]["avg_passed"] is True
    if change == "binary":
        image.write_bytes(image.read_bytes()[:-1] + b"\x01")
    elif change == "removed":
        image.unlink()
    else:
        report.write_bytes(b"fail")
    gateway.clear()
    with pytest.raises(SystemExit) as exc:
        run(resume=True)
    assert exc.value.code == 1
    assert not gateway
    assert work == [("T001", 1)]
    assert snapshot(traces) == before


def test_retry_cannot_mix_a_retained_failure_and_new_input(batch):
    task, traces, work, gateway, errors, run = batch
    errors["T001", 1] = {"passed": False, "task_score": 0.0}
    errors["T001", 2] = {"passed": False, "task_score": 0.0, "error": "agent offline"}
    run(trials=2)
    before = snapshot(traces)
    errors.clear()
    (task / "report.txt").write_bytes(b"edited")
    gateway.clear()
    with pytest.raises(SystemExit):
        run(resume=True, retry=True, trials=2)
    assert snapshot(traces) == before
    assert not gateway
    assert work == [("T001", 1), ("T001", 2)]
    (task / "report.txt").write_bytes(b"pass")
    run(resume=True, retry=True, trials=2)
    assert work == [("T001", 1), ("T001", 2), ("T001", 2)]


def test_retry_can_establish_new_inputs_after_all_errors_are_discarded(batch):
    task, traces, work, _, errors, run = batch
    errors["T001", 1] = {"passed": False, "task_score": 0.0, "error": "offline"}
    run()
    errors.clear()
    report = task / "report.txt"
    report.write_bytes(b"new!")
    run(resume=True, retry=True)
    assert json.loads((traces / "batch_results.json").read_text())[0]["avg_passed"]
    run(resume=True)
    assert work == [("T001", 1), ("T001", 1)]
    report.write_bytes(b"pass")
    with pytest.raises(SystemExit):
        run(resume=True)


@pytest.mark.parametrize("with_reference", [False, True])
def test_relocated_files_and_legacy_attachments(batch, with_reference):
    task, traces, work, _, _, run = batch
    if with_reference:
        declare_reference(task)
    run()
    checkpoint = traces / "batch_checkpoint.json"
    data = json.loads(checkpoint.read_text())
    task.rename(task.with_name("T001_moved"))
    run(resume=True)
    data.pop("task_attachment_sha256", None)
    if not with_reference:
        data.pop("task_grader_files_sha256", None)
    checkpoint.write_text(json.dumps(data), encoding="utf-8")
    run(resume=True)
    assert work == [("T001", 1)]
    updated = json.loads(checkpoint.read_text())
    assert len(updated["task_grader_files_sha256"]["T001"]) == int(with_reference)
    saved = updated["task_attachment_sha256"]["T001"]
    assert len(saved) == 2
    assert all(len(bytes.fromhex(digest)) == 32 for digest in saved)


@pytest.mark.parametrize("results_only", [True, False])
@pytest.mark.parametrize("passed", [True, False])
def test_legacy_grade_cannot_acquire_a_new_reference(batch, results_only, passed):
    task, traces, work, gateway, outcomes, run = batch
    ref = declare_reference(task)
    outcomes["T001", 1] = {"passed": passed, "task_score": float(passed)}
    run()
    checkpoint = traces / "batch_checkpoint.json"
    if results_only:
        checkpoint.unlink()
    else:
        data = json.loads(checkpoint.read_text())
        data.pop("task_grader_files_sha256", None)
        checkpoint.write_text(json.dumps(data), encoding="utf-8")
    ref.write_bytes(b"different reference")
    before = snapshot(traces)
    gateway.clear()

    with pytest.raises(SystemExit):
        run(resume=True, retry=not passed)
    assert not gateway
    assert work == [("T001", 1)]
    assert snapshot(traces) == before


def _image_key(task: Path) -> Path:
    (task / "grader.py").write_text(
        "from claw_eval.graders.image_qa_oracle import ImageQAOracleMixin\n",
        encoding="utf-8",
    )
    key = task / "fixtures" / "oracle.json"
    key.parent.mkdir()
    key.write_bytes(b'{"canonical_answer":"one"}')
    return key


@pytest.mark.parametrize("change", ["edit", "removed", "legacy", "results"])
@pytest.mark.parametrize("passed", [True, False])
def test_image_oracle_belongs_to_the_selected_trial(
    batch: tuple, change: str, passed: bool
) -> None:
    task, traces, work, gateway, outcomes, run = batch
    key = _image_key(task)
    outcomes["T001", 1] = {"passed": passed, "task_score": float(passed)}
    run()
    moved = task.rename(task.with_name("relocated"))
    key = moved / "fixtures" / key.name
    (key.parent / "unrelated.txt").write_bytes(b"ignored")
    run(resume=True)
    checkpoint = traces / "batch_checkpoint.json"
    if change == "results":
        checkpoint.unlink()
    elif change == "legacy":
        saved = json.loads(checkpoint.read_bytes())
        saved["task_grader_files_sha256"]["T001"] = []
        checkpoint.write_text(json.dumps(saved), encoding="utf-8")
    elif change == "removed":
        key.unlink()
    else:
        key.write_bytes(b'{"canonical_answer":"two"}')

    gateway.clear()
    before = snapshot(traces)
    with pytest.raises(SystemExit):
        run(resume=True, retry=True)
    assert snapshot(traces) == before
    assert work == [("T001", 1)]
    assert not gateway


def declare_reference(task, field="local_grader_files"):
    with (task / "task.yaml").open("a", encoding="utf-8") as stream:
        stream.write(f"{field}: [reference.bin]\n")
    path = task / "reference.bin"
    path.write_bytes(b"\x89PNG\x00\xff")
    return path


@pytest.mark.parametrize("change", ["edited", "removed", "restored"])
def test_snapshot_cannot_grade_with_a_different_local_reference(
    batch: tuple, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    task, traces, work, _, _, run = batch
    ref = declare_reference(task)
    original = ref.read_bytes()
    if change == "restored":
        ref.unlink()
    setup = batch_runner.setup_parallel_workers

    def with_reference(*args: object, **kwargs: object) -> dict:
        workers = setup(*args, **kwargs)
        for slot in workers["task_slots"].values():
            slot["task_def"] = SimpleNamespace(local_grader_files=[ref.name])
        return workers

    def collect(*args: object) -> dict:
        # The sandbox request completes after the last check of the task files.
        if change == "removed":
            ref.unlink()
        else:
            ref.write_bytes(b"replacement")
        return {}

    def attach(*args: object, **kwargs: object) -> None:
        try:
            sandbox.attach_local_grader_files(*args, **kwargs)
        finally:
            # Simulate a fixture refresh that is undone before grading starts.
            if change == "restored":
                ref.unlink()
            else:
                ref.write_bytes(original)

    monkeypatch.setattr(batch_runner, "setup_parallel_workers", with_reference)
    with monkeypatch.context() as capture:
        capture.setattr(batch_runner, "collect_env_snapshot", collect)
        capture.setattr(batch_runner, "attach_local_grader_files", attach)
        run()
    assert work == [("T001", 1)]
    results = traces / "batch_results.json"
    trial = json.loads(results.read_bytes())[0]["trials"][0]
    assert not trial["passed"]
    assert "reference.bin" in trial["error"]
    assert Path(trial["session_archive_file"]).is_file()

    monkeypatch.setattr(
        batch_runner, "attach_local_grader_files", sandbox.attach_local_grader_files
    )
    run(resume=True, retry=True)
    assert work == [("T001", 1), ("T001", 1)]
    assert json.loads(results.read_bytes())[0]["avg_passed"]


@pytest.mark.parametrize("field", ["local_grader_files", "sandbox_grader_files"])
@pytest.mark.parametrize("passed", [True, False])
def test_resume_rejects_different_grading_inputs(batch, field, passed):
    task, traces, work, gateway, outcomes, run = batch
    ref = declare_reference(task, field)
    outcomes["T001", 1] = {"passed": passed, "task_score": float(passed)}
    run()
    before = snapshot(traces)
    gateway.clear()
    ref.write_bytes(b"\x89PNG\x00\x01")

    with pytest.raises(SystemExit):
        run(resume=True, retry=not passed)
    assert work == [("T001", 1)]
    assert not gateway
    assert snapshot(traces) == before


def test_sandbox_reference_uses_task_then_project_root(batch):
    task, _, work, _, _, run = batch
    ref = declare_reference(task, "sandbox_grader_files")
    shared = task.parents[1] / ref.name
    ref.rename(shared)
    run()
    ref.write_bytes(shared.read_bytes())
    run(resume=True)
    ref.write_bytes(b"different local reference")
    with pytest.raises(SystemExit):
        run(resume=True)
    assert work == [("T001", 1)]


def test_grader_reference_changes_during_selection(batch, monkeypatch):
    task, _, work, _, _, run = batch
    ref = declare_reference(task)
    setup = batch_runner.setup_parallel_workers

    def swap(*args, **kwargs):
        slots = setup(*args, **kwargs)
        ref.write_bytes(b"new reference")
        return slots

    monkeypatch.setattr(batch_runner, "setup_parallel_workers", swap)
    with pytest.raises(SystemExit):
        run()
    assert not work


def test_retry_can_replace_an_absent_reference_after_discarding_errors(batch):
    task, traces, work, _, outcomes, run = batch
    ref = declare_reference(task)
    ref.unlink()
    outcomes["T001", 1] = {"error": "offline", "passed": False, "task_score": 0}
    run()
    outcomes.clear()
    checkpoint = traces / "batch_checkpoint.json"
    data = json.loads(checkpoint.read_text())
    data.pop("task_grader_files_sha256", None)
    checkpoint.write_text(json.dumps(data), encoding="utf-8")
    ref.write_bytes(b"restored")
    run(resume=True, retry=True)
    run(resume=True)
    assert work == [("T001", 1), ("T001", 1)]
    assert json.loads((traces / "batch_results.json").read_text())[0]["avg_passed"]
    ref.unlink()
    with pytest.raises(SystemExit):
        run(resume=True)


def test_unverifiable_file_does_not_replace_the_previous_checkpoint(batch):
    task, traces, _, gateway, _, run = batch
    run()
    before = snapshot(traces)
    report = task / "report.txt"
    report.unlink()
    report.mkdir()
    gateway.clear()
    with pytest.raises(SystemExit):
        run(resume=True)
    assert not gateway
    assert snapshot(traces) == before


def test_change_while_waiting_for_worker_cannot_be_graded(batch, monkeypatch):
    task, traces, work, _, _, run = batch
    setup = batch_runner.setup_parallel_workers

    def swap(*args, **kwargs):
        slots = setup(*args, **kwargs)
        (task / "report.txt").write_bytes(b"fail")
        return slots

    monkeypatch.setattr(batch_runner, "setup_parallel_workers", swap)
    with pytest.raises(SystemExit):
        run()
    assert not work
    if (traces / "batch_results.json").exists():
        assert not json.loads((traces / "batch_results.json").read_text())


@pytest.mark.parametrize(
    "declaration",
    [
        "sandbox_files: [input.bin]",
        "environment:\n  fixtures: [input.bin]",
    ],
)
@pytest.mark.parametrize("change", ["edit", "missing", "legacy", "results"])
def test_retained_grade_needs_original_sandbox_inputs(batch, declaration, change):
    task, traces, work, gateway, outcomes, run = batch
    with (task / "task.yaml").open("a", encoding="utf-8") as stream:
        stream.write(declaration + "\n")
    shared = task.parents[1] / "input.bin"
    shared.write_bytes(b"\x00old")
    outcomes["T001", 1] = {"task_score": 0.0, "passed": False}
    outcomes["T001", 2] = {"error": "offline", "passed": False, "task_score": 0.0}
    run(trials=2)
    # A task-local copy with identical bytes can replace the shared input.
    local = task / shared.name
    local.write_bytes(shared.read_bytes())
    run(resume=True, trials=2)
    checkpoint = traces / "batch_checkpoint.json"
    if change == "results":
        checkpoint.unlink()
    elif change == "legacy":
        saved = json.loads(checkpoint.read_bytes())
        saved.pop("task_sandbox_files_sha256", None)
        checkpoint.write_text(json.dumps(saved), encoding="utf-8")
    elif change == "missing":
        shared.unlink()
        local.unlink()
    else:
        local.write_bytes(b"\x00new")

    gateway.clear()
    before = snapshot(traces)
    with pytest.raises(SystemExit):
        run(resume=True, retry=True, trials=2)
    assert snapshot(traces) == before
    assert work == [("T001", 1), ("T001", 2)]
    assert not gateway


def test_retry_accepts_new_sandbox_inputs_only_without_a_retained_grade(batch):
    task, traces, work, _, outcomes, run = batch
    with (task / "task.yaml").open("a", encoding="utf-8") as stream:
        stream.write("sandbox_files: [input.bin]\nenvironment:\n  fixtures: [other]\n")
    outcomes["T001", 1] = {"error": "offline", "passed": False, "task_score": 0.0}
    run()
    outcomes.clear()
    source = task / "input.bin"
    source.write_bytes(b"first")
    run(resume=True, retry=True)
    (task / "other").write_bytes(b"ignored fallback")
    run(resume=True)
    assert json.loads((traces / "batch_results.json").read_bytes())[0]["avg_passed"]
    source.write_bytes(b"later")
    with pytest.raises(SystemExit):
        run(resume=True)
    assert work == [("T001", 1), ("T001", 1)]


def test_sandbox_inputs_change_before_upload(batch, monkeypatch):
    task, traces, work, _, _, run = batch
    with (task / "task.yaml").open("a", encoding="utf-8") as stream:
        stream.write("sandbox_files: [input.bin]\n")
    source = task / "input.bin"
    source.write_bytes(b"first")
    setup = batch_runner.setup_parallel_workers

    def swap(*args, **kwargs):
        slots = setup(*args, **kwargs)
        source.write_bytes(b"later")
        return slots

    monkeypatch.setattr(batch_runner, "setup_parallel_workers", swap)
    run()
    assert not work
    result = json.loads((traces / "batch_results.json").read_bytes())[0]
    assert "Sandbox inputs changed" in result["trials"][0]["error"]


def test_resume_requires_evidence_of_the_selected_catalog(batch, monkeypatch):
    monkeypatch.delenv("INVENTORY_FIXTURES", raising=False)
    task, traces, work, gateway, _, run = batch
    catalog = task / "fixtures/inventory/products.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text("[]", encoding="utf-8")
    with (task / "task.yaml").open("a", encoding="utf-8") as stream:
        stream.write(
            "sandbox_files: [fixtures/inventory/products.json]\n"
            "services:\n"
            "  - name: inventory\n"
            "    command: python mock_services/inventory/server.py\n"
            "    port: 9108\n"
        )
    run()
    task.rename(task.with_name("relocated"))
    run(resume=True)
    checkpoint = traces / "batch_checkpoint.json"
    data = json.loads(checkpoint.read_bytes())
    # Older checkpoints hashed the upload but served a different catalog.
    data["task_service_files_sha256"]["T001"] = []
    checkpoint.write_text(json.dumps(data), encoding="utf-8")
    before = snapshot(traces)
    gateway.clear()
    with pytest.raises(SystemExit):
        run(resume=True)
    assert not gateway
    assert work == [("T001", 1)]
    assert snapshot(traces) == before


def service_inputs(task):
    with (task / "task.yaml").open("a", encoding="utf-8") as stream:
        stream.write(
            "services:\n"
            "  - name: notes\n"
            "    env:\n"
            "      NOTES_FIXTURES: tasks/T001/notes.json\n"
            "      CACHE_DIR: tasks/T001/cache\n"
            "      LANG: en\n"
            "  - name: todo\n"
            "    env: {TODO_FIXTURES: tasks/shared.json}\n"
        )
    local = task / "notes.json"
    shared = task.parent / "shared.json"
    (task / "cache").mkdir()
    local.write_bytes(b"[1]")
    shared.write_bytes(b"[2]")
    return local, shared


@pytest.mark.parametrize(
    "change", ["local", "shared", "legacy", "results", "legacy-missing"]
)
@pytest.mark.parametrize("passed", [True, False])
def test_retained_grade_requires_original_service_files(batch, change, passed):
    task, traces, work, gateway, outcomes, run = batch
    local, shared = service_inputs(task)
    outcomes["T001", 1] = {"task_score": float(passed), "passed": passed}
    outcomes["T001", 2] = {"error": "offline", "passed": False, "task_score": 0.0}
    run(trials=2)
    moved = task.rename(task.with_name("renamed"))
    (moved / "cache" / "entry").write_bytes(b"ignored")
    run(resume=True, trials=2)
    checkpoint = traces / "batch_checkpoint.json"
    if change == "results":
        checkpoint.unlink()
    elif change in {"legacy", "legacy-missing"}:
        if change == "legacy-missing":
            (moved / local.name).unlink()
            shared.unlink()
        data = json.loads(checkpoint.read_bytes())
        data.pop("task_service_files_sha256", None)
        checkpoint.write_text(json.dumps(data), encoding="utf-8")
    elif change == "shared":
        shared.write_bytes(b"[3]")
    else:
        (moved / local.name).write_bytes(b"[3]")
    gateway.clear()
    before = snapshot(traces)
    with pytest.raises(SystemExit):
        run(resume=True, retry=True, trials=2)
    assert snapshot(traces) == before
    assert work == [("T001", 1), ("T001", 2)]
    assert not gateway


def test_service_files_can_change_if_no_grade_is_retained(batch):
    task, traces, work, _, outcomes, run = batch
    local, _ = service_inputs(task)
    outcomes["T001", 1] = {"error": "offline", "passed": False, "task_score": 0.0}
    run()
    outcomes.clear()
    local.write_bytes(b"[3]")
    run(resume=True, retry=True)
    run(resume=True)
    assert json.loads((traces / "batch_results.json").read_bytes())[0]["avg_passed"]
    assert work == [("T001", 1), ("T001", 1)]


def _caption_service(task: Path, *, shared: bool = False) -> Path:
    owner = "shared" if shared else "T001"
    folder = task.parent / owner / "fixtures"
    folder.mkdir(parents=True)
    with (task / "task.yaml").open("a", encoding="utf-8") as stream:
        stream.write(
            "services:\n"
            "  - name: caption\n"
            f"    env: {{CAPTION_FIXTURES: tasks/{owner}/fixtures/}}\n"
        )
    caption = folder / "caption.txt"
    caption.write_text("blue", encoding="utf-8")
    return caption


@pytest.mark.parametrize("change", ["edit", "removed", "restored", "legacy"])
@pytest.mark.parametrize("shared", [False, True])
def test_caption_service_input_on_resume(
    batch: tuple, change: str, shared: bool
) -> None:
    task, traces, work, gateway, _, run = batch
    caption = _caption_service(task, shared=shared)
    if change == "restored":
        caption.unlink()
    run()
    moved = task.rename(task.with_name("moved"))
    if not shared:
        caption = moved / "fixtures" / caption.name
    (caption.parent / "cache.txt").write_bytes(b"ignored")
    run(resume=True)
    if change == "legacy":
        checkpoint = traces / "batch_checkpoint.json"
        data = json.loads(checkpoint.read_bytes())
        data["task_service_files_sha256"]["T001"] = []
        checkpoint.write_text(json.dumps(data), encoding="utf-8")
    elif change == "removed":
        caption.unlink()
    else:
        caption.write_bytes(b"gray")
    before = snapshot(traces)
    gateway.clear()
    with pytest.raises(SystemExit):
        run(resume=True, retry=True)
    assert not gateway
    assert work == [("T001", 1)]
    assert snapshot(traces) == before


@pytest.mark.parametrize("caption", [False, True])
def test_service_file_changes_while_queued(
    batch: tuple, monkeypatch: pytest.MonkeyPatch, caption: bool
) -> None:
    task, _, work, _, _, run = batch
    local = _caption_service(task) if caption else service_inputs(task)[0]
    setup = batch_runner.setup_parallel_workers

    def swap(*args, **kwargs):
        slots = setup(*args, **kwargs)
        local.write_bytes(b"[3]")
        return slots

    monkeypatch.setattr(batch_runner, "setup_parallel_workers", swap)
    with pytest.raises(SystemExit):
        run()
    assert not work
