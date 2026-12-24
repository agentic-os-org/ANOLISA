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

"""Regression tests for ClawEval atomic trace/report publication and fresh compare selection."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import session_trace_converter as stc

CONVERTER = REPO_ROOT / "src" / "ce_runner" / "session_trace_converter.py"
COMPARE_SCRIPT = REPO_ROOT / "scripts" / "run_task_compare.py"
REPORTER_SCRIPT = REPO_ROOT / "scripts" / "generate_trial_reports.py"


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_minimal_session(path: Path) -> None:
    events = [
        {"type": "message", "timestamp": "2026-06-01T10:00:00.000Z", "message": {"role": "user", "content": [{"type": "text", "text": "hello"}]}},
        {"type": "message", "timestamp": "2026-06-01T10:00:02.000Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}], "usage": {"input": 10, "output": 5}}},
    ]
    path.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events), encoding="utf-8")


def test_converter_cli_reads_utf8_under_c_locale_and_writes_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = tmp_path / "session.jsonl"
    _write_minimal_session(session)
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text("task_id: T001zh_utf8\ndescription: 中文描述 café\nservices: []\ntools: []\n", encoding="utf-8")
    audit_json = tmp_path / "audit.json"
    audit_json.write_text(json.dumps({"mail": {"note": "季度 café"}}, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "out" / "trace.jsonl"
    env = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8=0", str(CONVERTER), "--session", str(session), "--task-yaml", str(task_yaml), "--output", str(out), "--audit-data", str(audit_json)],
        env=env, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert proc.returncode == 0, proc.stderr
    events = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line]
    assert any(e["type"] == "audit_snapshot" and e["audit_data"] == {"note": "季度 café"} for e in events)

    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("- list\n", encoding="utf-8")
    with pytest.raises(ValueError, match="mapping"):
        stc.load_task_yaml(str(bad_yaml))

    original = '{"type":"trace_start","task_id":"keep"}\n'
    out.write_text(original, encoding="utf-8")
    monkeypatch.setattr(stc.os, "replace", lambda _s, _d: (_ for _ in ()).throw(OSError("replace fail")))
    with pytest.raises(OSError, match="replace fail"):
        stc.convert_session_to_trace(str(session), {"task_id": "T1", "services": [], "tools": []}, str(out), preloaded_audit_data={})
    assert out.read_text(encoding="utf-8") == original
    assert list(out.parent.iterdir()) == [out]


def test_task_compare_ignores_stale_traces_and_exits_nonzero_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load("ce_cmp_flagship", COMPARE_SCRIPT)
    monkeypatch.setattr(mod, "CLAW_EVAL_DIR", tmp_path)
    old_dir = tmp_path / "traces" / "old"
    old_dir.mkdir(parents=True)
    (old_dir / "T001_old.jsonl").write_text("old\n", encoding="utf-8")
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    assert mod.run_native(tmp_path / "tasks" / "T001") is None

    fresh = old_dir / "T001_fresh.jsonl"
    task_dir = tmp_path / "tasks" / "T001"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text("task_id: T001\n", encoding="utf-8")
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **kw: (fresh.write_text("new\n", encoding="utf-8"), SimpleNamespace(returncode=0))[1])
    assert mod.run_ce_runner(task_dir) == fresh

    fresh_n = old_dir / "T001_fresh_n.jsonl"
    fresh_c = old_dir / "T001_fresh_c.jsonl"
    monkeypatch.setattr(mod, "run_native_batch", lambda **_kw: (fresh_n.write_text("n\n", encoding="utf-8"), {"T001": fresh_n, "T002": None})[1])
    monkeypatch.setattr(mod, "run_ce_runner_batch", lambda **_kw: (fresh_c.write_text("c\n", encoding="utf-8"), {"T001": fresh_c, "T002": None})[1])
    args = SimpleNamespace(mode="both", tasks=["T001", "T002"], tasks_file=None, range_str=None, tag=None, prefix=None, filter_str=None, config=None, sandbox=False, sandbox_image=None, timeout=60, parallel=2)
    with pytest.raises(SystemExit) as exc:
        mod._run_batch_mode(args)
    assert exc.value.code == 1
    assert "Compare traces:" in capsys.readouterr().out


def test_converter_publishes_long_trace_name(tmp_path: Path) -> None:
    session = tmp_path / "session.jsonl"
    _write_minimal_session(session)
    trace = tmp_path / ("T001_" + "测" * 80 + ".jsonl")
    trace.touch()
    stc.convert_session_to_trace(
        str(session), {"task_id": "T001", "services": [], "tools": []},
        str(trace), preloaded_audit_data={},
    )
    assert json.loads(trace.read_text(encoding="utf-8").splitlines()[0])["type"] == "trace_start"


def test_offline_reports_publish_long_trace_name(tmp_path: Path) -> None:
    traces = tmp_path / "traces"
    traces.mkdir()
    trace = traces / ("T001_" + "测" * 80 + ".jsonl")
    trace.write_text(
        '{"type":"grading_result","passed":true,"task_score":1}\n', encoding="utf-8"
    )
    reports = tmp_path / "reports"
    result = subprocess.run(
        [sys.executable, str(REPORTER_SCRIPT), "--no-llm",
         "--trace-dir", str(traces), "--output-dir", str(reports)],
        capture_output=True, text=True, encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    target = reports / trace.with_suffix(".json").name
    assert json.loads(target.read_text(encoding="utf-8"))["status"] == "succ"
    assert list(reports.iterdir()) == [target]


def test_trial_report_atomic_write_preserves_original_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(REPORTER_SCRIPT.parent))
    mod = _load("ce_rep_flagship", REPORTER_SCRIPT)
    target = tmp_path / "T001_t1.json"
    original = '{"status":"succ"}\n'
    target.write_text(original, encoding="utf-8")
    monkeypatch.setattr(mod.os, "replace", lambda _s, _d: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        mod.write_report_atomically({"status": "fail"}, target)
    assert target.read_text(encoding="utf-8") == original
    assert list(tmp_path.iterdir()) == [target]
