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

"""Unit tests for RunSession and RunReport."""

from collections import namedtuple
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from swe_runner.agents import AgentEnvironmentError
from swe_runner.common.models import (
    AgentConfig,
    AgentResult,
    DatasetConfig,
    InstanceResult,
    OutputConfig,
    Prediction,
    Settings,
    SWEInstance,
)
from swe_runner.run.io.output_store import RunOutputStore, load_run_metadata
from swe_runner.run.io.report import RunReport
from swe_runner.run.session import RunSession


def _make_instance(instance_id: str = "test-1") -> SWEInstance:
    return SWEInstance(
        instance_id=instance_id,
        repo="test/repo",
        version="1.0",
        base_commit="abc123",
        problem_statement="fix bug",
        patch="diff",
        test_patch="test diff",
    )


def _make_result(
    instance_id: str = "test-1",
    success: bool = True,
    session_id: str | None = None,
    profile_dir: str | None = None,
) -> InstanceResult:
    metadata: dict[str, str] = {}
    if session_id:
        metadata["session_id"] = session_id
    if profile_dir:
        metadata["openclaw_profile_dir"] = profile_dir
    return InstanceResult(
        instance=_make_instance(instance_id),
        prediction=None,
        agent_result=AgentResult(
            raw_output="output",
            patch="diff" if success else None,
            success=success,
            duration_seconds=1.0,
            metadata=metadata,
        ),
        success=success,
    )


class TestRunReport:
    """Tests for RunReport.from_results metadata aggregation."""

    def test_from_results_basic(self):
        results = [_make_result("i1", success=True), _make_result("i2", success=False)]
        report = RunReport.from_results(results, started_at_ns=100, ended_at_ns=200)

        assert report.succeeded == 1
        assert report.failed == 1
        assert report.total == 2
        assert report.instance_ids == ["i1", "i2"]
        assert report.started_at_ns == 100
        assert report.ended_at_ns == 200

    def test_from_results_extracts_session_ids(self):
        results = [
            _make_result("i1", session_id="sess-1"),
            _make_result("i2"),
        ]
        report = RunReport.from_results(results, started_at_ns=0, ended_at_ns=0)

        assert report.metadata_mappings["session_ids"] == {"i1": "sess-1"}

    def test_from_results_extracts_profile_dirs(self):
        results = [
            _make_result("i1", profile_dir="/tmp/p1"),
            _make_result("i2", profile_dir="/tmp/p2"),
        ]
        report = RunReport.from_results(results, started_at_ns=0, ended_at_ns=0)

        assert report.metadata_mappings["openclaw_profile_dirs"] == {"i1": "/tmp/p1", "i2": "/tmp/p2"}

    def test_from_results_empty(self):
        report = RunReport.from_results([], started_at_ns=0, ended_at_ns=0)
        assert report.total == 0
        assert report.instance_ids == []


class TestRunSession:
    """Tests for RunSession.execute() lifecycle."""

    def test_redo_keeps_new_session_without_inheriting_old_profile(self, tmp_path):
        settings = self._make_settings(tmp_path, "openclaw")
        old = _make_result("case", session_id="before", profile_dir="/tmp/previous-attempt")
        new = _make_result("case", success=False, session_id="after")
        with (
            patch("swe_runner.run.session.check_agent_environment"),
            patch("swe_runner.run.session.get_agent"),
            patch("swe_runner.run.session.load_dataset", return_value=[old.instance]),
            patch("swe_runner.run.session.Orchestrator") as orchestrator,
        ):
            orchestrator.return_value.run_batch.side_effect = [[old], [new]]
            RunSession(settings).execute()
            report = RunSession(settings, redo=True).execute()

        saved = load_run_metadata(report.metadata_path)
        assert saved["session_ids"] == {"case": "after"}
        assert "openclaw_profile_dirs" not in saved
        assert (saved["attempt_count"], saved["succeeded"], saved["failed"]) == (2, 1, 1)

    def _make_settings(self, tmp_path: Path, agent_name: str = "cosh") -> Settings:
        return Settings(
            agent=AgentConfig(name=agent_name),
            dataset=DatasetConfig(subset="lite", split="test"),
            output=OutputConfig(output_dir=tmp_path),
        )

    def test_execute_env_check_failure_propagates(self, tmp_path):
        settings = self._make_settings(tmp_path)
        session = RunSession(settings)

        with (
            patch(
                "swe_runner.run.session.check_agent_environment",
                side_effect=AgentEnvironmentError("Docker not running"),
            ),
            pytest.raises(AgentEnvironmentError, match="Docker not running"),
        ):
            session.execute()

    def test_execute_unknown_agent_propagates(self, tmp_path):
        settings = self._make_settings(tmp_path, agent_name="nonexistent")
        session = RunSession(settings)

        with (
            patch("swe_runner.run.session.check_agent_environment"),
            patch("swe_runner.run.session.get_agent", side_effect=KeyError("Unknown agent")),
            pytest.raises(KeyError),
        ):
            session.execute()

    def test_execute_no_instances_returns_empty_report(self, tmp_path):
        settings = self._make_settings(tmp_path)
        session = RunSession(settings)

        with (
            patch("swe_runner.run.session.check_agent_environment"),
            patch("swe_runner.run.session.get_agent", return_value=MagicMock()),
            patch("swe_runner.run.session.load_dataset", return_value=[]),
        ):
            report = session.execute()

        assert report.total == 0
        assert report.metadata_path is None

    def test_fully_skipped_resume_preserves_previous_run_metadata(self, tmp_path):
        settings = self._make_settings(tmp_path)
        result_dir = tmp_path / "results"
        result_dir.mkdir()
        (result_dir / "case.json").write_text('{"instance_id": "case", "success": true}')
        metadata = tmp_path / "run_metadata.json"
        previous = b'{"run_count": 1, "workers": 3, "ended_at_ns": 2000000000, "instance_ids": ["case"]}'
        metadata.write_bytes(previous)

        with (
            patch("swe_runner.run.session.check_agent_environment"),
            patch("swe_runner.run.session.get_agent") as agent,
            patch("swe_runner.run.session.load_dataset", return_value=[_make_instance("case")]),
        ):
            report = RunSession(settings).execute()

        agent.return_value.prepare_batch.assert_not_called()
        assert report.total == 0
        assert metadata.read_bytes() == previous

    def test_execute_success_writes_metadata(self, tmp_path):
        settings = self._make_settings(tmp_path)
        session = RunSession(settings)
        results = [_make_result("i1", session_id="sess-1")]

        with (
            patch("swe_runner.run.session.check_agent_environment"),
            patch("swe_runner.run.session.get_agent", return_value=MagicMock()),
            patch("swe_runner.run.session.load_dataset", return_value=[_make_instance("i1")]),
            patch("swe_runner.run.session.Orchestrator") as mock_orch_cls,
            patch("swe_runner.run.session.RunOutputStore") as mock_store_cls,
        ):
            mock_store = mock_store_cls.return_value
            mock_store.write_run_metadata.return_value = tmp_path / "run_metadata.json"
            mock_orch_cls.return_value.run_batch.return_value = results
            report = session.execute()

        assert report.succeeded == 1
        assert report.total == 1
        assert report.metadata_path == tmp_path / "run_metadata.json"
        mock_store_cls.assert_called_once_with(tmp_path)
        mock_store.write_run_metadata.assert_called_once()
        snapshot = mock_store.write_run_metadata.call_args.args[0]
        assert snapshot.metadata_mappings == {"session_ids": {"i1": "sess-1"}}

    def test_execute_passes_redo_to_orchestrator(self, tmp_path):
        settings = self._make_settings(tmp_path)
        session = RunSession(settings, redo=True)

        with (
            patch("swe_runner.run.session.check_agent_environment"),
            patch("swe_runner.run.session.get_agent", return_value=MagicMock()),
            patch("swe_runner.run.session.load_dataset", return_value=[_make_instance()]),
            patch("swe_runner.run.session.Orchestrator") as mock_orch_cls,
            patch("swe_runner.run.session.RunOutputStore") as mock_store_cls,
        ):
            mock_store_cls.return_value.write_run_metadata.return_value = tmp_path / "meta.json"
            mock_orch_cls.return_value.run_batch.return_value = [_make_result()]
            session.execute()

        assert mock_orch_cls.call_args.kwargs["redo"] is True

    def test_execute_passes_output_dir_as_disk_path_to_env_check(self, tmp_path):
        custom_output = tmp_path / "custom" / "run"
        settings = self._make_settings(custom_output, agent_name="openclaw")
        session = RunSession(settings)

        with (
            patch("swe_runner.run.session.check_agent_environment") as mock_env_check,
            patch("swe_runner.run.session.get_agent", return_value=MagicMock()),
            patch("swe_runner.run.session.load_dataset", return_value=[]),
        ):
            session.execute()

        mock_env_check.assert_called_once_with("openclaw", disk_path=custom_output)

    def test_execute_checks_output_dir_filesystem_instead_of_root(self, tmp_path):
        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        custom_output = tmp_path / "nested" / "run"
        resolved_root = tmp_path.resolve()
        settings = self._make_settings(custom_output, agent_name="openclaw")
        seen_paths: list[Path] = []

        def roomy_output_full_root(path: str) -> object:
            resolved = Path(path).resolve()
            seen_paths.append(resolved)
            if resolved == resolved_root:
                return DiskUsage(total=500 * 1024**3, used=100 * 1024**3, free=400 * 1024**3)
            return DiskUsage(total=50 * 1024**3, used=49 * 1024**3, free=1 * 1024**3)

        def full_output_roomy_root(path: str) -> object:
            resolved = Path(path).resolve()
            if resolved == resolved_root:
                return DiskUsage(total=50 * 1024**3, used=49 * 1024**3, free=1 * 1024**3)
            return DiskUsage(total=500 * 1024**3, used=100 * 1024**3, free=400 * 1024**3)

        with (
            patch("swe_runner.agents.env_checks.check_docker_available"),
            patch("swe_runner.agents.env_checks.check_agent_binary"),
            patch("shutil.disk_usage", side_effect=roomy_output_full_root),
            patch("swe_runner.run.session.get_agent", return_value=MagicMock()),
            patch("swe_runner.run.session.load_dataset", return_value=[]),
        ):
            report = RunSession(settings).execute()

        assert report.total == 0
        assert seen_paths == [resolved_root]

        with (
            patch("swe_runner.agents.env_checks.check_docker_available"),
            patch("swe_runner.agents.env_checks.check_agent_binary"),
            patch("shutil.disk_usage", side_effect=full_output_roomy_root),
            pytest.raises(AgentEnvironmentError, match="Insufficient disk space"),
        ):
            RunSession(settings).execute()

    def test_execute_abort_skips_queued_instances_and_metadata_write(self, tmp_path):
        settings = self._make_settings(tmp_path)
        agent = MagicMock()
        agent.name = "cosh"
        started: list[str] = []

        def fail_first(_agent, _settings, instance, _output_dir):
            started.append(instance.instance_id)
            raise OSError("disk full")

        with (
            patch("swe_runner.run.session.check_agent_environment"),
            patch("swe_runner.run.session.get_agent", return_value=agent),
            patch("swe_runner.run.session.load_dataset", return_value=[_make_instance(f"i{n}") for n in range(3)]),
            patch("swe_runner.run.execution.orchestrator.run_instance", side_effect=fail_first),
            pytest.raises(OSError, match="disk full"),
        ):
            RunSession(settings).execute()

        assert started == ["i0"]
        agent.post_batch.assert_called_once_with()
        assert not (tmp_path / "run_metadata.json").exists()

    def test_resume_after_late_save_error_keeps_completed_sessions(self, tmp_path: Path) -> None:
        settings = self._make_settings(tmp_path, "openclaw")
        store = RunOutputStore(tmp_path)
        blocked = store.results_dir / "second.json"
        blocked.mkdir(parents=True)
        cases = [_make_instance("first"), _make_instance("second")]
        attempted: list[str] = []

        def save(instance: SWEInstance, output_dir: Path) -> InstanceResult:
            key = instance.instance_id
            attempted.append(key)
            result = _make_result(key, session_id=f"session-{key}", profile_dir=f"/profiles/{key}")
            result.prediction = Prediction(instance_id=key, model_name_or_path="openclaw", model_patch="diff")
            RunOutputStore(output_dir).save_instance_result(result)
            return result

        with (
            patch("swe_runner.run.session.check_agent_environment"),
            patch("swe_runner.run.session.get_agent") as get_agent,
            patch("swe_runner.run.session.load_dataset", return_value=cases),
            patch("swe_runner.run.session.Orchestrator.run_single", side_effect=save),
        ):
            get_agent.return_value.name = settings.agent.name
            with pytest.raises(OSError):
                RunSession(settings).execute()
            assert store.load_attempted_instance_ids() == {"first"}
            blocked.rmdir()
            resumed = RunSession(settings).execute()

        assert attempted == ["first", "second", "second"]
        assert resumed.instance_ids == ["second"]
        metadata = load_run_metadata(store.run_metadata_path)
        assert metadata["instance_ids"] == ["first", "second"]
        assert metadata["session_ids"] == {"first": "session-first", "second": "session-second"}
        assert metadata["openclaw_profile_dirs"] == {"first": "/profiles/first", "second": "/profiles/second"}
        assert (metadata["run_count"], metadata["attempt_count"], metadata["succeeded"]) == (2, 2, 2)

    def test_interrupt_after_save_records_failure_before_progress(self, tmp_path: Path) -> None:
        settings = self._make_settings(tmp_path)
        result = _make_result("first", success=False, session_id="saved")
        with (
            patch("swe_runner.run.session.check_agent_environment"),
            patch("swe_runner.run.session.get_agent") as agent,
            patch("swe_runner.run.session.load_dataset", return_value=[result.instance, _make_instance("queued")]),
            patch("swe_runner.run.session.Orchestrator.run_single", return_value=result) as run,
            patch(
                "swe_runner.run.execution.batch_progress.RichBatchProgress.record_completion",
                side_effect=KeyboardInterrupt,
            ),
            pytest.raises(KeyboardInterrupt),
        ):
            RunSession(settings).execute()
        run.assert_called_once()
        agent.return_value.post_batch.assert_called_once_with()
        saved = load_run_metadata(tmp_path / "run_metadata.json")
        assert saved["session_ids"] == {"first": "saved"}
        assert (saved["attempt_count"], saved["failed"], saved["succeeded"]) == (1, 1, 0)

    def test_partial_metadata_error_does_not_replace_batch_error(self, tmp_path: Path) -> None:
        settings = self._make_settings(tmp_path)
        first = _make_result("first")
        with (
            patch("swe_runner.run.session.check_agent_environment"),
            patch("swe_runner.run.session.get_agent"),
            patch("swe_runner.run.session.load_dataset", return_value=[first.instance, _make_instance("second")]),
            patch("swe_runner.run.session.Orchestrator.run_single", side_effect=[first, RuntimeError("batch failed")]),
            patch.object(RunOutputStore, "write_run_metadata", side_effect=OSError("metadata unavailable")) as write,
            pytest.raises(RuntimeError, match="batch failed"),
        ):
            RunSession(settings).execute()
        write.assert_called_once()

    def test_partial_metadata_interrupt_does_not_replace_batch_error(self, tmp_path: Path) -> None:
        settings = self._make_settings(tmp_path)
        first = _make_result("first")
        for metadata_error in (KeyboardInterrupt("metadata interrupted"), SystemExit("metadata exit")):
            try:
                with (
                    patch("swe_runner.run.session.check_agent_environment"),
                    patch("swe_runner.run.session.get_agent"),
                    patch(
                        "swe_runner.run.session.load_dataset",
                        return_value=[first.instance, _make_instance("second")],
                    ),
                    patch(
                        "swe_runner.run.session.Orchestrator.run_single",
                        side_effect=[first, RuntimeError("batch failed")],
                    ),
                    patch.object(RunOutputStore, "write_run_metadata", side_effect=metadata_error) as write,
                ):
                    RunSession(settings).execute()
            except BaseException as exc:
                assert isinstance(exc, RuntimeError)
                assert str(exc) == "batch failed"
            else:
                raise AssertionError("expected the batch error to propagate")
            write.assert_called_once()
