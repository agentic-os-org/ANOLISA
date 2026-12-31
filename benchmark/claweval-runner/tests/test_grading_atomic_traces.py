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

"""Grade persistence uses real files with a deterministic offline grader."""

import hashlib
import importlib.util
import json
import os
import py_compile
import stat
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest


@pytest.fixture
def grader_module(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    module_names = [
        "claw_eval",
        "claw_eval.graders",
        "claw_eval.graders.registry",
        "claw_eval.graders.llm_judge",
        "claw_eval.models",
        "claw_eval.models.scoring",
        "claw_eval.models.task",
        "claw_eval.trace",
        "claw_eval.trace.reader",
    ]
    modules = {name: ModuleType(name) for name in module_names}
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    scores = SimpleNamespace(
        completion=0.75,
        robustness=0.8,
        communication=0.9,
        safety=1.0,
        efficiency_turns=2,
        efficiency_tokens=300,
        efficiency_wall_time_s=5.0,
    )

    def grade(*args: Any, **kwargs: Any) -> SimpleNamespace:
        return scores

    modules["claw_eval.graders.registry"].get_grader = lambda *args, **kwargs: (
        SimpleNamespace(grade=grade)
    )
    modules["claw_eval.graders.llm_judge"].LLMJudge = object
    modules["claw_eval.models.scoring"].compute_task_score = lambda value: 0.75
    modules["claw_eval.models.scoring"].is_pass = lambda value: True
    modules["claw_eval.models.task"].TaskDefinition = SimpleNamespace(
        from_yaml=lambda path: SimpleNamespace(task_id="T001", env_snapshot_commands=[])
    )
    modules["claw_eval.trace.reader"].load_trace = lambda path: (
        SimpleNamespace(trace_id="trace-1", task_id="T001"),
        [],
        [],
        [],
        {},
        {},
    )
    source = Path(__file__).parents[1] / "src" / "ce_runner" / "grader_runner.py"
    spec = importlib.util.spec_from_file_location("atomic_grader_under_test", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def trace(tmp_path: Path) -> Path:
    path = tmp_path / "trace.jsonl"
    events = [
        {"type": "trace_start", "trace_id": "trace-1", "task_id": "T001"},
        {
            "type": "message",
            "message": {"role": "assistant", "content": "original evidence"},
        },
        {
            "type": "trace_end",
            "scores": {"custom": 7},
            "task_score": 0.0,
            "passed": False,
        },
        {"type": "grading_result", "task_score": 0.0},
    ]
    path.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    return path


@pytest.mark.parametrize(
    ("index", "event"),
    [
        (0, {"type": "message", "trace_id": "trace-1"}),
        (1, {"type": "trace_start", "trace_id": "trace-1", "task_id": "T001"}),
        (2, {"type": "tool_dispatch", "trace_id": "other"}),
        (2, {"type": "audit_snapshot", "trace_id": "other"}),
        (3, {"type": "trace_end", "trace_id": "trace-1"}),
        (3, {"type": "message", "trace_id": "trace-1"}),
        (4, {"type": "grading_result", "trace_id": "other"}),
    ],
)
def test_mixed_trace_rejected_before_grading(
    grader_module: ModuleType,
    trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    index: int,
    event: dict[str, Any],
) -> None:
    lines = trace.read_text(encoding="utf-8").splitlines()
    lines.insert(index, json.dumps(event))
    trace.write_text("\n".join(lines) + "\n", encoding="utf-8")
    original = trace.read_bytes()

    def unexpected_lookup(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("Mixed evidence must be rejected before looking up a grader")

    monkeypatch.setattr(grader_module, "get_grader", unexpected_lookup)
    with pytest.raises(ValueError, match="Cannot grade trace"):
        grader_module.grade_trace(str(trace), "task.yaml")
    assert trace.read_bytes() == original


@pytest.mark.parametrize(
    "row",
    [
        '{"type":"tool_dispatch","response_status":503,"response_status":200}',
        r'{"type":"tool_dispatch","response_status":200,"response_st\u0061tus":503}',
        '{"type":"message","message":{"private":"one","private":"two"}}',
        '{"type":"trace_end","failure_modes":["error"],"failure_modes":[]}',
    ],
)
def test_regrade_rejects_duplicate_evidence_before_grader_lookup(
    grader_module: ModuleType, trace: Path, monkeypatch: pytest.MonkeyPatch, row: str
) -> None:
    lines = trace.read_text(encoding="utf-8").splitlines()
    index = 2 if "failure_modes" in row else 1
    lines[index] = "\n" + row
    trace.write_text("\n".join(lines), encoding="utf-8")
    original = trace.read_bytes()

    def unexpected_lookup(*args, **kwargs):
        pytest.fail("ambiguous evidence reached the grader")

    monkeypatch.setattr(grader_module, "get_grader", unexpected_lookup)
    with pytest.raises(
        ValueError, match=f"Duplicate JSON field at line {index + 2}"
    ) as e:
        grader_module.grade_trace(str(trace), "task.yaml")
    assert "private" not in str(e.value)
    assert trace.read_bytes() == original


def test_concatenated_trials_preserve_both_grades(
    grader_module: ModuleType, trace: Path
) -> None:
    original = trace.read_bytes() * 2
    trace.write_bytes(original)
    with pytest.raises(ValueError, match="Cannot grade trace"):
        grader_module.grade_trace(str(trace), "task.yaml")
    assert trace.read_bytes() == original


@pytest.mark.parametrize("prior_grade", [False, True])
def test_native_loop_failure_preserves_trace_before_grading(
    grader_module: ModuleType,
    trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    prior_grade: bool,
) -> None:
    lines = trace.read_text(encoding="utf-8").splitlines()
    end = json.loads(lines[2])
    end["failure_modes"] = ["TimeoutError: offline response deadline"]
    lines[2] = json.dumps(end)
    original = ("\n".join(lines if prior_grade else lines[:3]) + "\n").encode()
    trace.write_bytes(original)

    def unexpected_lookup(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("An interrupted agent loop must be retried before grading")

    monkeypatch.setattr(grader_module, "get_grader", unexpected_lookup)
    with pytest.raises(ValueError, match=r"trace_end\.failure_modes") as exc:
        grader_module.grade_trace(str(trace), "task.yaml")
    assert "offline response deadline" not in str(exc.value)
    assert trace.read_bytes() == original


def test_prior_grade_failure_does_not_block_regrading(
    grader_module: ModuleType, trace: Path
) -> None:
    events = [json.loads(line) for line in trace.read_bytes().splitlines()]
    events[2]["failure_modes"] = []
    events[3]["failure_modes"] = ["incomplete_answer"]
    trace.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")

    assert grader_module.grade_trace(str(trace), "task.yaml")["passed"] is True


def test_regrade_single_trace_without_end(
    grader_module: ModuleType, trace: Path
) -> None:
    lines = trace.read_text(encoding="utf-8").splitlines()
    trace.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")
    for _ in range(2):
        assert grader_module.grade_trace(str(trace), "task.yaml")["task_score"] == 0.75
    events = [
        json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()
    ]
    assert [e["type"] for e in events] == ["trace_start", "message", "grading_result"]
    assert events[-1]["trace_id"] == "trace-1"


def test_mismatched_task_preserves_trace_before_grader_lookup(
    grader_module: ModuleType, trace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = trace.read_bytes()
    monkeypatch.setattr(
        grader_module.TaskDefinition,
        "from_yaml",
        lambda path: SimpleNamespace(task_id="T002"),
    )

    def unexpected_lookup(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("A task mismatch must be rejected before looking up a grader")

    monkeypatch.setattr(grader_module, "get_grader", unexpected_lookup)
    with pytest.raises(ValueError, match=r"trace.*T001.*task definition.*T002"):
        grader_module.grade_trace(str(trace), "task.yaml")
    assert trace.read_bytes() == original


def test_overflow_in_tool_response_preserves_original_trace(
    grader_module: ModuleType, trace: Path
) -> None:
    lines = trace.read_text(encoding="utf-8").splitlines()
    # This JSON number overflows a Python float when the runner reads it.
    lines[1] = (
        '{"type":"tool_dispatch","trace_id":"trace-1","tool_use_id":"u",'
        '"tool_name":"query","endpoint_url":"local","response_body":{"delta":1e400}}'
    )
    trace.write_text("\n".join(lines) + "\n", encoding="utf-8")
    original = trace.read_bytes()

    with pytest.raises(ValueError, match="Cannot serialize graded trace event 2"):
        grader_module.grade_trace(str(trace), "task.yaml")
    assert trace.read_bytes() == original
    assert not list(trace.parent.glob(".ce-grade-*.tmp"))


@pytest.mark.parametrize("score", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_grade_preserves_original_trace(
    grader_module: ModuleType,
    trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    score: float,
) -> None:
    original = trace.read_bytes()
    monkeypatch.setattr(grader_module, "compute_task_score", lambda _: score)

    with pytest.raises(ValueError, match="Cannot serialize graded trace event 3"):
        grader_module.grade_trace(str(trace), "task.yaml")
    assert trace.read_bytes() == original
    assert not list(trace.parent.glob(".ce-grade-*.tmp"))


def test_serialization_failure_preserves_original_trace(
    grader_module: ModuleType, trace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = trace.read_bytes()
    dumps = json.dumps
    calls = 0

    def fail_once(value: Any, **kwargs: Any) -> str:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise TypeError("injected serialization failure")
        return dumps(value, **kwargs)

    monkeypatch.setattr(grader_module.json, "dumps", fail_once)
    error = None
    try:
        grader_module.grade_trace(str(trace), "task.yaml")
    except TypeError as exc:
        error = exc

    assert trace.read_bytes() == original
    assert error is not None and "injected serialization failure" in str(error)
    assert sorted(path.name for path in trace.parent.iterdir()) == [trace.name]


def test_replacement_failure_preserves_original_trace(
    grader_module: ModuleType, trace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = trace.read_bytes()

    def fail_replace(source: Any, destination: Any) -> None:
        raise PermissionError("injected replacement failure")

    monkeypatch.setattr(grader_module.os, "replace", fail_replace)
    with pytest.raises(PermissionError, match="injected replacement failure"):
        grader_module.grade_trace(str(trace), "task.yaml")
    assert trace.read_bytes() == original
    assert sorted(path.name for path in trace.parent.iterdir()) == [trace.name]


def test_partial_temporary_write_preserves_original_trace(
    grader_module: ModuleType, trace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = trace.read_bytes()

    def failing_temporary(*args: Any, **kwargs: Any) -> Any:
        output = NamedTemporaryFile(*args, **kwargs)
        write = output.write

        def fail_after_partial_write(text: str) -> int:
            write(text[:5])
            raise OSError("injected disk write failure")

        output.write = fail_after_partial_write
        return output

    monkeypatch.setattr(grader_module, "NamedTemporaryFile", failing_temporary)
    with pytest.raises(OSError, match="injected disk write failure"):
        grader_module.grade_trace(str(trace), "task.yaml")
    assert trace.read_bytes() == original
    assert sorted(path.name for path in trace.parent.iterdir()) == [trace.name]


def test_readers_keep_original_until_complete_trace_is_ready(
    grader_module: ModuleType, trace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = trace.read_bytes()
    dumps = json.dumps
    observed = []

    def observe(value: Any, **kwargs: Any) -> str:
        observed.append(trace.read_bytes())
        return dumps(value, **kwargs)

    monkeypatch.setattr(grader_module.json, "dumps", observe)
    grader_module.grade_trace(str(trace), "task.yaml")
    assert observed and all(contents == original for contents in observed)
    assert trace.read_bytes() != original


def test_regrading_preserves_evidence_and_replaces_prior_score(
    grader_module: ModuleType, trace: Path
) -> None:
    for _ in range(2):
        result = grader_module.grade_trace(str(trace), "task.yaml")
        assert result["passed"] is True
    events = [
        json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()
    ]
    assert [event["type"] for event in events] == [
        "trace_start",
        "message",
        "trace_end",
        "grading_result",
    ]
    assert events[1]["message"]["content"] == "original evidence"
    assert events[2]["scores"]["custom"] == 7
    assert events[2]["task_score"] == events[3]["task_score"] == 0.75
    assert events[2]["passed"] is True
    assert sorted(path.name for path in trace.parent.iterdir()) == [trace.name]


def test_unicode_evidence_remains_utf8(grader_module: ModuleType, trace: Path) -> None:
    contents = trace.read_text(encoding="utf-8").replace(
        "original evidence", "完整工具证据 🌱"
    )
    trace.write_text(contents, encoding="utf-8")
    grader_module.grade_trace(str(trace), "task.yaml")
    events = [
        json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()
    ]
    assert events[1]["message"]["content"] == "完整工具证据 🌱"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_existing_permission_bits_are_retained(
    grader_module: ModuleType, trace: Path
) -> None:
    trace.chmod(0o640)
    grader_module.grade_trace(str(trace), "task.yaml")
    assert stat.S_IMODE(trace.stat().st_mode) == 0o640


@pytest.mark.skipif(
    os.name == "nt", reason="symlink creation requires platform privileges"
)
def test_symlink_trace_keeps_link_and_updates_target(
    grader_module: ModuleType, trace: Path
) -> None:
    alias = trace.with_name("linked.jsonl")
    alias.symlink_to(trace.name)
    grader_module.grade_trace(str(alias), "task.yaml")
    assert alias.is_symlink()
    assert alias.read_bytes() == trace.read_bytes()
    assert (
        json.loads(trace.read_text(encoding="utf-8").splitlines()[-1])["type"]
        == "grading_result"
    )


@pytest.mark.parametrize("replace_file", [True, False])
def test_grading_preserves_changed_evidence(
    grader_module: ModuleType, trace: Path, monkeypatch: pytest.MonkeyPatch, replace_file: bool
) -> None:
    updated = trace.read_bytes().replace(b"original evidence", b"new evidence from a retry")
    score = grader_module.compute_task_score

    def retry_during_grading(scores: Any) -> float:
        if replace_file:
            retry = trace.with_suffix(".retry")
            retry.write_bytes(updated)
            retry.replace(trace)
        else:
            trace.write_bytes(updated)
        return score(scores)

    monkeypatch.setattr(grader_module, "compute_task_score", retry_during_grading)
    with pytest.raises(RuntimeError, match="trace changed"):
        grader_module.grade_trace(str(trace), "task.yaml")
    assert trace.read_bytes() == updated
    assert not list(trace.parent.glob(".ce-grade-*.tmp"))


def test_cli_reports_trace_conflict_before_publication(
    grader_module: ModuleType, trace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def competing_grade(scores: Any) -> float:
        replacement = trace.with_suffix(".other")
        replacement.write_bytes(trace.read_bytes())
        replacement.replace(trace)
        return 0.25

    monkeypatch.setattr(grader_module, "compute_task_score", competing_grade)
    monkeypatch.setattr(
        sys,
        "argv",
        ["grader_runner", "--trace", str(trace), "--task-yaml", "task.yaml"],
    )
    with pytest.raises(SystemExit) as stopped:
        grader_module.main()
    assert stopped.value.code == 75


@pytest.mark.parametrize("prior_grade", [False, True])
def test_cli_waits_for_trace_end_before_replacing_open_writer(
    grader_module: ModuleType,
    trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prior_grade: bool,
) -> None:
    start, message, end, grade = trace.read_bytes().splitlines(keepends=True)
    pending = start + message + (grade if prior_grade else b"")
    trace.write_bytes(pending)
    monkeypatch.setattr(
        sys, "argv", ["grader_runner", "--trace", str(trace), "--task-yaml", "task.yaml"]
    )

    def unexpected_lookup(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("A live trace must not reach the grader")

    # Like TraceWriter, keep the same append handle across the grading attempt.
    with trace.open("ab") as writer:
        with monkeypatch.context() as patch:
            patch.setattr(grader_module, "get_grader", unexpected_lookup)
            with pytest.raises(SystemExit) as stopped:
                grader_module.main()
        assert stopped.value.code == 75
        assert "trace_end" in capsys.readouterr().err
        assert trace.read_bytes() == pending
        assert os.path.samestat(trace.stat(), os.fstat(writer.fileno()))
        writer.write(end)

    assert trace.read_bytes() == pending + end
    grader_module.main()
    events = [json.loads(line) for line in trace.read_bytes().splitlines()]
    assert [event["type"] for event in events] == [
        "trace_start", "message", "trace_end", "grading_result"
    ]
    assert events[-1]["task_score"] == 0.75


def test_cli_legacy_archive_still_checks_failed_end(
    grader_module: ModuleType, trace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "grader_runner", "--trace", str(trace), "--task-yaml", "task.yaml",
            "--allow-missing-trace-end",
        ],
    )
    start, message, end, _ = trace.read_bytes().splitlines(keepends=True)
    trace.write_bytes(start + message)
    grader_module.main()
    assert json.loads(trace.read_bytes().splitlines()[-1])["passed"] is True

    failed = dict(json.loads(end), failure_modes=["timeout"])
    original = start + message + json.dumps(failed).encode() + b"\n"
    trace.write_bytes(original)
    with pytest.raises(ValueError, match="failure_modes"):
        grader_module.main()
    assert trace.read_bytes() == original


def test_peer_digest_visits_a_shared_grader_once(tmp_path: Path) -> None:
    from ce_runner._common import task_grader_digest

    entry = tmp_path / "T001"
    source = b'load_peer_grader("T002")\nload_peer_grader("T003")'
    for name in ("T002", "T003", "T004"):
        (tmp_path / name).mkdir()
    for name in ("T002", "T003"):
        (tmp_path / name / "grader.py").write_bytes(b'load_peer_grader("T004")')
    shared = tmp_path / "T004" / "grader.py"
    shared.write_bytes(b"credit = 1")
    selected = task_grader_digest(entry, "T001", source=source)
    parts = ["selected-peer-root-v1", hashlib.sha256(source).hexdigest()]
    for name in ("T002", "T003", "T004"):
        data = (tmp_path / name / "grader.py").read_bytes()
        parts.append(f"{name}:{hashlib.sha256(data).hexdigest()}")
    assert selected == hashlib.sha256("\n".join(parts).encode()).hexdigest()
    shared.write_bytes(b"credit = 0")
    assert task_grader_digest(entry, "T001", source=source) != selected

    # Discovery must terminate even when an invalid grader refers back to a peer.
    shared.write_bytes(b'load_peer_grader("T002")')
    cyclic = task_grader_digest(entry, "T001", source=source)
    assert cyclic and cyclic != selected


def test_old_peer_digest_cannot_certify_the_executed_grader(tmp_path: Path) -> None:
    from ce_runner._common import task_grader_digest

    entry = tmp_path / "T001"
    source = b'load_peer_grader("T002")'
    peer = tmp_path / "T002" / "grader.py"
    peer.parent.mkdir()
    peer.write_bytes(b"local")
    own = hashlib.sha256(source).hexdigest()
    sibling = hashlib.sha256(peer.read_bytes()).hexdigest()
    old = hashlib.sha256(f"{own}\nT002:{sibling}".encode()).hexdigest()
    digest = task_grader_digest(entry, "T001", source=source)
    assert digest and digest != old
    direct = f"selected-peer-root-v1\n{own}\nT002:{sibling}"
    assert digest == hashlib.sha256(direct.encode()).hexdigest()
    standalone = b"score = 1"
    assert (
        task_grader_digest(entry, "T001", source=standalone)
        == hashlib.sha256(standalone).hexdigest()
    )


@pytest.mark.parametrize("queued", [True, False])
@pytest.mark.parametrize(
    "mode", ["selected", "missing", "explicit", "positional", "same"]
)
def test_worker_uses_selected_peer_root(
    grader_module: ModuleType,
    trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    queued: bool,
    mode: str,
) -> None:
    from ce_runner._common import task_grader_digest

    tasks = trace.parent / "selected"
    entry = tasks / "T001"
    entry.mkdir(parents=True)
    peer = tasks / "T002" / "grader.py"
    peer.parent.mkdir()
    if mode != "missing":
        peer.write_text("selected", encoding="utf-8")
    bundled = trace.parent / "bundled"
    (bundled / "T002").mkdir(parents=True)
    (bundled / "T002" / "grader.py").write_text("bundled", encoding="utf-8")
    root_arg = {
        "explicit": f", tasks_dir={str(bundled)!r}",
        "positional": f", {str(bundled)!r}",
        "same": f", tasks_dir={str(tasks)!r}",
    }.get(mode, "")
    (entry / "grader.py").write_text(
        "from claw_eval.graders.base import load_peer_grader\n"
        f"class Local(load_peer_grader('T002'{root_arg})): pass\n",
        encoding="utf-8",
    )
    seen = []
    base = ModuleType("claw_eval.graders.base")
    monkeypatch.setitem(sys.modules, base.__name__, base)
    registry = grader_module.get_grader

    class AbstractGrader:
        def __init__(self) -> None:
            self.grade = registry().grade

    def load(task_id: str, tasks_dir: Path = bundled) -> type:
        source = Path(tasks_dir) / task_id / "grader.py"
        seen.append(source.read_text(encoding="utf-8"))
        return AbstractGrader

    base.AbstractGrader = AbstractGrader
    base.load_peer_grader = load
    argv = ["grader", "--trace", str(trace), "--task-yaml", str(entry / "task.yaml")]
    if queued:
        digest = task_grader_digest(entry, "T001")
        assert digest
        argv.extend(["--expected-grader-sha256", digest])
    else:

        def lookup(*args: Any, **kwargs: Any) -> AbstractGrader:
            if mode == "explicit":
                return base.load_peer_grader("T002", tasks_dir=bundled)()
            if mode == "positional":
                return base.load_peer_grader("T002", bundled)()
            if mode == "same":
                return base.load_peer_grader("T002", tasks_dir=tasks)()
            return base.load_peer_grader("T002")()

        monkeypatch.setattr(grader_module, "get_grader", lookup)
    monkeypatch.setattr(sys, "argv", argv)
    before = trace.read_bytes()
    override = mode in ("explicit", "positional")
    if queued and override:
        with pytest.raises(SystemExit) as exc:
            grader_module.main()
        assert exc.value.code == getattr(os, "EX_TEMPFAIL", 75)
        assert seen == []
        assert trace.read_bytes() == before
    elif mode == "missing":
        with pytest.raises(FileNotFoundError):
            grader_module.main()
        assert trace.read_bytes() == before
    else:
        grader_module.main()
        assert seen == ["bundled" if override else "selected"]
    assert base.load_peer_grader is load


@pytest.mark.parametrize("replacement", ["score = 0.2", "score = ???"])
@pytest.mark.parametrize("redirected", [False, True])
def test_cli_loads_current_grader_source(
    grader_module: ModuleType, trace: Path, monkeypatch: pytest.MonkeyPatch,
    replacement: str, redirected: bool,
) -> None:
    prefix = str(trace.parent / "cache") if redirected else None
    monkeypatch.setattr(sys, "pycache_prefix", prefix)
    source = trace.parent / "grader.py"
    source.write_text("score = 0.9", encoding="utf-8")
    stamp = source.stat().st_mtime_ns
    cache = Path(py_compile.compile(
        str(source), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
    ))
    cached = cache.read_bytes()
    source.write_text(replacement, encoding="utf-8")
    os.utime(source, ns=(stamp, stamp))
    original = trace.read_bytes()
    registry = grader_module.get_grader

    def load(*args: Any, **kwargs: Any) -> Any:
        spec = importlib.util.spec_from_file_location("test_task_grader", source)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        assert module.score == 0.2
        return registry(*args, **kwargs)

    monkeypatch.setattr(grader_module, "get_grader", load)
    monkeypatch.setattr(sys, "argv", [
        "grader", "--trace", str(trace), "--task-yaml", str(trace.parent / "task.yaml"),
    ])
    if "???" in replacement:
        with pytest.raises(SyntaxError):
            grader_module.main()
        assert trace.read_bytes() == original
    else:
        grader_module.main()
        assert trace.read_bytes() != original
    assert sys.pycache_prefix == prefix
    assert cache.read_bytes() == cached


@pytest.mark.parametrize("change", ["edit", "remove", "appear", "during_load", "post_remove", "swap", "unchanged"])
def test_batch_grader_revision(
    grader_module: ModuleType, trace: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    task = trace.parent / "alias" / "task.yaml"
    task.parent.mkdir()
    source = task.with_name("grader.py")
    original = b"from claw_eval.graders.base import AbstractGrader\nclass Local(AbstractGrader): pass\n"
    source.write_bytes(original)
    expected = "missing" if change == "appear" else hashlib.sha256(original).hexdigest()
    before = trace.read_bytes()
    loads = []

    class AbstractGrader:
        def __init__(self) -> None:
            loads.append(self.__class__.__module__)
            self.grade = grader_module.get_grader().grade
            if change == "during_load":
                source.write_bytes(b"new")

    base = ModuleType("claw_eval.graders.base")
    base.AbstractGrader = AbstractGrader
    monkeypatch.setitem(sys.modules, base.__name__, base)
    if change == "post_remove":
        open_path = Path.open

        def remove_before_open(path: Path, *args: Any, **kwargs: Any) -> Any:
            if path == source and loads:
                source.unlink()
            return open_path(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", remove_before_open)
    if change == "swap":
        loader = importlib.machinery.SourceFileLoader
        read = loader.get_data

        def swap(self: Any, path: str) -> bytes:
            if Path(path) != source:
                return read(self, path)
            try:
                source.write_bytes(b"raise AssertionError('unverified source executed')")
                return read(self, path)
            finally:
                source.write_bytes(original)

        monkeypatch.setattr(loader, "get_data", swap)
    monkeypatch.setattr(sys, "argv", [
        "grader", "--trace", str(trace), "--task-yaml", str(task),
        "--expected-grader-sha256", expected,
    ])
    if change == "edit":
        source.write_bytes(b"new")
    if change == "remove":
        source.unlink()
    if change == "unchanged":
        grader_module.main()
        assert loads == ["task_grader_T001"]
        assert trace.read_bytes() != before
    else:
        with pytest.raises(SystemExit) as stopped:
            grader_module.main()
        assert stopped.value.code == getattr(os, "EX_TEMPFAIL", 75)
        assert loads == (["task_grader_T001"] if change in ("during_load", "post_remove") else [])
        assert trace.read_bytes() == before
