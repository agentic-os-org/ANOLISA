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

import errno
import importlib.util
import json
import os
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _script(name: str, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        f"batch_report_{name}", SCRIPTS / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _batch(root: Path, name: str, modified: int) -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "batch_results.json").write_text("[]", encoding="utf-8")
    os.utime(directory, (modified, modified))
    return directory


def _newer_single(root: Path) -> None:
    directory = root / "single-task"
    directory.mkdir(parents=True)
    (directory / "trial.jsonl").write_text("{}", encoding="utf-8")
    os.utime(directory, (300, 300))


def test_summary_ignores_unrelated_files_added_to_older_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("summarize_results", monkeypatch)
    root = tmp_path / "claw-eval" / "traces"
    old = _batch(root, "old-batch", 100)
    expected = _batch(root, "new-batch", 200)
    os.utime(old / "batch_results.json", (100, 100))
    os.utime(expected / "batch_results.json", (200, 200))
    (old / "notes.txt").touch()
    assert module.find_latest_trace_dir(tmp_path) == expected


def test_default_summary_ignores_newer_single_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("summarize_results", monkeypatch)
    root = tmp_path / "claw-eval" / "traces"
    _batch(root, "old-batch", 100)
    expected = _batch(root, "new-batch", 200)
    _newer_single(root)
    assert module.find_latest_trace_dir(tmp_path) == expected


@pytest.mark.parametrize(
    "configured", ["traces", "custom-traces", "absolute", "direct-batch"]
)
def test_config_summary_resolves_usable_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: str
) -> None:
    module = _script("summarize_results", monkeypatch)
    config_dir = tmp_path / "claw-eval"
    config_dir.mkdir()
    root = config_dir / (configured if configured != "absolute" else "absolute-root")
    expected = _batch(root, "batch", 100)
    _newer_single(root)
    trace_value = str(root) if configured == "absolute" else configured
    if configured == "direct-batch":
        trace_value = str(expected)
    config = config_dir / "config.yaml"
    config.write_text(f"defaults:\n  trace_dir: {trace_value}\n", encoding="utf-8")
    args = Namespace(input=None, config=str(config))
    assert module.resolve_input(args) == expected / "batch_results.json"


@pytest.mark.parametrize("settings", ["defaults: null", "defaults:\n  trace_dir: null", "defaults:\n  trace_dir: ''"])
def test_summary_uses_default_trace_root_for_unset_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: str
) -> None:
    module = _script("summarize_results", monkeypatch)
    config = tmp_path / "config.yaml"
    config.write_text(settings, encoding="utf-8")
    expected = _batch(tmp_path / "traces", "campaign", 100)
    _batch(tmp_path, "unrelated", 200)

    assert module.resolve_input(Namespace(input=None, config=str(config))) == expected / "batch_results.json"


@pytest.mark.parametrize("settings", ["- bad", "defaults: []", "defaults:\n  trace_dir: false", "defaults:\n  trace_dir: 1"])
def test_summary_explains_invalid_trace_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], settings: str
) -> None:
    module = _script("summarize_results", monkeypatch)
    config = tmp_path / "config.yaml"
    config.write_text(settings, encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        module.resolve_input(Namespace(input=None, config=str(config)))
    assert error.value.code == 1
    assert str(config) in capsys.readouterr().err


def test_explicit_input_remains_authoritative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("summarize_results", monkeypatch)
    path = tmp_path / "custom.json"
    assert (
        module.resolve_input(Namespace(input=str(path), config="missing.yaml")) == path
    )


def test_summary_explicit_input_allows_missing_config_and_existing_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("summarize_results", monkeypatch)
    batch = _batch(tmp_path, "run", 100) / "batch_results.json"
    output = tmp_path / "summary.txt"
    output.write_bytes(b"previous")
    missing = tmp_path / "missing.yaml"
    monkeypatch.setattr(
        sys, "argv", ["summary", "-i", str(batch), "-c", str(missing), "-o", str(output)]
    )
    module.main()
    assert "Summary: 0 tasks" in output.read_text(encoding="utf-8")
    assert not missing.exists()


def test_no_completed_batch_reports_no_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _script("summarize_results", monkeypatch)
    _newer_single(tmp_path / "claw-eval" / "traces")
    monkeypatch.setattr(module, "DEFAULT_BASE_DIR", tmp_path)
    with pytest.raises(SystemExit) as error:
        module.resolve_input(Namespace(input=None, config=None))
    assert error.value.code == 1
    assert "Use --input" in capsys.readouterr().err


@pytest.mark.parametrize("direct", [False, True])
def test_analysis_chooses_batch_before_judge_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    direct: bool,
) -> None:
    module = _script("analyze", monkeypatch)
    root = tmp_path / "traces"
    expected = _batch(root, "batch", 100)
    (expected / "trace-1.jsonl").write_text("{}", encoding="utf-8")
    _newer_single(root)
    if direct:
        root = expected
        (root / "sessions").mkdir()
    output_base = tmp_path / "results"
    settings = {
        "trace_dir": str(root),
        "tasks_dir": str(tmp_path),
        "judge_api_key": "",
        "judge_model_id": "",
    }
    monkeypatch.setattr(module, "load_config", lambda *args: settings)
    monkeypatch.setattr(
        sys, "argv", ["analyze.py", "--output-dir", str(output_base)]
    )
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 1
    output = capsys.readouterr().err
    assert f"Using latest trace dir: {expected}" in output.splitlines()
    assert "judge api_key not configured" in output
    assert not (output_base / "batch").exists()


@pytest.mark.parametrize("script", ["analyze", "generate_trial_reports"])
@pytest.mark.parametrize("failure", [errno.EACCES, errno.EIO])
def test_failed_trace_scan_is_not_an_empty_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    script: str,
    failure: int,
) -> None:
    module = _script(script, monkeypatch)
    batch = _batch(tmp_path, "batch", 100)
    (batch / "T001_case_a.jsonl").write_text("{}", encoding="utf-8")
    output = tmp_path / "output"
    saved = output / "batch" / "report.json"
    if script == "generate_trial_reports":
        saved = output / "T001_case_a.json"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"previous report")
    scan = os.scandir

    def unreadable(path):
        if path == batch or path == str(batch):
            raise OSError(failure, "cannot list traces", str(batch))
        return scan(path)

    args = [script, "--trace-dir", str(batch), "--output-dir", str(output)]
    if script == "generate_trial_reports":
        args.append("--no-llm")
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(os, "scandir", unreadable)

    with pytest.raises(SystemExit) as caught:
        module.main()

    assert caught.value.code == 1
    error = capsys.readouterr().err
    assert "cannot list traces" in error and str(batch) in error
    assert saved.read_bytes() == b"previous report"
    assert list(saved.parent.iterdir()) == [saved]


@pytest.mark.parametrize("direct", [False, True])
def test_archived_batch_renders_summary_without_judge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    direct: bool,
) -> None:
    module = _script("analyze", monkeypatch)
    root = tmp_path / "traces"
    expected = _batch(root, "batch", 100)
    _newer_single(root)
    if direct:
        root = expected
    output_base = tmp_path / "results"
    settings = {
        "trace_dir": str(root),
        "tasks_dir": str(tmp_path),
        "judge_api_key": "",
        "judge_model_id": "",
    }
    monkeypatch.setattr(module, "load_config", lambda *args: settings)
    monkeypatch.setattr(
        sys, "argv", ["analyze.py", "--output-dir", str(output_base)]
    )

    module.main()

    output_dir = output_base / "batch"
    assert (output_dir / "summary.txt").is_file()
    assert (output_dir / "summary.csv").is_file()
    assert (output_dir / "report.json").is_file()
    assert "Summary: 0 tasks, 0 passed (0.0%)" in (output_dir / "summary.txt").read_text(
        encoding="utf-8"
    )
    output = capsys.readouterr().err
    assert f"Using latest trace dir: {expected}" in output.splitlines()
    assert "Step 2: Reading" in output
    assert "Step 3: Building summary table" in output


@pytest.mark.parametrize(
    ("summary", "retained", "archived", "total", "passed", "rate"),
    [
        (
            {"trial_score_sum": "fsum", "mean_pass_at_1": 0.5},
            {},
            {"error": "timeout"},
            4,
            2,
            50.0,
        ),
        ({"trial_score_sum": "fsum"}, {}, {"trials": [], "pass_hat_k": 0.25}, 4, 3, 75.0),
        ({"trial_score_sum": "fsum"}, {}, {"avg_passed": False}, 2, 2, 100.0),
        ({"task_mean_sum": "fsum"}, {}, {"error": "worker failed"}, 2, 2, 100.0),
        (
            {"trial_score_sum": "fsum", "mean_pass_at_1": 0.5},
            {"trials": [{"passed": True}, {}], "pass_at_1": 1.0},
            {"error": "timeout"},
            4,
            2,
            50.0,
        ),
        (
            {"trial_score_sum": "fsum"},
            {"trials": [{"passed": None}, {}], "pass_hat_k": 0.25},
            {"error": "timeout"},
            4,
            1,
            25.0,
        ),
        (
            {"trial_score_sum": "fsum"},
            {"trials": [{"passed": True}, {}]},
            {"error": "timeout"},
            4,
            1,
            25.0,
        ),
    ],
)
def test_analyze_archived_trial_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    summary: dict,
    retained: dict,
    archived: dict,
    total: int,
    passed: int,
    rate: float,
) -> None:
    batch = _batch(tmp_path, "batch", 100)
    tasks = [
        {"task_id": "A", "trials": [{"passed": True}, {"passed": True}], **retained},
        {"task_id": "B", **archived},
    ]
    (batch / "batch_results.json").write_text(json.dumps(tasks), encoding="utf-8")
    (batch / "batch_summary.json").write_text(
        json.dumps({"trials_per_task": 2, **summary}), encoding="utf-8"
    )
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["analyze.py", "-t", str(batch), "-o", str(out)])
    _script("analyze", monkeypatch).main()

    report = json.loads((out / "batch/report.json").read_text(encoding="utf-8"))
    assert report["summary"]["total_trials"] == total
    assert report["summary"]["passed_trials"] == passed
    assert report["summary"]["trial_pass_rate"] == rate
    assert [row["passed"] for row in report["tasks"][0]["trials"]] == [
        trial.get("passed") for trial in tasks[0]["trials"]
    ]
    assert report["tasks"][1]["trials"] == []
    text = (out / "batch/summary.txt").read_text(encoding="utf-8")
    assert f"Trials: {total} total, {passed} passed ({rate}%)" in text


@pytest.mark.parametrize(
    ("total", "passed", "percent"),
    [(2001, 2000, 99.95), (2001, 1, 0.05), (3, 2, 66.7), (2, 2, 100.0), (2, 0, 0.0)],
)
def test_archived_pass_percentages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    total: int,
    passed: int,
    percent: float,
) -> None:
    batch = _batch(tmp_path, "batch", 100)
    source = batch / "batch_results.json"
    rows = [
        {
            "task_id": f"T{i}",
            "avg_passed": i < passed,
            "trials": [{"passed": i < passed}],
        }
        for i in range(total)
    ]
    source.write_text(json.dumps(rows), encoding="utf-8")
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["analyze.py", "-t", str(batch), "-o", str(out)])
    _script("analyze", monkeypatch).main()
    report = json.loads((out / "batch/report.json").read_text(encoding="utf-8"))
    assert report["summary"]["pass_rate"] == percent
    assert report["summary"]["trial_pass_rate"] == percent

    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["summarize_results.py", "--input", str(source)])
    _script("summarize_results", monkeypatch).main()
    saved = (out / "batch/summary.txt").read_text(encoding="utf-8")
    for table in (saved, capsys.readouterr().out):
        assert f"Summary: {total} tasks, {passed} passed ({percent}%)" in table
        assert f"Trials: {total} total, {passed} passed ({percent}%)" in table


@pytest.mark.parametrize("trace_arg", ["   ", " explicit batch "])
def test_analysis_uses_config_when_trace_override_is_blank(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trace_arg: str
) -> None:
    module = _script("analyze", monkeypatch)
    configured = _batch(tmp_path / "traces", "configured-batch", 100)
    explicit = _batch(tmp_path, " explicit batch ", 200)
    config = tmp_path / "config.yaml"
    config.write_text("defaults:\n  trace_dir: traces\n", encoding="utf-8")
    output = tmp_path / "output"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "analyze.py", "--config", str(config), "--trace-dir", trace_arg,
            "--output-dir", str(output),
        ],
    )

    module.main()

    selected = explicit if trace_arg.strip() else configured
    report = json.loads(
        (output / selected.name / "report.json").read_text(encoding="utf-8")
    )
    assert report["trace_name"] == selected.name
    other = configured if selected == explicit else explicit
    assert not (output / other.name).exists()


@pytest.mark.parametrize(
    ("cwd", "trace_arg"),
    [
        ("recorded", "."),
        ("recorded/child", ".."),
        ("recorded", "child/.."),
        (".", "recorded"),
    ],
)
def test_analysis_names_output_after_selected_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cwd: str, trace_arg: str
) -> None:
    module = _script("analyze", monkeypatch)
    batch = _batch(tmp_path, "recorded", 100)
    (batch / "child").mkdir()
    (batch / "batch_summary.json").write_text("{}", encoding="utf-8")
    output = tmp_path / "results"
    output.mkdir()
    names = ("summary.txt", "summary.csv", "report.json", "batch_summary.json")
    previous = [parent / name for parent in (tmp_path, output) for name in names]
    for path in previous:
        path.write_bytes(b"previous")

    monkeypatch.chdir(tmp_path / cwd)
    argv = ["analyze.py", "--trace-dir", trace_arg, "--output-dir", str(output)]
    monkeypatch.setattr(sys, "argv", argv)
    module.main()

    for path in previous:
        assert path.read_bytes() == b"previous", path
    target = output / batch.name
    assert (target / "reports").is_dir()
    assert all((target / name).is_file() for name in names)
    report = json.loads((target / "report.json").read_text(encoding="utf-8"))
    assert report["trace_name"] == batch.name


@pytest.mark.parametrize("name", ["summary.txt", "summary.csv", "report.json", "batch_summary.json"])
def test_analysis_keeps_config_out_of_the_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    module = _script("analyze", monkeypatch)
    batch = _batch(tmp_path, "run", 100)
    (batch / "batch_summary.json").write_bytes(b'{"tasks":0}')
    output = tmp_path / "results" / batch.name
    output.mkdir(parents=True)
    config = output / name
    config.write_bytes(b'{"defaults":{"tasks_dir":"tasks"}}')
    previous = {config: config.read_bytes()}
    monkeypatch.setattr(
        sys, "argv", ["analyze.py", "-t", str(batch), "-c", str(config), "-o", str(output.parent)]
    )

    with pytest.raises(SystemExit, match="--output-dir") as error:
        module.main()
    assert name in str(error.value)
    assert {p: p.read_bytes() for p in output.iterdir()} == previous


def test_analysis_rejects_trial_output_over_batch_before_first_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("analyze", monkeypatch)
    # <output-base>/reports/reports is both the trial output and this input.
    batch = _batch(tmp_path / "reports", "reports", 100)
    for name in ("a_first.jsonl", "batch_results.jsonl"):
        (batch / name).write_bytes(b'{"type":"trace_start"}\n')
    saved = {p: p.read_bytes() for p in batch.iterdir()}
    monkeypatch.setattr(
        sys, "argv",
        [
            "analyze.py", "-t", str(batch), "-o", str(tmp_path),
            "--judge-model", "offline", "--judge-api-key", "fixture",
        ],
    )

    with pytest.raises(SystemExit, match="batch_results.json") as error:
        module.main()
    assert "--output-dir" in str(error.value)
    assert {p: p.read_bytes() for p in batch.iterdir()} == saved
    assert not (batch.parent / "report.json").exists()


@pytest.mark.parametrize("destination", ["aggregate", "trial", "standalone"])
def test_report_export_preserves_linked_task_definition(tmp_path: Path, destination: str) -> None:
    batch = _batch(tmp_path, "run", 100)
    for name in ("A_1", "T001_1"):
        (batch / f"{name}.jsonl").write_bytes(b'{"type":"grading_result","passed":true,"task_score":1}\n')
    base = tmp_path / "tasks"
    output = base / "run"
    directory = output / "reports" if destination == "trial" else output
    directory.mkdir(parents=True)
    # The runner uses the declared ID even though the directory name differs.
    definition = directory / ("report.json" if destination == "aggregate" else "T001_1.json")
    original = b'{"task_id":"T001","task_name":"calendar","judge_rubric":"check dates"}'
    definition.write_bytes(original)
    manifest = directory / "task.yaml"
    try:
        manifest.symlink_to(definition.name)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    (directory / "A_1.json").write_bytes(b"prior report")
    before = {p: p.read_bytes() for p in output.rglob("*") if p.is_file()}

    if destination == "standalone":
        command = [sys.executable, str(SCRIPTS / "generate_trial_reports.py"), "--no-llm"]
        base = output
    else:
        command = [
            sys.executable, str(SCRIPTS / "analyze.py"),
            "--judge-model", "offline", "--judge-api-key", "fixture",
        ]
    command.extend(["--trace-dir", str(batch), "--tasks-dir", str(directory.parent), "--output-dir"])
    result = subprocess.run([*command, str(base)], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert result.returncode == 1
    assert "would overwrite input" in result.stderr and "task.yaml" in result.stderr
    assert "--output-dir" in result.stderr and "Traceback" not in result.stderr
    assert {p: p.read_bytes() for p in output.rglob("*") if p.is_file()} == before

    fresh = tmp_path / "fresh"
    result = subprocess.run([*command, str(fresh)], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    reports = fresh if destination == "standalone" else fresh / "run" / "reports"
    report = json.loads((reports / "T001_1.json").read_text(encoding="utf-8"))
    assert report["task_name"] == "calendar"
    assert manifest.read_bytes() == original


def test_analysis_preserves_input_pointing_to_a_regular_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("analyze", monkeypatch)
    batch = tmp_path / "run"
    batch.mkdir()
    data = batch / "report.json"
    data.write_bytes(b"[]")
    try:
        (batch / "batch_results.json").symlink_to(data.name)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    monkeypatch.setattr(sys, "argv", ["analyze.py", "-t", str(batch), "-o", str(tmp_path)])

    with pytest.raises(SystemExit, match="--output-dir"):
        module.main()
    assert data.read_bytes() == b"[]"
    assert not (batch / "reports").exists()


@pytest.mark.parametrize("name", ["summary.txt", "summary.csv", "report.json"])
@pytest.mark.parametrize("kind", ["hardlink", "symlink", "directory"])
def test_analysis_checks_all_summary_targets_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, kind: str
) -> None:
    module = _script("analyze", monkeypatch)
    batch = _batch(tmp_path, "run", 100)
    source = batch / "batch_results.json"
    target = batch / name
    if kind == "directory":
        target.mkdir()
    else:
        try:
            if kind == "hardlink":
                target.hardlink_to(source)
            else:
                target.symlink_to(source)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"{kind} unavailable: {exc}")

    for other in ("summary.txt", "summary.csv", "report.json"):
        if other != name:
            (batch / other).write_bytes(b"previous")
    saved = {p: p.read_bytes() for p in batch.iterdir() if p.is_file()}
    monkeypatch.setattr(
        sys, "argv", ["analyze.py", "-t", str(batch), "-o", str(tmp_path)]
    )
    with pytest.raises(SystemExit) as error:
        module.main()
    assert name in str(error.value)
    assert "--output-dir" in str(error.value)
    assert {p: p.read_bytes() for p in saved} == saved
    assert not (batch / "reports").exists()
    if kind != "directory":
        assert target.samefile(source)


@pytest.mark.parametrize("existing", [True, False])
def test_analysis_keeps_all_outputs_on_late_encoding_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    module = _script("analyze", monkeypatch)
    batch = _batch(tmp_path, "run", 100)
    # A task without trials or aggregates appears only in report.json.
    source = batch / "batch_results.json"
    source.write_bytes(b'[{"task_id":"T01","task_name":"half\\ud800","trials":[]}]')
    (batch / "batch_summary.json").write_bytes(b'{"tasks":1}')
    target = tmp_path / "out" / batch.name
    (target / "reports").mkdir(parents=True)
    if existing:
        for name in ("summary.txt", "summary.csv", "report.json", "batch_summary.json"):
            (target / name).write_bytes(b"previous")
    saved = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    monkeypatch.setattr(
        sys, "argv", ["analyze.py", "-t", str(batch), "-o", str(target.parent)]
    )

    with pytest.raises(SystemExit, match="UTF-8|utf-8"):
        module.main()

    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == saved
    assert [p.name for p in target.iterdir() if p.is_dir()] == ["reports"]


def test_analysis_preserves_failed_write_and_existing_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("analyze", monkeypatch)
    batch = _batch(tmp_path, "run", 100)
    reports = [batch / name for name in ("summary.txt", "summary.csv", "report.json")]
    for path in reports:
        path.write_bytes(b"previous")
        path.chmod(0o640)
    modes = [path.stat().st_mode for path in reports]
    monkeypatch.setattr(
        sys, "argv", ["analyze.py", "-t", str(batch), "-o", str(tmp_path)]
    )

    def fail_dump(data, stream, **kwargs):
        stream.write("{")
        raise OSError(errno.ENOSPC, "disk full")

    with monkeypatch.context() as patch:
        patch.setattr(module.json, "dump", fail_dump)
        with pytest.raises(SystemExit, match="disk full"):
            module.main()
    assert all(path.read_bytes() == b"previous" for path in reports)

    module.main()
    assert all(path.read_bytes() != b"previous" for path in reports)
    assert [path.stat().st_mode for path in reports] == modes
    assert json.loads(reports[-1].read_bytes())["tasks"] == []


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("fail_at", [2, 4])
def test_analysis_undoes_partial_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool, fail_at: int
) -> None:
    module = _script("analyze", monkeypatch)
    batch = _batch(tmp_path, "run", 100)
    (batch / "batch_summary.json").write_bytes(b'{"tasks":0}')
    target = tmp_path / "out" / batch.name
    (target / "reports").mkdir(parents=True)
    names = ("summary.txt", "summary.csv", "report.json", "batch_summary.json")
    if existing:
        for name in names:
            (target / name).write_bytes(f"previous {name}".encode())
            (target / name).chmod(0o640)

    def snapshot():
        return {
            p: (p.stat().st_mode, p.read_bytes() if p.is_file() else None)
            for p in tmp_path.rglob("*")
        }

    before = snapshot()
    replace = Path.replace

    def fail_publish(src, dest):
        if dest == target / names[fail_at - 1]:
            raise OSError(errno.ENOSPC, "publication failed")
        return replace(src, dest)

    monkeypatch.setattr(Path, "replace", fail_publish)
    monkeypatch.setattr(
        sys, "argv", ["analyze.py", "-t", str(batch), "-o", str(target.parent)]
    )
    with pytest.raises(SystemExit, match="publication failed"):
        module.main()
    assert snapshot() == before


@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize("after", [False, True])
def test_interrupted_report_rename_keeps_one_complete_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, index: int, after: bool
) -> None:
    module = _script("analyze", monkeypatch)
    stage = tmp_path / "stage"
    stage.mkdir()
    targets = [tmp_path / name for name in ("summary.txt", "summary.csv", "report.json")]
    for target in targets:
        (stage / target.name).write_bytes(b"new")
    targets[0].write_bytes(b"previous")
    targets[2].write_bytes(b"previous")
    replace = Path.replace

    def interrupt(src, dest):
        if src.parent == stage and dest == targets[index]:
            if after:
                replace(src, dest)
            raise KeyboardInterrupt
        return replace(src, dest)

    monkeypatch.setattr(Path, "replace", interrupt)
    with pytest.raises(KeyboardInterrupt):
        module._publish_aggregates(stage, targets)

    values = [path.read_bytes() if path.exists() else None for path in targets]
    if after and index == len(targets) - 1:
        assert values == [b"new"] * 3
    else:
        assert values == [b"previous", None, b"previous"]
    assert not list(tmp_path.glob(".report-backup-*"))


@pytest.mark.parametrize(
    ("publish_error", "restore_error"),
    [
        (OSError(errno.ENOSPC, "publication failed"), KeyboardInterrupt()),
        (KeyboardInterrupt(), OSError(errno.EIO, "restore failed")),
    ],
)
def test_interrupted_rollback_retains_the_previous_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    publish_error: BaseException,
    restore_error: BaseException,
) -> None:
    module = _script("analyze", monkeypatch)
    stage = tmp_path / "stage"
    stage.mkdir()
    first, last = tmp_path / "summary.txt", tmp_path / "summary.csv"
    first.write_bytes(b"previous")
    (stage / first.name).write_bytes(b"new")
    (stage / last.name).write_bytes(b"new")
    replace = Path.replace

    def interrupt_restore(src, dest):
        if dest == last:
            raise publish_error
        if src.parent != stage:
            raise restore_error
        return replace(src, dest)

    monkeypatch.setattr(Path, "replace", interrupt_restore)
    with pytest.raises(KeyboardInterrupt):
        module._publish_aggregates(stage, [first, last])

    (copy,) = tmp_path.glob(".report-backup-*/summary.txt")
    assert copy.read_bytes() == b"previous"
    message = capsys.readouterr().err
    assert str(copy.parent) in message
    if isinstance(restore_error, OSError):
        assert "restore failed" in message and first.name in message


def test_analysis_keeps_backups_and_continues_after_restore_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("analyze", monkeypatch)
    batch = _batch(tmp_path, "run", 100)
    (batch / "batch_summary.json").write_bytes(b'{"tasks":0}')
    target = tmp_path / "out" / batch.name
    target.mkdir(parents=True)
    for name in ("summary.txt", "summary.csv", "batch_summary.json"):
        (target / name).write_bytes(b"previous")
    replace = Path.replace

    def fail_publish_and_restore(src, dest):
        if dest == target / "batch_summary.json":
            raise OSError(errno.ENOSPC, "publication failed")
        if dest == target / "summary.csv" and src.read_bytes() == b"previous":
            raise OSError(errno.EIO, "restore failed")
        return replace(src, dest)

    monkeypatch.setattr(Path, "replace", fail_publish_and_restore)
    monkeypatch.setattr(
        sys, "argv", ["analyze.py", "-t", str(batch), "-o", str(target.parent)]
    )
    with pytest.raises(SystemExit, match="publication failed") as error:
        module.main()

    message = str(error.value)
    assert "restore failed" in message and "summary.csv" in message
    assert (target / "summary.txt").read_bytes() == b"previous"
    assert (target / "batch_summary.json").read_bytes() == b"previous"
    assert not (target / "report.json").exists()
    (backup,) = target.glob("*/summary.csv")
    assert backup.read_bytes() == b"previous"
    assert str(backup.parent) in message


@pytest.mark.parametrize("fail_publish", [False, True])
@pytest.mark.parametrize("directory", ["stage", "backup"])
def test_analysis_cleanup_warning_preserves_export_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fail_publish: bool,
    directory: str,
) -> None:
    module = _script("analyze", monkeypatch)
    batch = _batch(tmp_path, "run", 100)
    previous = batch / "summary.txt"
    previous.write_bytes(b"previous")
    replace = Path.replace
    rmtree = module.shutil.rmtree
    leftovers = []

    def fail_cleanup(path, *args, **kwargs):
        path = Path(path)
        is_backup = path.name.startswith(".report-backup-")
        if path.parent == batch and is_backup == (directory == "backup"):
            leftovers.append(path)
            raise OSError(errno.EACCES, "cleanup denied")
        return rmtree(path, *args, **kwargs)

    def publish(src, dest):
        if fail_publish and dest == batch / "summary.csv":
            raise OSError(errno.ENOSPC, "publication failed")
        return replace(src, dest)

    monkeypatch.setattr(module.shutil, "rmtree", fail_cleanup)
    monkeypatch.setattr(Path, "replace", publish)
    monkeypatch.setattr(
        sys, "argv", ["analyze.py", "-t", str(batch), "-o", str(tmp_path)]
    )
    if fail_publish:
        with pytest.raises(SystemExit, match="publication failed"):
            module.main()
        assert previous.read_bytes() == b"previous"
        assert not (batch / "summary.csv").exists()
    else:
        module.main()
        assert previous.read_bytes() != b"previous"
        assert json.loads((batch / "report.json").read_bytes())["tasks"] == []
    output = capsys.readouterr()
    assert ("Results saved" in output.out) == (not fail_publish)
    (leftover,) = leftovers
    assert "Warning" in output.err and "cleanup denied" in output.err
    assert str(leftover) in output.err


def test_analysis_checks_summary_copy_before_publishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("analyze", monkeypatch)
    batch = _batch(tmp_path, "run", 100)
    (batch / "batch_summary.json").write_bytes(b'{"tasks":0}')
    target = tmp_path / "out" / batch.name
    (target / "batch_summary.json").mkdir(parents=True)
    (target / "summary.txt").write_bytes(b"previous")
    monkeypatch.setattr(
        sys, "argv", ["analyze.py", "-t", str(batch), "-o", str(target.parent)]
    )
    with pytest.raises(SystemExit, match="batch_summary.json"):
        module.main()
    assert (target / "summary.txt").read_bytes() == b"previous"
    assert not (target / "report.json").exists()


def test_analysis_rejects_unnamed_trace_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _script("analyze", monkeypatch)
    output = tmp_path / "results"
    argv = ["analyze.py", "--trace-dir", tmp_path.anchor, "--output-dir", str(output)]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2
    assert "filesystem root" in capsys.readouterr().err
    assert not output.exists()


def test_analysis_without_batch_stops_before_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _script("analyze", monkeypatch)
    _newer_single(tmp_path)
    monkeypatch.setattr(
        module, "load_config", lambda *args: {"trace_dir": str(tmp_path)}
    )
    monkeypatch.setattr(sys, "argv", ["analyze.py"])
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 1
    assert "no batch results found" in capsys.readouterr().err
    assert sorted(path.name for path in tmp_path.iterdir()) == ["single-task"]


@pytest.mark.parametrize(
    "target",
    [
        "batch", "config", "selected-batch", "report", "hardlink", "symlink",
        "explicit-config", "config-symlink", "config-hardlink",
    ],
)
def test_summary_refuses_to_overwrite_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
) -> None:
    module = _script("summarize_results", monkeypatch)
    batch = _batch(tmp_path, "run", 100) / "batch_results.json"
    config = tmp_path / "config.yaml"
    config.write_text("defaults:\n  trace_dir: run\n", encoding="utf-8")
    report = tmp_path / "trial.json"
    report.write_text('{"trace_file":"T001.jsonl","status":"succ"}', encoding="utf-8")
    original = {path: path.read_bytes() for path in (batch, config, report)}
    args = ["--input", str(batch), "--format", "csv"]
    if target in ("config", "selected-batch"):
        args = ["--config", str(config)]
    if target in ("explicit-config", "config-symlink", "config-hardlink"):
        args.extend(["--config", str(config)])
    output = {"config": config, "explicit-config": config, "report": report}.get(target, batch)
    if target.endswith(("hardlink", "symlink")):
        output = tmp_path / "summary.csv"
        source = config if target.startswith("config-") else batch
        try:
            if target.endswith("hardlink"):
                output.hardlink_to(source)
            else:
                output.symlink_to(source)
        except OSError as error:
            pytest.skip(f"{target} unavailable: {error}")
    argv = ["summarize_results.py", *args, "-r", str(tmp_path), "-o", str(output)]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert "--output would overwrite" in captured.err
    assert not captured.out
    for path, content in original.items():
        assert path.read_bytes() == content


@pytest.mark.parametrize("script", ["summarize_results", "compare_batch_results", "compare_session_trace_tokens"])
@pytest.mark.parametrize("case", ["linked-output", "linked-input", "absent", "separate"])
def test_export_preserves_selected_run_files(tmp_path: Path, script: str, case: str) -> None:
    run = _batch(tmp_path, "daily", 100)
    batch = run / "batch_results.json"
    other = _batch(tmp_path, "other", 200) / "batch_results.json"
    (run / "trial.jsonl").write_bytes(b'{"type":"trace_start"}\n')
    if script == "compare_session_trace_tokens":
        args = ["--root", str(tmp_path), "--run", "daily", "--csv"]
    elif script == "compare_batch_results":
        args = ["--baseline", str(other), "--candidate", str(batch), "--output"]
    else:
        args = ["-i", str(batch), "-f", "csv", "-o"]

    output = run / "report.csv"
    checkpoint = run / "batch_checkpoint.json"
    if case == "absent":
        output = checkpoint
    elif case != "separate":
        try:
            if case == "linked-output":
                checkpoint.write_bytes(b'{"version":1}')
                output.symlink_to(checkpoint.name)
            else:
                output.write_bytes(b'{"total_tasks":1}')
                (run / "batch_summary.json").symlink_to(output.name)
        except OSError as error:
            pytest.skip(f"symlink unavailable: {error}")

    original = output.read_bytes() if output.exists() else None
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / f"{script}.py"), *args, str(output)],
        capture_output=True, check=False, timeout=20,
    )
    if case == "separate":
        assert result.returncode == 0, result.stderr
        assert output.read_bytes()
    else:
        assert result.returncode == (1 if script == "compare_batch_results" else 2)
        assert b"batch_" in result.stderr and b"Traceback" not in result.stderr
        assert (output.read_bytes() if output.exists() else None) == original
        assert not result.stdout


@pytest.mark.parametrize("script", ["summarize_results", "analyze"])
def test_report_listing_error_preserves_trial_and_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    module = _script(script, monkeypatch)
    batch = _batch(tmp_path, "batch", 100)
    output = tmp_path / "output"
    reports = output / "batch" / "reports"
    reports.mkdir(parents=True)
    trial = reports / "trial.json"
    trial.write_text('{"trace_file":"T001.jsonl","status":"succ"}', encoding="utf-8")
    summary = reports.parent / "summary.csv"
    summary.write_bytes(b"previous")
    original = trial.read_bytes()
    args = [script, "--trace-dir", str(batch), "--output-dir", str(output)]
    if script == "summarize_results":
        # A known filename can still be writable when listing its parent fails.
        source = batch / "batch_results.json"
        args = [script, "-i", str(source), "-r", str(reports), "-o", str(trial)]
    scan = os.scandir

    def deny_listing(path):
        if path == reports or path == str(reports):
            raise PermissionError(errno.EACCES, "cannot list reports", str(reports))
        return scan(path)

    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(os, "scandir", deny_listing)
    with pytest.raises(PermissionError, match="cannot list reports"):
        module.main()

    assert trial.read_bytes() == original
    assert summary.read_bytes() == b"previous"


def test_summary_replaces_unrelated_output_beside_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("summarize_results", monkeypatch)
    batch = _batch(tmp_path, "run", 100) / "batch_results.json"
    output = tmp_path / "summary.csv"
    output.write_text("previous summary", encoding="utf-8")
    argv = ["summarize_results.py", "-i", str(batch), "-f", "csv", "-o", str(output)]
    monkeypatch.setattr(sys, "argv", [*argv, "-r", str(tmp_path), "-c", "unused.yaml"])
    module.main()
    assert output.read_bytes().startswith(b"Task ID,Task Name,")
    assert batch.read_bytes() == b"[]"


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux file size limits")
@pytest.mark.parametrize("existing", [True, False])
def test_summary_write_failure_leaves_no_partial_output(
    tmp_path: Path, existing: bool
) -> None:
    batch = _batch(tmp_path, "run", 100) / "batch_results.json"
    output = tmp_path / "summary.csv"
    if existing:
        output.write_bytes(b"previous")
    before = {path: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()}
    # Limit only the child process. The header alone exceeds the limit.
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            (
                "import resource, runpy, sys; "
                "resource.setrlimit(resource.RLIMIT_FSIZE, (16, 16)); "
                "sys.argv = sys.argv[1:]; "
                "runpy.run_path(sys.argv[0], run_name='__main__')"
            ),
            str(SCRIPTS / "summarize_results.py"),
            "-i",
            str(batch),
            "-f",
            "csv",
            "-o",
            str(output),
        ],
        cwd=SCRIPTS,
        check=False,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode != 0
    assert f"[Errno {errno.EFBIG}]".encode() in result.stderr
    assert b"Written to" not in result.stdout
    assert {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before
    assert batch.read_bytes() == b"[]"


def test_summary_replaces_symlink_target_and_preserves_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("summarize_results", monkeypatch)
    batch = _batch(tmp_path, "run", 100) / "batch_results.json"
    target = tmp_path / "previous.csv"
    target.write_bytes(b"old")
    target.chmod(0o640)
    mode = target.stat().st_mode
    output = tmp_path / "latest.csv"
    try:
        output.symlink_to(target.name)
    except OSError as error:
        pytest.skip(f"symlink unavailable: {error}")
    argv = ["summarize_results.py", "-i", str(batch), "-f", "csv", "-o", str(output)]
    monkeypatch.setattr(sys, "argv", argv)
    module.main()
    assert output.is_symlink()
    assert target.read_bytes().startswith(b"Task ID,Task Name,")
    assert target.stat().st_mode == mode


def test_summary_failed_replace_cleans_up_complete_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("summarize_results", monkeypatch)
    batch = _batch(tmp_path, "run", 100) / "batch_results.json"
    output = tmp_path / "summary.txt"
    output.write_bytes(b"previous")
    before = set(tmp_path.iterdir())

    def reject(source: Path, destination: Path) -> None:
        assert destination == output
        assert b"Summary: 0 tasks" in Path(source).read_bytes()
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", reject)
    monkeypatch.setattr(sys, "argv", ["summary", "-i", str(batch), "-o", str(output)])
    with pytest.raises(OSError, match="replace failed"):
        module.main()
    assert set(tmp_path.iterdir()) == before
    assert output.read_bytes() == b"previous"


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX character device")
def test_summary_streams_to_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("summarize_results", monkeypatch)
    batch = _batch(tmp_path, "run", 100) / "batch_results.json"
    monkeypatch.setattr(sys, "argv", ["summary", "-i", str(batch), "-o", os.devnull])
    module.main()
    assert batch.read_bytes() == b"[]"


def test_summary_discards_csv_after_validating_the_batch(tmp_path: Path) -> None:
    batch = _batch(tmp_path, "run", 100) / "batch_results.json"
    command = [
        sys.executable, str(SCRIPTS / "summarize_results.py"),
        "-i", str(batch), "--format", "csv", "--output", os.devnull,
    ]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"Written to {os.devnull}"
    assert batch.read_bytes() == b"[]"
    assert list(tmp_path.iterdir()) == [batch.parent]

    batch.write_bytes(b"[")
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1
    assert "batch_results.json" in result.stderr
    assert "Written to" not in result.stdout
    assert batch.read_bytes() == b"["


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX character device")
@pytest.mark.parametrize("flag", ["--input", "--config", "--output"])
def test_summary_limits_null_output_to_the_literal_device_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str,
) -> None:
    module = _script("summarize_results", monkeypatch)
    batch = _batch(tmp_path, "run", 100) / "batch_results.json"
    args = [] if flag == "--input" else ["-i", str(batch)]
    value = os.devnull
    if flag == "--output":
        alias = tmp_path / "null-link"
        alias.symlink_to(os.devnull)
        value = str(alias)
    monkeypatch.setattr(sys, "argv", ["summary", *args, flag, value])
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2
    assert batch.read_bytes() == b"[]"


def test_summary_refuses_to_leave_a_stale_hard_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("summarize_results", monkeypatch)
    batch = _batch(tmp_path, "run", 100) / "batch_results.json"
    output = tmp_path / "summary.csv"
    output.write_bytes(b"previous")
    alias = tmp_path / "published.csv"
    try:
        alias.hardlink_to(output)
    except OSError as error:
        pytest.skip(f"hard link unavailable: {error}")
    monkeypatch.setattr(sys, "argv", ["summary", "-i", str(batch), "-o", str(output)])
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2
    assert alias.samefile(output)
    assert output.read_bytes() == b"previous"


@pytest.mark.parametrize(
    "extra",
    [["--input", ""], ["--input", "   "], ["--config", ""], ["--report-dir", ""], ["--output", ""], ["--output", "bad\x85.csv"]],
)
def test_summary_rejects_invalid_explicit_flags_before_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: list[str]
) -> None:
    module = _script("summarize_results", monkeypatch)
    batch = _batch(tmp_path, "run", 100) / "batch_results.json"
    monkeypatch.setattr(module, "load_data", lambda _: (_ for _ in ()).throw(AssertionError("read")))
    base = [] if "--input" in extra else ["--input", str(batch)]
    monkeypatch.setattr(sys, "argv", ["summarize_results.py", *base, *extra])
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2


def test_summary_preflight_dir_tilde_and_cli_io_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("summarize_results", monkeypatch)
    batch = _batch(tmp_path, "run", 100) / "batch_results.json"
    out_dir = tmp_path / "out_dir"
    out_dir.mkdir()
    monkeypatch.setattr(sys, "argv", ["summarize_results.py", "-i", str(batch), "-o", str(out_dir)])
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2

    home_var = "USERPROFILE" if os.name == "nt" else "HOME"
    monkeypatch.setenv(home_var, " ")
    if os.name == "nt":
        monkeypatch.delenv("HOMEPATH", raising=False)
    monkeypatch.setattr(sys, "argv", ["summarize_results.py", "-i", str(batch), "-o", "~/out.csv"])
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2

    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "summarize_results.py"), "-i", str(tmp_path / "missing.json")],
        capture_output=True, text=True, check=False, timeout=20,
    )
    assert result.returncode == 1 and "Traceback" not in result.stderr and "Error:" in result.stderr


@pytest.mark.parametrize(
    "bad",
    [
        ["--output-dir", ""],
        ["--output-dir", "   "],
        ["--output-dir", "bad\x85out"],
        ["--trace-dir", ""],
        ["--trace-dir", " \t "],
        ["--trace-dir", "\n"],
        ["--tasks-dir", "\t\n"],
        ["--config", "bad\x85.yaml"],
    ],
)
def test_analysis_rejects_invalid_cli_paths_before_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: list[str]
) -> None:
    module = _script("analyze", monkeypatch)
    batch = _batch(tmp_path, "run", 100)
    monkeypatch.setattr(module, "load_config", lambda *a, **k: (_ for _ in ()).throw(AssertionError("loaded")))
    base = [] if "--trace-dir" in bad else ["--trace-dir", str(batch)]
    monkeypatch.setattr(sys, "argv", ["analyze.py", *base, *bad])
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2


def test_analysis_output_dir_expands_tilde_and_anchors_dot_tilde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _script("analyze", monkeypatch)
    batch = _batch(tmp_path, "run", 100)
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    home_var = "USERPROFILE" if os.name == "nt" else "HOME"
    monkeypatch.setenv(home_var, str(home_dir))
    monkeypatch.setattr(sys, "argv", ["analyze.py", "--trace-dir", str(batch), "--output-dir", "~/res"])
    module.main()
    assert (home_dir / "res" / "run" / "report.json").is_file()

    monkeypatch.setenv(home_var, " ")
    if os.name == "nt":
        monkeypatch.delenv("HOMEPATH", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["analyze.py", "--trace-dir", str(batch), "--output-dir", "./~/res"])
    module.main()
    assert (tmp_path / "~" / "res" / "run" / "report.json").is_file()
