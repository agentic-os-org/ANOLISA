"""Offline regression tests for grader_runner and phase_grade path validation."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from ce_runner import grader_paths, pipeline

_GRADER_FILE = Path(__file__).resolve().parents[1] / "src" / "ce_runner" / "grader_runner.py"


def _load_grader_runner(monkeypatch: pytest.MonkeyPatch) -> Any:
    stubs = {n: ModuleType(n) for n in (
        "claw_eval", "claw_eval.graders", "claw_eval.graders.registry",
        "claw_eval.graders.llm_judge", "claw_eval.models", "claw_eval.models.scoring",
        "claw_eval.models.task", "claw_eval.trace", "claw_eval.trace.reader",
    )}
    for n, m in stubs.items():
        monkeypatch.setitem(sys.modules, n, m)
    stubs["claw_eval.graders.registry"].get_grader = lambda *a, **kw: None  # type: ignore[attr-defined]
    stubs["claw_eval.graders.llm_judge"].LLMJudge = object  # type: ignore[attr-defined]
    stubs["claw_eval.models.scoring"].compute_task_score = lambda s: 1.0  # type: ignore[attr-defined]
    stubs["claw_eval.models.scoring"].is_pass = lambda s: True  # type: ignore[attr-defined]
    stubs["claw_eval.models.task"].TaskDefinition = SimpleNamespace(from_yaml=lambda p: None)  # type: ignore[attr-defined]
    stubs["claw_eval.trace.reader"].load_trace = lambda p: None  # type: ignore[attr-defined]
    spec = importlib.util.spec_from_file_location("test_grader_runner_mod", _GRADER_FILE)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("bad", ["", "   ", "a\x00.jsonl", "a\n.jsonl", "a\x7f.jsonl", "a\x85.jsonl", ".", ".."])
def test_normalize_rejects_blank_control_chars_and_dot_dirs(bad: str) -> None:
    with pytest.raises(ValueError):
        grader_paths.normalize_grader_file_path(bad, label="--trace")


def test_normalize_spaces_dot_tilde_posix_backslash_and_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert grader_paths.normalize_grader_file_path(" trace .jsonl ", label="--trace") == " trace .jsonl "
    assert Path(grader_paths.normalize_grader_file_path("./~/trace.jsonl", label="--trace")) == tmp_path / "~" / "trace.jsonl"
    monkeypatch.setattr(os, "sep", "/")
    monkeypatch.setattr(os, "altsep", None)
    assert grader_paths.normalize_grader_file_path("trace\\", label="--trace") == "trace\\"
    with pytest.raises(ValueError, match="not a directory"):
        grader_paths.normalize_grader_file_path("trace/", label="--trace")
    home_key = "USERPROFILE" if os.name == "nt" else "HOME"
    monkeypatch.setenv(home_key, "   ")
    with pytest.raises(ValueError, match="home directory is unavailable"):
        grader_paths.normalize_grader_file_path("~/trace.jsonl", label="--trace")
    for k in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(Path, "home", lambda: (_ for _ in ()).throw(RuntimeError("no home")))
    with pytest.raises(ValueError, match="home directory is unavailable"):
        grader_paths.normalize_grader_file_path("~/trace.jsonl", label="--trace")
    monkeypatch.setenv(home_key, str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert Path(grader_paths.normalize_grader_file_path("~/trace.jsonl", label="--trace")) == tmp_path / "trace.jsonl"


def test_validate_dir_non_dir_ancestor_and_non_object_snapshot(tmp_path: Path) -> None:
    regular = tmp_path / "regular.txt"
    regular.write_text("ok", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        grader_paths.validate_grader_file_path(tmp_path, label="--trace")
    with pytest.raises(ValueError, match="parent path is not a directory"):
        grader_paths.validate_grader_file_path(regular / "sub" / "trace.jsonl", label="--trace")
    bad_json = tmp_path / "env_snapshot.json"
    bad_json.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        grader_paths.load_env_snapshot_file(bad_json)


@pytest.mark.parametrize("extra", [["--env-snapshot", ""], ["--task-snapshot", ""], ["--env-snapshot", "bad\x85.json"]])
def test_grader_cli_and_apis_reject_invalid_inputs_before_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: list[str]
) -> None:
    mod = _load_grader_runner(monkeypatch)
    trace, task_yaml, snap = tmp_path / "trace.jsonl", tmp_path / "task.yaml", tmp_path / "snap.json"
    trace.write_text("{}\n", encoding="utf-8")
    task_yaml.write_text("task_id: T1\n", encoding="utf-8")
    snap.write_text("[]", encoding="utf-8")
    called: list[str] = []
    monkeypatch.setattr(mod, "TemporaryDirectory", lambda **kw: called.append("tmp"))
    monkeypatch.setattr(mod, "grade_trace", lambda *a, **kw: called.append("grade"))
    for argv_extra in (extra, ["--env-snapshot", str(snap)]):
        monkeypatch.setattr(sys, "argv", ["grader_runner", "--trace", str(trace), "--task-yaml", str(task_yaml), *argv_extra])
        with pytest.raises(SystemExit) as exc:
            mod.main()
        assert exc.value.code == 2
    mod2 = _load_grader_runner(monkeypatch)
    monkeypatch.setattr(mod2.TaskDefinition, "from_yaml", lambda *a: called.append("yaml"))
    with pytest.raises(ValueError, match="JSON object"):
        mod2.grade_trace(trace, task_yaml, env_snapshot_data=[])
    with pytest.raises(ValueError, match="parent path is not a directory"):
        mod2.grade_trace(trace / "child.jsonl", task_yaml)
    monkeypatch.setattr(pipeline.subprocess, "run", lambda *a, **kw: called.append("subproc"))
    with pytest.raises(ValueError, match="control characters"):
        pipeline.phase_grade(str(tmp_path / "t\x85.jsonl"), str(task_yaml), None)
    with pytest.raises(ValueError, match="non-empty"):
        pipeline.phase_grade(str(trace), str(task_yaml), None, env_snapshot_path="   ")
    assert called == [] and list(tmp_path.glob("grader_*.err.log")) == []
