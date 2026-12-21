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

"""Test pipeline functions: session archiving, conversion, and grading.

Covers:
- archive_session_alongside_trace (success/failure scenarios)
- phase_convert subprocess invocation
- phase_grade subprocess invocation and err_log cleanup
- convert_and_grade full pipeline
- Error handling (missing files/failed subprocesses)

Task type coverage:
- All types: session archival before cleanup
- T/M/C tasks: trace conversion and grading pipeline
"""

import json
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock, mock_open
import pytest
import os

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))


class TestArchiveSession:
    """Test session archival alongside trace."""

    def test_archive_success(self, tmp_path):
        """Successfully archive session file."""
        from ce_runner.pipeline import archive_session_alongside_trace
        
        # Create session file
        session_file = tmp_path / "session.jsonl"
        session_file.write_text('{"type": "message"}\n')
        
        trace_dir = tmp_path / "traces"
        trace_dir.mkdir()
        trace_file = str(trace_dir / "trace_001.jsonl")
        
        result = archive_session_alongside_trace(str(session_file), trace_file)
        
        assert result != ""
        archived_path = Path(result)
        assert archived_path.exists()
        assert "sessions" in str(archived_path)
        assert "trace_001.session.jsonl" in str(archived_path)

    @pytest.mark.parametrize("existing_archive", [False, True])
    def test_failed_copy_does_not_publish_partial_archive(
        self, tmp_path, monkeypatch, existing_archive
    ):
        from ce_runner import pipeline

        session_file = tmp_path / "source.jsonl"
        session_file.write_bytes(b'{"type":"message"}\n')
        trace_file = tmp_path / "trace.jsonl"
        archive = tmp_path / "sessions" / "trace.session.jsonl"
        if existing_archive:
            archive.parent.mkdir()
            archive.write_bytes(b'{"type":"previous"}\n')

        def fail_after_partial_write(source, destination):
            assert Path(source) == session_file
            Path(destination).write_bytes(b"partial")
            raise OSError("archive write failed")

        monkeypatch.setattr(pipeline.shutil, "copy2", fail_after_partial_write)

        assert pipeline.archive_session_alongside_trace(str(session_file), str(trace_file)) == ""
        assert session_file.read_bytes() == b'{"type":"message"}\n'
        if existing_archive:
            assert archive.read_bytes() == b'{"type":"previous"}\n'
            assert list(archive.parent.iterdir()) == [archive]
        else:
            assert list(archive.parent.iterdir()) == []

    def test_archive_missing_session(self):
        """Return empty string when session doesn't exist."""
        from ce_runner.pipeline import archive_session_alongside_trace
        
        result = archive_session_alongside_trace("/nonexistent/session.jsonl", "/tmp/trace.jsonl")
        assert result == ""

    def test_archive_creates_sessions_dir(self, tmp_path):
        """Create sessions directory if it doesn't exist."""
        from ce_runner.pipeline import archive_session_alongside_trace
        
        session_file = tmp_path / "session.jsonl"
        session_file.write_text('{"type": "message"}\n')
        
        trace_dir = tmp_path / "traces"
        trace_dir.mkdir()
        trace_file = str(trace_dir / "trace_001.jsonl")
        
        archive_session_alongside_trace(str(session_file), trace_file)
        
        sessions_dir = trace_dir / "sessions"
        assert sessions_dir.exists()
        assert sessions_dir.is_dir()


class TestPhaseConvert:
    """Test phase_convert subprocess invocation."""

    def test_convert_success(self, tmp_path):
        """phase_convert returns True on success."""
        from ce_runner.pipeline import phase_convert
        
        session_file = tmp_path / "session.jsonl"
        session_file.write_text('{"type": "message"}\n')
        
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T001\nservices: []\ntools: []\n")
        
        output_file = tmp_path / "output.jsonl"
        
        # Mock subprocess to create output file
        def mock_run(*args, **kwargs):
            output_file.write_text("{}\n")
            result = MagicMock()
            result.returncode = 0
            return result
        
        with patch('ce_runner.pipeline.subprocess.run', side_effect=mock_run):
            result = phase_convert(str(session_file), str(task_yaml), str(output_file))
        
        assert result is True

    def test_convert_failure_returncode(self, tmp_path):
        """phase_convert returns False on non-zero returncode."""
        from ce_runner.pipeline import phase_convert
        
        session_file = tmp_path / "session.jsonl"
        session_file.write_text('{"type": "message"}\n')
        
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T001\nservices: []\ntools: []\n")
        
        output_file = tmp_path / "output.jsonl"
        
        mock_result = MagicMock()
        mock_result.returncode = 1
        
        with patch('ce_runner.pipeline.subprocess.run', return_value=mock_result):
            result = phase_convert(str(session_file), str(task_yaml), str(output_file))
        
        assert result is False


class TestPhaseGrade:
    """Test phase_grade subprocess invocation."""

    def test_grade_success(self, tmp_path):
        """phase_grade runs grading subprocess."""
        from ce_runner.pipeline import phase_grade
        
        trace_file = tmp_path / "trace.jsonl"
        trace_file.write_text('{"type": "trace_start"}\n')
        
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T001\nservices: []\ntools: []\n")
        
        judge_config = {
            "model": "test-model",
            "base_url": "http://test.com",
            "api_key": "test-key"
        }
        
        mock_result = MagicMock()
        mock_result.returncode = 0
        
        with patch('ce_runner.pipeline.subprocess.run', return_value=mock_result):
            with patch('ce_runner.pipeline.os.path.getsize', return_value=0):
                with patch('ce_runner.pipeline.os.remove'):
                    result = phase_grade(str(trace_file), str(task_yaml), judge_config)
        
        assert isinstance(result, dict)

    def test_grade_with_env_snapshot(self, tmp_path):
        """phase_grade includes env_snapshot when provided."""
        from ce_runner.pipeline import phase_grade
        
        trace_file = tmp_path / "trace.jsonl"
        trace_file.write_text('{"type": "trace_start"}\n')
        
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: M001\nservices: []\ntools: []\n")
        
        judge_config = {
            "model": "test-model",
            "base_url": "http://test.com",
            "api_key": "test-key"
        }
        
        snapshot_path = tmp_path / "snapshot.json"
        snapshot_path.write_text("{}")
        
        def mock_run(cmd, **kwargs):
            assert "--env-snapshot" in cmd
            result = MagicMock()
            result.returncode = 0
            return result
        
        with patch('ce_runner.pipeline.subprocess.run', side_effect=mock_run):
            with patch('ce_runner.pipeline.os.path.getsize', return_value=0):
                with patch('ce_runner.pipeline.os.remove'):
                    phase_grade(str(trace_file), str(task_yaml), judge_config, 
                               str(snapshot_path))


class TestErrLogCleanup:
    """Test grader stderr log cleanup logic."""

    def test_cleanup_empty_log(self, tmp_path):
        """Remove err_log when empty."""
        from ce_runner.pipeline import phase_grade
        
        trace_file = tmp_path / "trace.jsonl"
        trace_file.write_text('{"type": "trace_start"}\n')
        
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T001\nservices: []\ntools: []\n")
        
        judge_config = {
            "model": "test-model",
            "base_url": "http://test.com",
            "api_key": "test-key"
        }
        
        err_log = tmp_path / f"grader_{trace_file.stem}.err.log"
        err_log.write_text("")
        
        mock_result = MagicMock()
        mock_result.returncode = 0
        
        def mock_getsize(path):
            return 0
        
        removed = []
        def mock_remove(path):
            removed.append(path)
        
        with patch('ce_runner.pipeline.subprocess.run', return_value=mock_result):
            with patch('ce_runner.pipeline.os.path.getsize', side_effect=mock_getsize):
                with patch('ce_runner.pipeline.os.remove', side_effect=mock_remove):
                    phase_grade(str(trace_file), str(task_yaml), judge_config)
        
        assert len(removed) > 0

    def test_keep_log_on_failure(self, tmp_path):
        """Keep err_log when grader fails (rc != 0)."""
        from ce_runner.pipeline import phase_grade
        
        trace_file = tmp_path / "trace.jsonl"
        trace_file.write_text('{"type": "trace_start"}\n')
        
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T001\nservices: []\ntools: []\n")
        
        judge_config = {
            "model": "test-model",
            "base_url": "http://test.com",
            "api_key": "test-key"
        }
        
        mock_result = MagicMock()
        mock_result.returncode = 1
        
        removed = []
        def mock_remove(path):
            removed.append(path)
        
        with patch('ce_runner.pipeline.subprocess.run', return_value=mock_result):
            with patch('ce_runner.pipeline.os.path.getsize', return_value=100):
                with patch('ce_runner.pipeline.os.remove', side_effect=mock_remove):
                    with patch('ce_runner.pipeline.open', mock_open(read_data=b"error")):
                        phase_grade(str(trace_file), str(task_yaml), judge_config)
        
        # Should not remove on failure
        assert len(removed) == 0


def _single_task_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from ce_runner import run_task

    config = tmp_path / "openclaw.json"
    config.write_text('{"agents":{"list":[{"id":"claweval-t001"}]}}', encoding="utf-8")
    agent_dir = tmp_path / "agents" / "claweval-t001"
    (agent_dir / "sessions").mkdir(parents=True)
    workspace = tmp_path / "workspace-claweval-t001"
    workspace.mkdir()
    source = agent_dir / "sessions" / "original.jsonl"
    source.write_text('{"type":"session","version":3}\n', encoding="utf-8")
    task = tmp_path / "task.yaml"
    task.write_text("task_id: T001\n", encoding="utf-8")
    traces = tmp_path / "traces"
    traces.mkdir()

    monkeypatch.setattr(run_task, "require_valid_config", lambda *args: None)
    monkeypatch.setattr(run_task, "make_trace_dir", lambda _: str(traces))
    monkeypatch.setattr(run_task, "check_gateway", lambda _: 1)
    monkeypatch.setattr(
        run_task,
        "execute_task_sandbox",
        lambda *args, **kwargs: {"session_file": str(source)},
    )
    monkeypatch.setattr("ce_runner.infra.OPENCLAW_CONFIG", str(config))
    monkeypatch.setattr("ce_runner.infra.cleanup_task_skill", lambda _: None)
    return source


@pytest.mark.parametrize("unwritable", [True, False])
def test_archive_outcome_controls_cleanup(
    tmp_path: Path, unwritable: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from ce_runner import run_task

    source = _single_task_session(tmp_path, monkeypatch)
    original = source.read_bytes()
    traces = tmp_path / "traces"
    workspace = tmp_path / "workspace-claweval-t001"
    if unwritable:
        (traces / "sessions").write_text("occupied", encoding="utf-8")
    args = SimpleNamespace(task=str(tmp_path), timeout=5, trace_prefix="test")
    with patch("ce_runner.pipeline.phase_grade", return_value={"passed": True}):
        run_task.run_single(args)

    (entry,) = json.loads((traces / "session_map.json").read_text())["entries"]
    assert (traces / entry["trace_file"]).is_file()
    assert entry["original_session_path"] == str(source)
    assert not workspace.exists()
    if unwritable:
        assert entry["session_file"] == ""
        assert source.read_bytes() == original
    else:
        assert (traces / entry["session_file"]).read_bytes() == original
        assert not source.exists()


@pytest.mark.parametrize("failure", ["invalid_usage", "launch", "interrupt"])
def test_conversion_failure_keeps_the_original_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    import atexit
    from types import SimpleNamespace

    from ce_runner import pipeline, run_task

    source = _single_task_session(tmp_path, monkeypatch)
    message = {"role": "assistant", "content": "completed answer"}
    if failure == "invalid_usage":
        message["usage"] = {"input": 10, "output": None}
    elif failure == "launch":
        monkeypatch.setattr(pipeline, "_PYTHON", str(tmp_path / "missing"))
    else:
        monkeypatch.setattr(
            pipeline, "phase_convert", MagicMock(side_effect=KeyboardInterrupt)
        )
    source.write_text(
        json.dumps({"type": "message", "message": message}) + "\n", encoding="utf-8"
    )
    original = source.read_bytes()
    args = SimpleNamespace(task=str(tmp_path), timeout=5, trace_prefix="test")
    # Run any remaining exit hook while cleanup still targets this fixture.
    callbacks = []
    with (
        patch.object(atexit, "register", callbacks.append),
        patch.object(atexit, "unregister", callbacks.remove),
        patch.object(run_task, "cleanup_mock_services"),
        patch.object(run_task, "kill_mcp_bridges"),
        patch.object(pipeline, "phase_grade") as grade,
    ):
        with pytest.raises(
            KeyboardInterrupt if failure == "interrupt" else SystemExit
        ) as exc:
            run_task.run_single(args)
        if isinstance(exc.value, SystemExit):
            assert exc.value.code == 1
        grade.assert_not_called()
        for cleanup in reversed(callbacks):
            cleanup()

    assert source.read_bytes() == original
    assert str(source) in capsys.readouterr().out
    assert not (tmp_path / "traces" / "session_map.json").exists()
    assert not (tmp_path / "workspace-claweval-t001").exists()
    config = json.loads((tmp_path / "openclaw.json").read_text(encoding="utf-8"))
    assert config["agents"]["list"] == []
