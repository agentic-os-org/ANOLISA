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

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _script(name: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(f"export_reservation_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_batch(root: Path) -> Path:
    trace_dir = root / "traces" / "run_alpha"
    trace_dir.mkdir(parents=True)
    (trace_dir / "batch_results.json").write_text("[]", encoding="utf-8")
    return trace_dir


def _run_analyze(trace_dir: Path, output_base: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update({"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "analyze.py"),
            "--trace-dir",
            str(trace_dir),
            "--output-dir",
            str(output_base),
        ],
        cwd=trace_dir.parent,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=20,
        check=False,
    )


def test_reserve_export_directory_rejects_competing_writer_and_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _script("report_paths", monkeypatch)
    output_dir = tmp_path / "out"

    with paths.reserve_export_directory(output_dir):
        assert (output_dir / ".export.lock").is_dir()
        with pytest.raises(paths.ExportBusyError, match="already in progress"):
            with paths.reserve_export_directory(output_dir):
                pass
        assert (output_dir / ".export.lock").is_dir()

    assert not (output_dir / ".export.lock").exists()
    with pytest.raises(RuntimeError):
        with paths.reserve_export_directory(output_dir):
            raise RuntimeError("publish failed")
    assert not (output_dir / ".export.lock").exists()


def test_analyze_busy_writer_wins_before_destination_checks_and_releases_on_error(
    tmp_path: Path,
) -> None:
    trace_dir = _write_batch(tmp_path)
    output_base = tmp_path / "out"
    run_dir = output_base / trace_dir.name
    run_dir.mkdir(parents=True)
    (run_dir / "summary.txt").write_text("old summary", encoding="utf-8")
    (run_dir / "report.json").mkdir()
    (run_dir / ".export.lock").mkdir()

    busy = _run_analyze(trace_dir, output_base)
    assert busy.returncode == 1
    assert "another export is already in progress" in busy.stderr
    assert "expected a regular file" not in busy.stderr
    assert (run_dir / "summary.txt").read_text(encoding="utf-8") == "old summary"
    assert (run_dir / ".export.lock").is_dir()

    (run_dir / ".export.lock").rmdir()
    invalid = _run_analyze(trace_dir, output_base)
    assert invalid.returncode == 1
    assert "expected a regular file" in invalid.stderr
    assert not (run_dir / ".export.lock").exists()


def test_analyze_reservation_covers_aggregate_publication_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    analyze = _script("analyze", monkeypatch)
    trace_dir = _write_batch(tmp_path)
    output_base = tmp_path / "out"
    settings = {
        "trace_dir": str(trace_dir),
        "tasks_dir": str(tmp_path),
        "judge_api_key": "",
        "judge_base_url": "",
        "judge_model_id": "",
    }
    monkeypatch.setattr(analyze, "load_config", lambda *args: settings)
    seen = []

    def fail_publish(stage, targets):
        seen.append((stage.parent / ".export.lock").is_dir())
        raise OSError("publish failed")

    monkeypatch.setattr(analyze, "_publish_aggregates", fail_publish)
    monkeypatch.setattr(
        sys,
        "argv",
        ["analyze.py", "--trace-dir", str(trace_dir), "--output-dir", str(output_base)],
    )
    with pytest.raises(SystemExit) as error:
        analyze.main()
    assert "publish failed" in str(error.value.code)
    assert seen == [True]
    assert not (output_base / trace_dir.name / ".export.lock").exists()
    assert not (output_base / trace_dir.name / "summary.txt").exists()


def test_analyze_export_succeeds_after_reservation_release(tmp_path: Path) -> None:
    trace_dir = _write_batch(tmp_path)
    output_base = tmp_path / "out"
    result = _run_analyze(trace_dir, output_base)
    assert result.returncode == 0, result.stderr
    run_dir = output_base / trace_dir.name
    assert (run_dir / "summary.txt").is_file()
    assert (run_dir / "summary.csv").is_file()
    assert (run_dir / "report.json").is_file()
    assert not (run_dir / ".export.lock").exists()
    report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    assert report["trace_name"] == trace_dir.name
