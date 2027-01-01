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

"""Exercise concurrent batch writers with real processes and offline workers."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ce_runner import _common, batch_resume, batch_runner, run_task

from .test_batch_resume import (
    _make_batch_args,
    _make_task_dir,
    _patch_batch_env,
    _trial_entry,
)


def _run(root: Path, *, retry: bool = False, fresh: bool = False) -> None:
    args = _make_batch_args(
        root / "tasks",
        resume_from=None if fresh else str(root / "run"),
        retry_failed=retry,
    )
    batch_runner.run_batch(
        args,
        lambda _: {"model": "judge", "base_url": "mock"},
        lambda _: {"model_id": "agent", "base_url": "mock"},
        lambda _: {},
        run_task.discover_tasks,
    )


def _offline(patch: pytest.MonkeyPatch, root: Path) -> None:
    _patch_batch_env(
        patch, executed_calls=[], setup_chunks=[], gateway_calls=[], score_by_call={}
    )
    patch.setattr(_common, "_agent_sessions_dir", lambda _: str(root / "absent"))
    patch.setattr(batch_runner, "make_trace_dir", lambda _: str(root / "run"))


def _retry(root: Path) -> None:
    with pytest.MonkeyPatch.context() as patch:
        _offline(patch, root)
        load = batch_runner.load_resume_state

        def observe(*args, **kwargs):
            print("loading checkpoint")
            return load(*args, **kwargs)

        patch.setattr(batch_runner, "load_resume_state", observe)
        _run(root, retry=True)


@pytest.fixture
def batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _make_task_dir(tmp_path / "tasks", "T001", "T001")
    _offline(monkeypatch, tmp_path)
    (tmp_path / "run").mkdir()
    return tmp_path


@pytest.mark.parametrize(
    "name, difficulty, expected",
    [
        ("2026-12-20", "easy", ("", "easy")),
        ("Example", "2026-12-20", ("Example", "")),
        ("true", "42", ("", "")),
        ("[one, two]", "{level: hard}", ("", "")),
        ('"  Example  "', '"2026-12-20"', ("  Example  ", "2026-12-20")),
    ],
)
def test_batch_text_metadata_on_write_and_resume(
    batch: Path, name: str, difficulty: str, expected: tuple[str, str]
) -> None:
    task = batch / "tasks" / "T001" / "task.yaml"
    task.write_text(
        f"task_id: T001\ntask_name: {name}\ndifficulty: {difficulty}\n",
        encoding="utf-8",
    )
    digest = batch_runner._task_digest(batch_runner.load_task_yaml(str(task)))
    trace = batch / "run"
    for fresh in (True, False):
        if not fresh:
            # Require the completed checkpoint to regenerate the result.
            (trace / "batch_results.json").unlink()
        _run(batch, fresh=fresh)
        checkpoint = json.loads((trace / batch_resume.CHECKPOINT_FILENAME).read_bytes())
        [result] = json.loads((trace / "batch_results.json").read_bytes())
        summary = json.loads((trace / "batch_summary.json").read_bytes())
        sessions = json.loads((trace / "session_map.json").read_bytes())
        assert (result["task_name"], result["difficulty"]) == expected
        assert checkpoint["task_yaml_sha256"] == {"T001": digest}
        assert checkpoint["completed_runs"] == 1
        assert result["avg_score"] == summary["avg_score"] == 0.9
        assert [entry["task_id"] for entry in sessions["entries"]] == ["T001"]


def _seed_timeout(trace: Path) -> None:
    batch_resume.write_batch_checkpoint(
        trace,
        [_trial_entry("T001", 1, score=0, passed=False, error="timeout")],
        task_meta={"T001": {}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
    )


@pytest.mark.parametrize(
    "pause_at", ["load_resume_state", "attach_log_file", "atomic_write_json"]
)
def test_retry_cannot_replace_active_batch(
    batch: Path, monkeypatch: pytest.MonkeyPatch, pause_at: str
) -> None:
    # Resume before and after state loading. Race a new run at final summary
    # publication, after its checkpoint has already been replaced.
    fresh = pause_at == "atomic_write_json"
    trace = batch / "run"
    if not fresh:
        _seed_timeout(trace)
    checkpoint = trace / batch_resume.CHECKPOINT_FILENAME
    original = getattr(batch_runner, pause_at)
    attempts = []

    def files():
        return {
            p.name: p.read_bytes()
            for p in trace.iterdir()
            if p.suffix in {".json", ".log"}
        }

    def interleave(*args, **kwargs):
        before = files()
        retry = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; from pathlib import Path; "
                    "from tests.test_batch_writer import _retry; _retry(Path(sys.argv[1]))"
                ),
                str(batch),
            ],
            cwd=Path(__file__).parents[1],
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        attempts.append((retry, before, files()))
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(batch_runner, pause_at, interleave)
        _run(batch, fresh=fresh)

    [(retry, before, after)] = attempts
    assert retry.returncode == 1, retry.stdout + retry.stderr
    assert "already in use" in retry.stdout
    assert "loading checkpoint" not in retry.stdout
    assert before == after
    _run(batch, retry=True)
    state = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert state["entries"][0]["trial"]["error"] is None


def test_incomplete_session_copy_is_not_published(
    batch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace = batch / "run"
    archives = trace / "sessions"
    copy = shutil.copy2

    def fail_copy(src, dst, **kwargs):
        if Path(dst).parent == archives:
            Path(dst).write_bytes(b"partial")
            raise OSError("session copy failed")
        return copy(src, dst, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copy2", fail_copy)
        _run(batch, fresh=True)

    saved, _ = batch_resume.load_resume_state(trace, ["T001"], 1)
    assert "session copy failed" in saved[0]["trial"]["error"]
    assert not saved[0]["trial"].get("session_archive_file")
    assert json.loads((trace / "session_map.json").read_bytes())["entries"] == []
    assert list(archives.iterdir()) == []

    _run(batch, retry=True)
    (archive,) = archives.iterdir()
    [entry] = json.loads((trace / "session_map.json").read_bytes())["entries"]
    assert archive == trace / entry["session_file"]
    assert archive.name.startswith("T001_t1_") and archive.name.endswith(".session.jsonl")
    assert archive.read_bytes() == b'{"type":"message"}\n'


def test_failed_save_releases_batch_directory(
    batch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_timeout(batch / "run")

    def fail(*args, **kwargs):
        raise OSError("summary unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(batch_runner, "atomic_write_json", fail)
        with pytest.raises(OSError, match="summary unavailable"):
            _run(batch)
    _run(batch, retry=True)
    summary = batch / "run" / "batch_summary.json"
    assert json.loads(summary.read_text(encoding="utf-8"))["errored"] == 0


def test_lock_error_does_not_start_an_unlocked_retry(
    batch: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fcntl = pytest.importorskip("fcntl")
    trace = batch / "run"
    _seed_timeout(trace)
    checkpoint = trace / batch_resume.CHECKPOINT_FILENAME
    before = checkpoint.read_bytes()

    def unsupported(*args):
        raise OSError("locking unavailable")

    monkeypatch.setattr(fcntl, "flock", unsupported)
    with pytest.raises(SystemExit) as exc:
        _run(batch, retry=True)
    assert exc.value.code == 1
    assert "locking unavailable" in capsys.readouterr().out
    assert checkpoint.read_bytes() == before
    assert not (trace / "batch.log").exists()


def test_retry_resumes_legacy_batch_with_damaged_summary(batch: Path) -> None:
    trace = batch / "run"
    (trace / "batch_results.json").write_text(
        json.dumps(
            [
                {
                    "task_id": "T001",
                    "trials": [
                        {
                            "trial": 1,
                            "task_score": 0.0,
                            "passed": False,
                            "error": "timeout",
                            "wall_time_s": 1.0,
                        }
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    (trace / "batch_summary.json").write_text('{"trials_per_task":', encoding="utf-8")

    _run(batch, retry=True)

    summary = json.loads((trace / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary["tasks"] == 1
    assert summary["errored"] == 0
    assert (trace / batch_resume.CHECKPOINT_FILENAME).is_file()


def test_resume_completed_legacy_batch_with_damaged_summary(batch: Path) -> None:
    trace = batch / "run"
    completed = {
        "trial": 1,
        "task_score": 0.9,
        "passed": True,
        "error": None,
        "wall_time_s": 1.0,
        "completion": 0.9,
        "robustness": 1.0,
        "communication": 1.0,
        "safety": 1.0,
    }
    (trace / "batch_results.json").write_text(
        json.dumps([{"task_id": "T001", "trials": [completed]}]), encoding="utf-8"
    )
    (trace / "batch_summary.json").write_text("{", encoding="utf-8")

    _run(batch)

    summary = json.loads((trace / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary["tasks"] == 1
    assert summary["avg_score"] == 0.9
    assert summary["errored"] == 0
