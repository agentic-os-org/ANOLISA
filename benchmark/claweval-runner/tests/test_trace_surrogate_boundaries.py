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

"""Trace conversion and grading must reject unencodable text before writing."""

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from ce_runner.session_trace_converter import convert_session_to_trace

_RUNNER_SRC = Path(__file__).resolve().parents[1] / "src" / "ce_runner"


def _write_session(path: Path, assistant_text: str, *, ensure_ascii: bool = False) -> Path:
    events = [
        {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "hello"}]}},
        {"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": assistant_text}]}},
    ]
    path.write_text(
        "".join(json.dumps(event, ensure_ascii=ensure_ascii) + "\n" for event in events),
        encoding="utf-8",
    )
    return path


def _convert(session: Path, output: Path, **kwargs) -> dict:
    task = {"task_id": "T001", "services": [], "tools": []}
    return convert_session_to_trace(
        str(session), task, str(output), preloaded_audit_data={}, **kwargs
    )


@pytest.mark.parametrize("existing", [False, True])
def test_converter_rejects_lone_surrogate_before_writing(tmp_path: Path, existing: bool) -> None:
    session = _write_session(tmp_path / "session.jsonl", "bad" + chr(0xD800), ensure_ascii=True)
    output = tmp_path / "trace.jsonl"
    if existing:
        output.write_bytes(b'{"type": "trace_start", "trace_id": "prior"}\n')
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}

    with pytest.raises(ValueError, match=r"Cannot serialize trace event \d+: text cannot be encoded as UTF-8"):
        _convert(session, output)

    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before
    assert not list(tmp_path.glob(".ce-trace-*.tmp"))


def test_converter_rejects_lone_surrogate_in_preloaded_audit(tmp_path: Path) -> None:
    session = _write_session(tmp_path / "session.jsonl", "done")
    output = tmp_path / "trace.jsonl"
    original = b'{"type": "trace_start", "trace_id": "prior"}\n'
    output.write_bytes(original)
    audit = {"gmail": {"sent": [chr(0xD800)]}}

    with pytest.raises(ValueError, match=r"Cannot serialize trace event \d+: text cannot be encoded as UTF-8"):
        convert_session_to_trace(
            str(session),
            {"task_id": "T001", "services": [], "tools": []},
            str(output),
            preloaded_audit_data=audit,
        )

    assert output.read_bytes() == original
    assert not list(tmp_path.glob(".ce-trace-*.tmp"))


def test_converter_keeps_valid_non_bmp_unicode(tmp_path: Path) -> None:
    text = "中文" + chr(0x1F600)
    session = _write_session(tmp_path / "session.jsonl", text)
    output = tmp_path / "trace.jsonl"

    meta = _convert(session, output)

    assert meta["turns"] == 1
    events = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert events[-1]["final_text"] == text


def _load_grader(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    stubs = {
        name: ModuleType(name)
        for name in (
            "claw_eval",
            "claw_eval.graders",
            "claw_eval.graders.registry",
            "claw_eval.graders.llm_judge",
            "claw_eval.models",
            "claw_eval.models.scoring",
            "claw_eval.models.task",
            "claw_eval.trace",
            "claw_eval.trace.reader",
        )
    }
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)
    stubs["claw_eval.graders.registry"].get_grader = lambda *args, **kwargs: None
    stubs["claw_eval.graders.llm_judge"].LLMJudge = object
    stubs["claw_eval.models.scoring"].compute_task_score = lambda scores: 1.0
    stubs["claw_eval.models.scoring"].is_pass = lambda score: True
    stubs["claw_eval.models.task"].TaskDefinition = SimpleNamespace(from_yaml=lambda path: None)
    stubs["claw_eval.trace.reader"].load_trace = lambda path: None
    spec = importlib.util.spec_from_file_location(
        "surrogate_grader_under_test", _RUNNER_SRC / "grader_runner.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "bad_event",
    [
        {"type": "message", "text": "bad" + chr(0xD800)},
        {chr(0xDC00): 1},
    ],
)
def test_graded_trace_rejects_lone_surrogate_and_preserves_previous_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_event: dict
) -> None:
    module = _load_grader(monkeypatch)
    trace = tmp_path / "trace.jsonl"
    original = b'{"type": "trace_start", "trace_id": "t1"}\n'
    trace.write_bytes(original)
    version = module._trace_version(trace)

    with pytest.raises(ValueError, match=r"Cannot serialize graded trace event 2: text cannot be encoded as UTF-8"):
        module._publish_graded_trace(
            trace, [{"type": "trace_start", "trace_id": "t1"}, bad_event], version
        )

    assert trace.read_bytes() == original
    assert list(tmp_path.iterdir()) == [trace]


def test_graded_trace_keeps_valid_non_bmp_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_grader(monkeypatch)
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(b'{"type": "trace_start", "trace_id": "t1"}\n')
    version = module._trace_version(trace)
    text = "中文" + chr(0x1F600)

    module._publish_graded_trace(trace, [{"type": "trace_start", "text": text}], version)

    assert json.loads(trace.read_text(encoding="utf-8").splitlines()[0])["text"] == text
