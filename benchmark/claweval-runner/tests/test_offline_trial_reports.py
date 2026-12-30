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

"""Verify opt-in deterministic trial reports without a second model call."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "generate_trial_reports.py"


@pytest.fixture
def reporter(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("offline_reporter", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _inputs(tmp_path: Path) -> tuple[Path, Path]:
    tasks = tmp_path / "tasks"
    task = tasks / "T001_example"
    task.mkdir(parents=True)
    (task / "task.yaml").write_text(
        "task_id: T001_example\ntask_name: 测试任务\n"
        "primary_dimensions: [correctness]\njudge_rubric: 计算准确\n",
        encoding="utf-8",
    )
    traces = tmp_path / "traces"
    traces.mkdir()
    events = {
        "passed": [{"type": "grading_result", "passed": True, "task_score": 1}],
        "failed": [
            {
                "type": "grading_result",
                "passed": False,
                "task_score": 0.25,
                "scores": {"correctness": 0.25, "communication": 0.1},
                "judge_calls": [{"score": 0.25, "reasoning": "答案不正确"}],
            },
            {"type": "trace_end", "total_turns": 3, "wall_time_s": 5},
        ],
        "missing": [{"type": "trace_end", "total_turns": 2}],
    }
    for trial, content in events.items():
        (traces / f"T001_example_{trial}.jsonl").write_text(
            "\n".join(json.dumps(event, ensure_ascii=False) for event in content),
            encoding="utf-8",
        )
    return tasks, traces


def test_offline_cli_works_without_sdk_or_credentials(tmp_path: Path) -> None:
    tasks, traces = _inputs(tmp_path)
    blocker = tmp_path / "no_sdk"
    blocker.mkdir()
    (blocker / "sitecustomize.py").write_text(
        "import builtins\n"
        "original_import = builtins.__import__\n"
        "def guarded_import(name, *args, **kwargs):\n"
        "    if name == 'openai' or name.startswith('openai.'):\n"
        "        raise ImportError('OpenAI SDK intentionally unavailable')\n"
        "    return original_import(name, *args, **kwargs)\n"
        "builtins.__import__ = guarded_import\n",
        encoding="utf-8",
    )
    output = tmp_path / "reports"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--no-llm",
            "--trace-dir",
            str(traces),
            "--tasks-dir",
            str(tasks),
            "--output-dir",
            str(output),
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(blocker)},
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    reports = {
        p.stem.rsplit("_", 1)[-1]: json.loads(p.read_text(encoding="utf-8"))
        for p in output.glob("*.json")
    }
    assert {name: report["status"] for name, report in reports.items()} == {
        "passed": "succ",
        "failed": "fail",
        "missing": "error",
    }
    failed = reports["failed"]
    assert failed["task_name"] == "测试任务"
    assert failed["task_score"] == 0.25
    assert failed["scores"] == {"correctness": 0.25, "communication": 0.1}
    assert failed["failure_reason"][0]["reasoning"] == "答案不正确"
    assert failed["failure_reason"][1]["low_dimension_scores"] == {"correctness": 0.25}
    assert failed["task_judge_rubric"] == "计算准确"
    assert (failed["total_turns"], failed["wall_time_s"]) == (3, 5)
    assert all("failure_classification" not in report for report in reports.values())
    assert "Done: 1 succ, 1 fail, 1 error" in result.stdout
    assert "LLM classification: disabled (--no-llm)" in result.stdout


@pytest.mark.parametrize("source", ["config", "trace"])
def test_report_collision_keeps_all_inputs_and_prior_reports(tmp_path: Path, source: str) -> None:
    tasks, traces = _inputs(tmp_path)
    output = tmp_path / "reports"
    output.mkdir()
    first = output / "T001_example_failed.json"
    first.write_bytes(b"prior report")
    extra = []
    if source == "config":
        config = output / "T001_example_passed.json"
        config.write_text('{"defaults": {}}', encoding="utf-8")
        extra = ["--config", f"~/reports/{config.name}"]
    else:
        # Publishing the first report would change a later trace before it is read.
        trace = traces / "T001_example_passed.jsonl"
        trace.replace(first)
        try:
            trace.symlink_to(first)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
            trace.hardlink_to(first)
    before = {p: p.read_bytes() for p in output.iterdir()}
    inputs = {p: p.read_bytes() for p in traces.iterdir()}

    result = subprocess.run(
        [
            sys.executable, str(SCRIPT), "--no-llm", "--trace-dir", str(traces),
            "--tasks-dir", str(tasks), "--output-dir", str(output), *extra,
        ],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
        capture_output=True, text=True, encoding="utf-8",
    )
    assert result.returncode == 1
    assert "would overwrite input" in result.stderr
    assert "--output-dir" in result.stderr
    assert "Traceback" not in result.stderr
    assert {p: p.read_bytes() for p in output.iterdir()} == before
    assert {p: p.read_bytes() for p in traces.iterdir()} == inputs


def test_unselected_report_name_does_not_block_export(tmp_path: Path) -> None:
    tasks, traces = _inputs(tmp_path)
    output = tmp_path / "reports"
    output.mkdir()
    config = output / "T002_other_trial.json"
    config.write_bytes(b"{}")
    (traces / "T002_other_trial.jsonl").write_bytes(b"{}")
    result = subprocess.run(
        [
            sys.executable, str(SCRIPT), "--no-llm", "--config", str(config),
            "--task-id", "T001_example", "--trace-dir", str(traces),
            "--tasks-dir", str(tasks), "--output-dir", str(output),
        ],
        capture_output=True, text=True, encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert config.read_bytes() == b"{}"
    assert {p.stem for p in output.glob("T001_*.json")} == {
        "T001_example_passed", "T001_example_failed", "T001_example_missing",
    }


def test_unknown_offline_selection_stops_before_output(
    tmp_path: Path, reporter: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks, traces = _inputs(tmp_path)
    destination = tmp_path / "reports"
    monkeypatch.setattr(sys, "argv", [
        str(SCRIPT), "--no-llm", "--task-id", "T999_absent",
        "--tasks-dir", str(tasks), "--trace-dir", str(traces),
        "--output-dir", str(destination),
    ])
    with pytest.raises(SystemExit) as error:
        reporter.main()
    assert error.value.code == 2
    assert not destination.exists()


def test_blank_yaml_judge_settings_fail_before_writing_reports(
    reporter: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tasks, traces = _inputs(tmp_path)
    config = tmp_path / "config.yaml"
    config.write_text(
        "judge:\n  api_key: '   '\n  model_id: '  '\n",
        encoding="utf-8",
    )
    destination = tmp_path / "reports"
    monkeypatch.setattr(reporter, "llm_classify_failure", lambda *args: pytest.fail("classifier called"))
    monkeypatch.setattr(sys, "argv", [
        str(SCRIPT), "--config", str(config),
        "--tasks-dir", str(tasks), "--trace-dir", str(traces),
        "--output-dir", str(destination),
    ])
    with pytest.raises(SystemExit) as error:
        reporter.main()
    assert error.value.code == 1
    assert "judge api_key is not configured" in capsys.readouterr().err
    assert not destination.exists()


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_invalid_trace_directory_stops_before_output(
    tmp_path: Path, reporter: ModuleType, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], kind: str,
) -> None:
    traces = tmp_path / "traces"
    if kind == "file":
        traces.touch()
    destination = tmp_path / "reports"
    monkeypatch.setattr(sys, "argv", [
        str(SCRIPT), "--no-llm", "--trace-dir", str(traces),
        "--output-dir", str(destination),
    ])
    with pytest.raises(SystemExit) as error:
        reporter.main()
    assert error.value.code == 2
    assert str(traces) in capsys.readouterr().err
    assert not destination.exists()


def test_empty_trace_directory_is_valid(
    tmp_path: Path, reporter: ModuleType, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    traces = tmp_path / "traces"
    traces.mkdir()
    destination = tmp_path / "reports"
    monkeypatch.setattr(sys, "argv", [
        str(SCRIPT), "--no-llm", "--trace-dir", str(traces),
        "--output-dir", str(destination),
    ])
    reporter.main()
    assert "Found 0 trace files" in capsys.readouterr().out
    assert destination.is_dir()


def test_offline_flag_preserves_shared_config(
    reporter: ModuleType, tmp_path: Path
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("judge:\n  model_id: unused\n", encoding="utf-8")
    args = SimpleNamespace(
        trace_dir=None,
        tasks_dir=None,
        output_dir=None,
        judge_model=None,
        judge_base_url=None,
        judge_api_key=None,
        no_llm=True,
    )
    settings = reporter.load_config(str(config), args)
    args.no_llm = False
    assert settings == reporter.load_config(str(config), args)
    assert settings["trace_dir"] == str(tmp_path / "traces")
    assert settings["judge_model_id"] == "unused"


@pytest.mark.parametrize("classify", [None, True, False])
def test_process_keeps_default_classification(
    reporter: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    classify: bool | None,
) -> None:
    tasks, traces = _inputs(tmp_path)
    calls = []
    monkeypatch.setattr(
        reporter,
        "llm_classify_failure",
        lambda *args: calls.append(args) or {"category": "incorrect_execution"},
    )
    settings = {
        "tasks_dir": str(tasks),
        "judge_api_key": "test-key",
        "judge_base_url": "http://example.invalid",
        "judge_model_id": "test-model",
    }
    if classify is not None:
        settings["classify_failures"] = classify
    _, report = reporter.process_one_trace(
        str(traces / "T001_example_failed.jsonl"), settings
    )
    assert len(calls) == (0 if classify is False else 1)
    assert ("failure_classification" in report) is (classify is not False)


def test_default_main_classifies_only_failed_trials(
    reporter: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tasks, traces = _inputs(tmp_path)
    output = tmp_path / "reports"
    calls = []
    classification = {"category": "incorrect_execution", "key_reason_zh": "错误"}
    monkeypatch.setattr(
        reporter,
        "llm_classify_failure",
        lambda *args: calls.append(args) or classification,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(SCRIPT),
            "--trace-dir",
            str(traces),
            "--tasks-dir",
            str(tasks),
            "--output-dir",
            str(output),
            "--judge-api-key",
            "test-key",
            "--judge-model",
            "test-model",
        ],
    )
    reporter.main()
    assert len(calls) == 1
    failed = json.loads(
        (output / "T001_example_failed.json").read_text(encoding="utf-8")
    )
    assert failed["failure_classification"] == classification
    assert "LLM classification: 1 ok, 0 errors" in capsys.readouterr().out


@pytest.mark.parametrize(
    "extra, message", [([], "api_key"), (["--judge-api-key", "test"], "model_id")]
)
def test_default_cli_still_requires_judge_config(
    tmp_path: Path, extra: list[str], message: str
) -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--output-dir",
            str(tmp_path / "reports"),
            *extra,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 1
    assert message in result.stderr
    assert not (tmp_path / "reports").exists()


@pytest.mark.parametrize("bad_config", ["", "   ", "missing.yaml", "dir", "bad.yaml"])
def test_invalid_config_exits_cleanly_without_traceback(
    tmp_path: Path, reporter: ModuleType, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], bad_config: str,
) -> None:
    if bad_config == "dir":
        arg = str(tmp_path)
    elif bad_config == "bad.yaml":
        malformed = tmp_path / "bad.yaml"
        malformed.write_text("judge: [unterminated\n", encoding="utf-8")
        arg = str(malformed)
    elif bad_config == "missing.yaml":
        arg = str(tmp_path / "missing.yaml")
    else:
        arg = bad_config
    destination = tmp_path / "reports"
    monkeypatch.setattr(sys, "argv", [
        str(SCRIPT), "--no-llm", "--config", arg, "--output-dir", str(destination),
    ])
    with pytest.raises(SystemExit) as error:
        reporter.main()
    assert error.value.code == 1
    assert "failed to load configuration" in capsys.readouterr().err
    assert not destination.exists()


def test_missing_trace_dir_is_reported_before_task_id_selection(
    tmp_path: Path, reporter: ModuleType, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "missing-traces"
    destination = tmp_path / "reports"
    monkeypatch.setattr(sys, "argv", [
        str(SCRIPT), "--no-llm", "--trace-dir", str(missing),
        "--task-id", "T001_example", "--output-dir", str(destination),
    ])
    with pytest.raises(SystemExit) as error:
        reporter.main()
    assert error.value.code == 2
    assert "--trace-dir is not a directory" in capsys.readouterr().err
    assert not destination.exists()


def test_output_dir_file_and_write_oserror_fail_cleanly(
    tmp_path: Path, reporter: ModuleType, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tasks, traces = _inputs(tmp_path)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("occupied", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [
        str(SCRIPT), "--no-llm", "--trace-dir", str(traces),
        "--tasks-dir", str(tasks), "--output-dir", str(blocker),
    ])
    with pytest.raises(SystemExit) as error:
        reporter.main()
    assert error.value.code == 2
    assert "--output-dir is not a directory" in capsys.readouterr().err

    destination = tmp_path / "reports"
    monkeypatch.setattr(
        reporter, "write_report_atomically",
        lambda *_args: (_ for _ in ()).throw(PermissionError("read-only")),
    )
    monkeypatch.setattr(sys, "argv", [
        str(SCRIPT), "--no-llm", "--trace-dir", str(traces),
        "--tasks-dir", str(tasks), "--output-dir", str(destination),
    ])
    with pytest.raises(SystemExit) as error:
        reporter.main()
    assert error.value.code == 1
    assert "failed to write report" in capsys.readouterr().err


@pytest.mark.parametrize("blank_home", ["", "   "])
@pytest.mark.parametrize(
    "cli_args",
    [
        ["--config", "~/config.yaml"],
        ["--trace-dir", "~/traces"],
        ["--output-dir", "~/reports"],
    ],
    ids=["config", "trace-dir", "output-dir"],
)
def test_blank_home_tilde_paths_fail_cleanly_before_output(
    tmp_path: Path,
    reporter: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    blank_home: str,
    cli_args: list[str],
) -> None:
    monkeypatch.setenv("HOME", blank_home)
    monkeypatch.setenv("USERPROFILE", blank_home)
    monkeypatch.delenv("HOMEDRIVE", raising=False)
    monkeypatch.delenv("HOMEPATH", raising=False)

    destination = tmp_path / "reports"
    argv = [str(SCRIPT), "--no-llm", *cli_args]
    if "--output-dir" not in cli_args:
        argv.extend(["--output-dir", str(destination)])
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as error:
        reporter.main()
    assert error.value.code == 1
    err = capsys.readouterr().err
    assert "failed to load configuration" in err
    assert "home directory is unavailable" in err
    assert not destination.exists()
