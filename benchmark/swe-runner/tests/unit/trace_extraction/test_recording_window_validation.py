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
"""Window validation for OpenClaw JSONL trace recording."""
from __future__ import annotations
from pathlib import Path
from unittest.mock import patch
import pytest
from swe_runner.trace_extraction.recording import (
    OpenClawJsonlTraceRecorder,
    record_openclaw_jsonl_traces_in_window,
)
class TestRecordWindowTimestamps:
    @pytest.mark.parametrize("field", ["start_ns", "end_ns"])
    @pytest.mark.parametrize("bad_value", [None, True, False, 1.5, "10", [], {}])
    def test_non_integer_timestamps_are_rejected(self, tmp_path: Path, field: str, bad_value: object) -> None:
        values = {"start_ns": 0, "end_ns": 10}
        values[field] = bad_value
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces") as mock_iter:
            with pytest.raises(ValueError, match=f"{field} must be an integer nanosecond timestamp"):
                recorder.record_window(trace_root=tmp_path / "traces", **values)  # type: ignore[arg-type]
        mock_iter.assert_not_called()
    @pytest.mark.parametrize("field", ["start_ns", "end_ns"])
    @pytest.mark.parametrize("bad_value", [-1, -100, -(10**20)])
    def test_negative_timestamps_are_rejected(self, tmp_path: Path, field: str, bad_value: int) -> None:
        values = {"start_ns": 0, "end_ns": 10}
        values[field] = bad_value
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces") as mock_iter:
            with pytest.raises(ValueError, match=f"{field} must be non-negative"):
                recorder.record_window(trace_root=tmp_path / "traces", **values)
        mock_iter.assert_not_called()
    @pytest.mark.parametrize(("start_ns", "end_ns"), [(1, 0), (100, 99), (10**12, 10**12 - 1)])
    def test_reversed_window_is_rejected(self, tmp_path: Path, start_ns: int, end_ns: int) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces") as mock_iter:
            with pytest.raises(ValueError, match="end_ns must be >= start_ns"):
                recorder.record_window(start_ns=start_ns, end_ns=end_ns, trace_root=tmp_path / "traces")
        mock_iter.assert_not_called()
    @pytest.mark.parametrize(("start_ns", "end_ns"), [(0, 0), (0, 10), (10, 10), (0, 10**20)])
    def test_valid_windows_reach_the_iterator(self, tmp_path: Path, start_ns: int, end_ns: int) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with patch(
            "swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces",
            return_value=[],
        ) as mock_iter:
            result = recorder.record_window(start_ns=start_ns, end_ns=end_ns, trace_root=tmp_path / "traces")
        assert result == []
        assert mock_iter.call_args.kwargs["start_ns"] == start_ns
        assert mock_iter.call_args.kwargs["end_ns"] == end_ns
    def test_window_validation_precedes_trace_root_validation(self, tmp_path: Path) -> None:
        blocker = tmp_path / "blocker"
        blocker.write_text("file", encoding="utf-8")
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with pytest.raises(ValueError, match="end_ns must be >= start_ns"):
            recorder.record_window(start_ns=5, end_ns=4, trace_root=blocker / "traces")
    def test_valid_window_still_validates_trace_root(self, tmp_path: Path) -> None:
        blocker = tmp_path / "blocker"
        blocker.write_text("file", encoding="utf-8")
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with pytest.raises(Exception, match="Invalid trace_root"):
            recorder.record_window(start_ns=0, end_ns=10, trace_root=blocker / "traces")
class TestWindowValidationBatches:
    def test_batch_non_integer_timestamps_rejected(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        for bad in (None, True, False, 1.5, "10", []):
            with pytest.raises(ValueError, match="integer nanosecond timestamp"):
                recorder.record_window(start_ns=bad, end_ns=10, trace_root=tmp_path / "t")  # type: ignore[arg-type]
    def test_batch_negative_timestamps_rejected(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        for bad in (-1, -100, -(10**20)):
            with pytest.raises(ValueError, match="must be non-negative"):
                recorder.record_window(start_ns=0, end_ns=bad, trace_root=tmp_path / "t")
    def test_batch_reversed_windows_rejected(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        for start, end in ((1, 0), (100, 99), (10**12, 10**12 - 1)):
            with pytest.raises(ValueError, match="end_ns must be >= start_ns"):
                recorder.record_window(start_ns=start, end_ns=end, trace_root=tmp_path / "t")
    def test_batch_valid_windows_accepted(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        for start, end in ((0, 0), (0, 10), (10, 10), (0, 10**20)):
            with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces", return_value=[]):
                assert recorder.record_window(start_ns=start, end_ns=end, trace_root=tmp_path / "t") == []
    def test_batch_wrapper_invalid_windows_rejected(self, tmp_path: Path) -> None:
        for start, end in ((-1, 10), (0, -1), (5, 4), (True, 10)):
            with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces") as mock_iter:
                with pytest.raises(ValueError):
                    record_openclaw_jsonl_traces_in_window(start, end, trace_root=tmp_path / "t")  # type: ignore[arg-type]
                mock_iter.assert_not_called()
class TestIdSetValidation:
    def test_batch_invalid_id_sets_rejected(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        for field, bad in (("instance_ids", ["i"]), ("session_ids", ["s"]), ("instance_ids", {"bad\x00id"}), ("session_ids", {""})):
            kwargs = {field: bad}
            with pytest.raises(ValueError, match=field):
                recorder.record_window(start_ns=0, end_ns=10, trace_root=tmp_path / "t", **kwargs)
    def test_batch_valid_id_sets_reach_iterator(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        for kwargs in ({"instance_ids": {"i1"}}, {"session_ids": {"s1"}}, {"instance_ids": frozenset({"i2"})}):
            with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces", return_value=[]) as mock_iter:
                assert recorder.record_window(start_ns=0, end_ns=10, trace_root=tmp_path / "t", **kwargs) == []
            assert mock_iter.called
    def test_id_set_validation_precedes_trace_root_resolution(self, tmp_path: Path) -> None:
        blocker = tmp_path / "blocker"
        blocker.write_text("file", encoding="utf-8")
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with pytest.raises(ValueError, match="instance_ids"):
            recorder.record_window(start_ns=0, end_ns=10, trace_root=blocker / "t", instance_ids=["bad"])  # type: ignore[arg-type]
class TestWrapperWindowValidation:
    @pytest.mark.parametrize("field", ["start_ns", "end_ns"])
    @pytest.mark.parametrize("bad_value", [None, True, False, 1.5, "10"])
    def test_wrapper_rejects_non_integer_timestamps(self, tmp_path: Path, field: str, bad_value: object) -> None:
        values = {"start_ns": 0, "end_ns": 10}
        values[field] = bad_value
        with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces") as mock_iter:
            with pytest.raises(ValueError, match=f"{field} must be an integer nanosecond timestamp"):
                record_openclaw_jsonl_traces_in_window(trace_root=tmp_path / "traces", **values)  # type: ignore[arg-type]
        mock_iter.assert_not_called()
    @pytest.mark.parametrize(("start_ns", "end_ns"), [(-1, 10), (0, -1), (5, 4)])
    def test_wrapper_rejects_negative_or_reversed_window(self, tmp_path: Path, start_ns: int, end_ns: int) -> None:
        with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces") as mock_iter:
            with pytest.raises(ValueError):
                record_openclaw_jsonl_traces_in_window(
                    start_ns=start_ns, end_ns=end_ns, trace_root=tmp_path / "traces"
                )
        mock_iter.assert_not_called()
    def test_wrapper_validates_session_bindings_before_scanning(self, tmp_path: Path) -> None:
        with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces") as mock_iter:
            with pytest.raises(ValueError, match="control characters"):
                record_openclaw_jsonl_traces_in_window(
                    0,
                    10,
                    trace_root=tmp_path / "traces",
                    session_instances={"s1": "bad\x00binding"},
                )
        mock_iter.assert_not_called()
    def test_window_error_message_mentions_received_value(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with pytest.raises(ValueError, match="True"):
            recorder.record_window(start_ns=True, end_ns=10, trace_root=tmp_path / "traces")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="-7"):
            recorder.record_window(start_ns=0, end_ns=-7, trace_root=tmp_path / "traces")
    def test_window_validation_runs_before_session_binding_validation(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with pytest.raises(ValueError, match="end_ns must be >= start_ns"):
            recorder.record_window(
                start_ns=10,
                end_ns=5,
                trace_root=tmp_path / "traces",
                session_instances=["not-a-mapping"],  # type: ignore[arg-type]
            )
    def test_wrapper_accepts_zero_window(self, tmp_path: Path) -> None:
        with patch(
            "swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces",
            return_value=[],
        ) as mock_iter:
            result = record_openclaw_jsonl_traces_in_window(0, 0, trace_root=tmp_path / "traces")
        assert result == []
        assert mock_iter.call_args.kwargs["start_ns"] == 0
        assert mock_iter.call_args.kwargs["end_ns"] == 0
