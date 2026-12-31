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

"""Regression tests for redacting credentials in logged model URLs."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

RUNNER_ROOT = Path(__file__).resolve().parent.parent
RUNNER_SRC = RUNNER_ROOT / "src"
SCRIPTS = RUNNER_ROOT / "scripts"
if str(RUNNER_SRC) not in sys.path:
    sys.path.insert(0, str(RUNNER_SRC))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://user:secret@example.com/v1", "https://***@example.com/v1"),
        (
            "https://user:secret@example.com/v1/chat?api-version=1#top",
            "https://***@example.com/v1/chat?api-version=1#top",
        ),
        ("https://user@example.com/v1", "https://***@example.com/v1"),
        ("https://user:p@ss@example.com:8443/v1", "https://***@example.com:8443/v1"),
        ("https://example.com/v1", "https://example.com/v1"),
        ("http://127.0.0.1:8000/v1", "http://127.0.0.1:8000/v1"),
        ("https://[bad", "<invalid-url>"),
        (None, "<invalid-url>"),
    ],
)
def test_redact_url_masks_only_embedded_userinfo(raw: object, expected: str) -> None:
    from ce_runner.redaction import redact_url

    assert redact_url(raw) == expected


@pytest.mark.parametrize("module_name", ["ce_runner.redaction", "url_redaction"])
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://api.example.org/v1?api-key=SECRET",
            "https://api.example.org/v1?api-key=***",
        ),
        (
            "https://api.example.org/v1?api-key=SECRET&api-version=2024-01-01",
            "https://api.example.org/v1?api-key=***&api-version=2024-01-01",
        ),
        (
            "https://api.example.org/v1?token=SECRET#sig=signature",
            "https://api.example.org/v1?token=***#sig=***",
        ),
        (
            "https://user:secret@api.example.org/v1?key=abc&region=west",
            "https://***@api.example.org/v1?key=***&region=west",
        ),
        (
            "https://api.example.org/v1?api%2Dkey=abc&access%5Ftoken=xyz",
            "https://api.example.org/v1?api%2Dkey=***&access%5Ftoken=***",
        ),
        (
            "https://api.example.org/v1?monkey=7&author=me&empty=&flag",
            "https://api.example.org/v1?monkey=7&author=me&empty=&flag",
        ),
        (
            "https://[bad/v1?key=malformed",
            "<invalid-url>",
        ),
    ],
)
def test_redact_url_masks_query_and_fragment_credentials(
    module_name: str, raw: str, expected: str
) -> None:
    module = importlib.import_module(module_name)

    assert module.redact_url(raw) == expected


@pytest.mark.parametrize("module_name", ["ce_runner.redaction", "url_redaction"])
def test_redact_text_masks_urls_but_keeps_surrounding_text(module_name: str) -> None:
    module = importlib.import_module(module_name)
    text = (
        "request https://user:secret@api.example.org/v1?api-key=abc&api-version=1 "
        "failed after https://judge.example/v1?token=xyz"
    )

    redacted = module.redact_text(text)

    assert redacted == (
        "request https://***@api.example.org/v1?api-key=***&api-version=1 "
        "failed after https://judge.example/v1?token=***"
    )
    assert "secret" not in redacted
    assert "abc" not in redacted
    assert "xyz" not in redacted


def test_check_api_key_masks_query_credentials_in_header_and_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec = importlib.util.spec_from_file_location(
        "redaction_check_api_key", SCRIPTS / "check_api_key.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    raw = "https://api.example.org/v1?api-key=SECRET&api-version=2024-01-01"
    failure = {
        "ok": False,
        "error": f"APIConnectionError: request to {raw} failed",
        "latency_ms": 3,
        "reply": "",
    }
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(module, "test_one", lambda *args, **kwargs: failure)
        rc = module.main(["--api-key", "sk-1234567890abcd", "--base-url", raw, "--model-id", "m"])

    assert rc == 1
    output = capsys.readouterr().out
    masked = "https://api.example.org/v1?api-key=***&api-version=2024-01-01"
    assert f"[cli] m @ {masked}" in output
    assert f"request to {masked} failed" in output
    assert "SECRET" not in output


def test_check_judge_multimodal_masks_query_credentials_in_header_and_error(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = importlib.util.spec_from_file_location(
        "redaction_check_judge_query", SCRIPTS / "check_judge_multimodal.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    raw = "https://judge.example/v1?api-key=SECRET&api-version=2024-01-01"
    masked = "https://judge.example/v1?api-key=***&api-version=2024-01-01"

    monkeypatch.setattr(module, "check_multimodal", lambda *args, **kwargs: True)
    with pytest.raises(SystemExit) as raised:
        module.main(["--model", "vl", "--api-key", "k", "--base-url", raw])
    assert raised.value.code == 0
    output = capsys.readouterr().out
    assert f"Base URL:    {masked}" in output
    assert "SECRET" not in output

    def fail(model: str, base_url: str, api_key: str, *args: Any, **kwargs: Any) -> bool:
        raise RuntimeError(f"probe failed for {base_url}")

    monkeypatch.setattr(module, "check_multimodal", fail)
    with pytest.raises(SystemExit) as raised:
        module.main(["--model", "vl", "--api-key", "k", "--base-url", raw])
    assert raised.value.code == 1
    output = capsys.readouterr().out
    assert f"probe failed for {masked}" in output
    assert "SECRET" not in output


def test_check_judge_multimodal_redacts_base_url_and_error(capsys, monkeypatch) -> None:
    spec = importlib.util.spec_from_file_location(
        "redaction_check_judge_multimodal", SCRIPTS / "check_judge_multimodal.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    raw = "https://user:secret@example.test/v1"

    monkeypatch.setattr(module, "check_multimodal", lambda *args, **kwargs: True)
    with pytest.raises(SystemExit) as raised:
        module.main(["--model", "vl", "--api-key", "k", "--base-url", raw])
    assert raised.value.code == 0
    output = capsys.readouterr().out
    assert "https://***@example.test/v1" in output
    assert "secret" not in output

    def fail(model: str, base_url: str, api_key: str, *args: Any, **kwargs: Any) -> bool:
        raise RuntimeError(f"probe failed for {base_url}")

    monkeypatch.setattr(module, "check_multimodal", fail)
    with pytest.raises(SystemExit) as raised:
        module.main(["--model", "vl", "--api-key", "k", "--base-url", raw])
    assert raised.value.code == 1
    output = capsys.readouterr().out
    assert "probe failed for https://***@example.test/v1" in output
    assert "secret" not in output


def test_batch_logs_redact_model_and_judge_urls(tmp_path: Path, monkeypatch) -> None:
    from ce_runner import batch_resume, batch_runner

    tasks_root = tmp_path / "tasks"
    task_dir = tasks_root / "T001"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text(
        "task_id: T001\ntask_name: Name T001\ndifficulty: easy\n", encoding="utf-8"
    )
    trace = tmp_path / "trace"
    trace.mkdir()
    entry = {
        "task_id": "T001",
        "trial": {
            "trial": 1,
            "task_score": 0.9,
            "passed": True,
            "completion": 0.9,
            "robustness": 0.9,
            "communication": 0.9,
            "safety": 1.0,
            "error": None,
            "wall_time_s": 1.5,
            "session_id": "sid-T001-t1",
            "trace_file": "",
            "session_archive_file": None,
            "session_origin_file": "",
        },
    }
    batch_resume.write_batch_checkpoint(
        trace,
        [entry],
        task_meta={"T001": {"task_name": "Name T001", "difficulty": "easy"}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
    )
    for name in (
        "require_valid_config",
        "ensure_user_session_persistent",
        "find_missing_fixtures",
        "cleanup_mock_services",
        "kill_mcp_bridges",
        "cleanup_parallel_workers",
        "reap_orphan_agent_processes",
        "stop_gateway",
        "attach_log_file",
        "detach_log_file",
    ):
        monkeypatch.setattr(batch_runner, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(batch_runner, "restart_gateway", lambda *args, **kwargs: True)
    messages: list[str] = []
    monkeypatch.setattr(batch_runner, "log", messages.append)
    args = types.SimpleNamespace(
        tasks_dir=str(tasks_root),
        tag=None,
        range=None,
        filter=None,
        prefix=None,
        tasks_file=None,
        tasks_string=None,
        parallel=1,
        grade_parallel=1,
        chunk_size=1,
        config=None,
        timeout=30,
        trials=1,
        sandbox_image=None,
        trace_prefix="test",
        skip_preflight=True,
        resume_from=str(trace),
        retry_failed=False,
    )
    batch_runner.run_batch(
        args,
        get_judge_config=lambda _cfg: {
            "api_key": "judge-key",
            "base_url": "https://judge-user:judge-secret@judge.example/v1?api-key=judge-query&api-version=2024",
            "model": "judge-x",
        },
        get_model_config=lambda _cfg: {
            "api_key": "model-key",
            "base_url": "https://model-user:model-secret@model.example/v1?token=model-query&region=west",
            "model_id": "model-x",
        },
        get_user_agent_config=lambda _cfg: {},
        discover_tasks=lambda _dir, **kwargs: [str(task_dir)],
    )
    joined = "\n".join(messages)
    assert (
        "Model: model-x @ https://***@model.example/v1?token=***&region=west"
        in joined
    )
    assert (
        "Judge: judge-x @ https://***@judge.example/v1?api-key=***&api-version=2024"
        in joined
    )
    for secret in ("model-secret", "judge-secret", "model-query", "judge-query"):
        assert secret not in joined


@pytest.fixture
def grader_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Load grader_runner.py with deterministic offline stubs."""
    names = [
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
    modules = {name: ModuleType(name) for name in names}
    for name, mod in modules.items():
        monkeypatch.setitem(sys.modules, name, mod)
    scores = SimpleNamespace(
        completion=0.8,
        robustness=0.85,
        communication=0.9,
        safety=1.0,
        efficiency_turns=3,
        efficiency_tokens=420,
        efficiency_wall_time_s=4.5,
    )

    class FakeLLMJudge:
        def __init__(self, model_id: str = "", api_key: Any = None, base_url: str = "") -> None:
            self.model_id = model_id
            self.base_url = base_url

        def get_call_log(self) -> list[dict[str, Any]]:
            return [{"model_id": self.model_id}]

    def grade(*args: Any, **kwargs: Any) -> SimpleNamespace:
        return scores

    modules["claw_eval.graders.registry"].get_grader = lambda *args, **kwargs: SimpleNamespace(grade=grade)
    modules["claw_eval.graders.llm_judge"].LLMJudge = FakeLLMJudge
    modules["claw_eval.models.scoring"].compute_task_score = lambda value: 0.85
    modules["claw_eval.models.scoring"].is_pass = lambda value: True
    task = SimpleNamespace(task_id="T001", env_snapshot_commands=[])
    modules["claw_eval.models.task"].TaskDefinition = SimpleNamespace(from_yaml=lambda path: task)
    modules["claw_eval.trace.reader"].load_trace = lambda path: (
        SimpleNamespace(trace_id="trace-1", task_id="T001"),
        [],
        [],
        [],
        {},
        {},
    )
    spec = importlib.util.spec_from_file_location(
        "redaction_grader_under_test", RUNNER_SRC / "ce_runner" / "grader_runner.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return SimpleNamespace(module=module)


@pytest.fixture
def sample_trace(tmp_path: Path) -> Path:
    path = tmp_path / "trace.jsonl"
    events = [
        {"type": "trace_start", "trace_id": "trace-1", "task_id": "T001"},
        {"type": "message", "message": {"role": "assistant", "content": "done"}},
        {"type": "trace_end", "scores": {"custom": 3}, "task_score": 0.0, "passed": False},
    ]
    path.write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")
    return path


def test_grader_logs_redact_judge_url(grader_env: SimpleNamespace, sample_trace: Path, capsys) -> None:
    grader_env.module.grade_trace(
        str(sample_trace),
        "task.yaml",
        judge_config={
            "model": "judge-x",
            "base_url": (
                "https://judge-user:judge-secret@judge.example/v1"
                "?api-key=judge-query&api-version=2024"
            ),
            "api_key": "judge-key",
        },
    )
    stderr = capsys.readouterr().err
    assert (
        "[grader]   judge: judge-x @ https://***@judge.example/v1"
        "?api-key=***&api-version=2024"
    ) in stderr
    for secret in ("judge-secret", "judge-query"):
        assert secret not in stderr
