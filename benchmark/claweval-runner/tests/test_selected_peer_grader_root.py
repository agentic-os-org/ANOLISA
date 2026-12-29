# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from ce_runner._common import task_grader_digest

GRADER_RUNNER = Path(__file__).resolve().parents[1] / "src" / "ce_runner" / "grader_runner.py"


def _load_grader_runner(monkeypatch: pytest.MonkeyPatch, base: ModuleType):
    stubs = {
        "claw_eval": ModuleType("claw_eval"),
        "claw_eval.graders": ModuleType("claw_eval.graders"),
        "claw_eval.graders.base": base,
        "claw_eval.graders.registry": ModuleType("claw_eval.graders.registry"),
        "claw_eval.graders.llm_judge": ModuleType("claw_eval.graders.llm_judge"),
        "claw_eval.models": ModuleType("claw_eval.models"),
        "claw_eval.models.scoring": ModuleType("claw_eval.models.scoring"),
        "claw_eval.models.task": ModuleType("claw_eval.models.task"),
        "claw_eval.trace": ModuleType("claw_eval.trace"),
        "claw_eval.trace.reader": ModuleType("claw_eval.trace.reader"),
    }
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)
    stubs["claw_eval.graders.registry"].get_grader = lambda *a, **k: None
    stubs["claw_eval.graders.llm_judge"].LLMJudge = object
    stubs["claw_eval.models.scoring"].compute_task_score = lambda s: 1.0
    stubs["claw_eval.models.scoring"].is_pass = lambda s: True
    stubs["claw_eval.models.task"].TaskDefinition = SimpleNamespace(from_yaml=lambda p: None)
    stubs["claw_eval.trace.reader"].load_trace = lambda p: None
    spec = importlib.util.spec_from_file_location("test_selected_peer_grader_runner", GRADER_RUNNER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_batch_grader_resolves_peer_from_selected_tasks_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed = tmp_path / "installed" / "T043"
    installed.mkdir(parents=True)
    (installed / "grader.py").write_text(
        "from claw_eval.graders.base import AbstractGrader\n"
        "class Peer(AbstractGrader):\n    score = 0.9\n",
        encoding="utf-8",
    )
    tasks = tmp_path / "tasks"
    peer = tasks / "T043"
    peer.mkdir(parents=True)
    (peer / "grader.py").write_text(
        "from claw_eval.graders.base import AbstractGrader\n"
        "class Peer(AbstractGrader):\n    score = 0.2\n",
        encoding="utf-8",
    )
    task = tasks / "T044"
    task.mkdir()
    (task / "grader.py").write_text(
        "from claw_eval.graders.base import AbstractGrader, load_peer_grader\n"
        "_Base = load_peer_grader('T043')\n"
        "class Grader(_Base):\n    pass\n",
        encoding="utf-8",
    )
    calls = []

    class AbstractGrader:
        pass

    def load_peer_grader(task_id, tasks_dir=None):
        calls.append((task_id, tasks_dir))
        root = Path(tasks_dir) if tasks_dir else tmp_path / "installed"
        path = root / task_id / "grader.py"
        spec = importlib.util.spec_from_file_location(f"peer_{task_id}_{len(calls)}", path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        exec(compile(path.read_bytes(), str(path), "exec"), vars(module))
        for value in vars(module).values():
            if isinstance(value, type) and value.__module__ == module.__name__:
                return value
        raise AssertionError("no peer class")

    base = ModuleType("claw_eval.graders.base")
    base.AbstractGrader = AbstractGrader
    base.load_peer_grader = load_peer_grader
    runner = _load_grader_runner(monkeypatch, base)
    expected = task_grader_digest(task, "T044")
    assert expected is not None
    grader = runner._load_batch_grader(task, "T044", expected)
    assert grader.score == 0.2
    assert calls == [("T043", str(tasks))]
    assert base.load_peer_grader is load_peer_grader
