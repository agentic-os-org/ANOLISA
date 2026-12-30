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
"""Validation of explicit session-to-instance trace bindings."""
from __future__ import annotations
import json
from pathlib import Path
from unittest.mock import patch
import pytest
from swe_runner.trace_extraction.recording import OpenClawJsonlTraceRecorder
def _sample_trace(session_id: str = "s1", issue_id: str = "valid-instance") -> dict[str, object]:
    return {
        "session_id": session_id,
        "issue_id": issue_id,
        "session_file": "session.jsonl",
        "messages": [],
    }
class TestSessionInstancesShape:
    @pytest.mark.parametrize("bad_mapping", [["s1"], ("s1",), "s1", 123, {1: "inst"}])
    def test_non_mapping_or_non_string_keys_are_rejected(self, tmp_path: Path, bad_mapping: object) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces") as mock_iter:
            with pytest.raises(ValueError, match="session_instances"):
                recorder.record_window(
                    start_ns=0,
                    end_ns=10,
                    trace_root=tmp_path / "traces",
                    session_instances=bad_mapping,  # type: ignore[arg-type]
                )
        mock_iter.assert_not_called()
    @pytest.mark.parametrize("bad_key", ["", "   ", "\t", "s\x001", "s\n1", "s\x7f1", "s\u00851"])
    def test_invalid_session_keys_are_rejected(self, tmp_path: Path, bad_key: str) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces") as mock_iter:
            with pytest.raises(ValueError, match="session_instances keys"):
                recorder.record_window(
                    start_ns=0,
                    end_ns=10,
                    trace_root=tmp_path / "traces",
                    session_instances={bad_key: "inst-1"},
                )
        mock_iter.assert_not_called()
class TestSessionBindingBatches:
    def test_batch_invalid_keys_rejected(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        for bad_key in ("", "  ", "\t", "s\x001", "s\n1", "s\x7f1"):
            with pytest.raises(ValueError, match="session_instances keys"):
                recorder.record_window(start_ns=0, end_ns=10, trace_root=tmp_path / "t", session_instances={bad_key: "i"})
    def test_batch_control_bindings_rejected(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        for bad_value in ("a\x00b", "a\nb", "a\tb", "a\x7fb", "a\u0085b"):
            with pytest.raises(ValueError, match="control characters"):
                recorder.record_window(start_ns=0, end_ns=10, trace_root=tmp_path / "t", session_instances={"s1": bad_value})
    def test_batch_non_mapping_values_rejected(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        for bad_mapping in (["s1"], ("s1",), "s1", 123, {1: "i"}):
            with pytest.raises(ValueError, match="session_instances"):
                recorder.record_window(start_ns=0, end_ns=10, trace_root=tmp_path / "t", session_instances=bad_mapping)  # type: ignore[arg-type]
    def test_batch_ignored_values_keep_original_issue_id(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        for ignored in ("", "   ", None, 123):
            with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces", return_value=[_sample_trace()]):
                files = recorder.record_window(start_ns=0, end_ns=10, trace_root=tmp_path / "t", session_instances={"s1": ignored})  # type: ignore[dict-item]
            assert json.loads(files[0].read_text(encoding="utf-8"))["issue_id"] == "valid-instance"
    def test_batch_safe_bindings_override_issue_id(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        for session_id, bound in (("s1", "inst-a"), ("会话-1", "bound-实例")):
            with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces", return_value=[_sample_trace(session_id=session_id)]):
                files = recorder.record_window(start_ns=0, end_ns=10, trace_root=tmp_path / "t", session_instances={session_id: bound})
            assert json.loads(files[0].read_text(encoding="utf-8"))["issue_id"] == bound
class TestSessionInstanceValues:
    @pytest.mark.parametrize("bad_value", ["bad\x00id", "bad\nid", "bad\tid", "bad\x7fid", "bad\u0085id"])
    def test_control_characters_in_bindings_are_rejected(self, tmp_path: Path, bad_value: str) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces") as mock_iter:
            with pytest.raises(ValueError, match="must not contain control characters"):
                recorder.record_window(
                    start_ns=0,
                    end_ns=10,
                    trace_root=tmp_path / "traces",
                    session_instances={"s1": bad_value},
                )
        mock_iter.assert_not_called()
    @pytest.mark.parametrize("ignored_value", ["", "   ", None, 123])
    def test_blank_or_nonstring_bindings_are_still_ignored(
        self, tmp_path: Path, ignored_value: object
    ) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        trace_root = tmp_path / "traces"
        with patch(
            "swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces",
            return_value=[_sample_trace()],
        ):
            files = recorder.record_window(
                start_ns=0,
                end_ns=10,
                trace_root=trace_root,
                session_instances={"s1": ignored_value},  # type: ignore[dict-item]
            )
        assert len(files) == 1
        assert json.loads(files[0].read_text(encoding="utf-8"))["issue_id"] == "valid-instance"
    def test_safe_binding_overrides_issue_id(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        trace_root = tmp_path / "traces"
        with patch(
            "swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces",
            return_value=[_sample_trace()],
        ):
            files = recorder.record_window(
                start_ns=0,
                end_ns=10,
                trace_root=trace_root,
                session_instances={"s1": "bound-instance"},
            )
        assert len(files) == 1
        assert json.loads(files[0].read_text(encoding="utf-8"))["issue_id"] == "bound-instance"
        assert files[0].parent.name == "bound-instance"
    def test_unicode_binding_is_accepted(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        trace_root = tmp_path / "traces"
        with patch(
            "swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces",
            return_value=[_sample_trace()],
        ):
            files = recorder.record_window(
                start_ns=0,
                end_ns=10,
                trace_root=trace_root,
                session_instances={"s1": "bound-实例"},
            )
        assert len(files) == 1
        assert json.loads(files[0].read_text(encoding="utf-8"))["issue_id"] == "bound-实例"
    def test_safe_binding_takes_precedence_over_invalid_window_after_window_check(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces") as mock_iter:
            with pytest.raises(ValueError, match="end_ns must be >= start_ns"):
                recorder.record_window(
                    start_ns=5,
                    end_ns=4,
                    trace_root=tmp_path / "traces",
                    session_instances={"s1": "bad\x00binding"},
                )
        mock_iter.assert_not_called()
    def test_binding_validation_precedes_trace_root_resolution(self, tmp_path: Path) -> None:
        blocker = tmp_path / "blocker"
        blocker.write_text("file", encoding="utf-8")
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with pytest.raises(ValueError, match="control characters"):
            recorder.record_window(
                start_ns=0,
                end_ns=10,
                trace_root=blocker / "traces",
                session_instances={"s1": "bad\x00binding"},
            )
    def test_unicode_session_key_without_control_chars_is_accepted(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        with patch(
            "swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces",
            return_value=[_sample_trace(session_id="会话-1")],
        ):
            files = recorder.record_window(
                start_ns=0,
                end_ns=10,
                trace_root=tmp_path / "traces",
                session_instances={"会话-1": "bound-instance"},
            )
        assert len(files) == 1
        assert json.loads(files[0].read_text(encoding="utf-8"))["issue_id"] == "bound-instance"
    def test_multiple_invalid_bindings_are_all_rejected(self, tmp_path: Path) -> None:
        bad_values = ["a\x00b", "a\nb", "a\tb", "a\x7fb"]
        for bad_value in bad_values:
            recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
            with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces") as mock_iter:
                with pytest.raises(ValueError, match="control characters"):
                    recorder.record_window(
                        start_ns=0,
                        end_ns=10,
                        trace_root=tmp_path / "traces",
                        session_instances={"s1": bad_value},
                    )
                mock_iter.assert_not_called()
    def test_valid_mapping_with_ignored_and_used_entries(self, tmp_path: Path) -> None:
        recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
        trace_root = tmp_path / "traces"
        bindings = {"s1": "used-instance", "s2": "   ", "s3": None}
        with patch(
            "swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces",
            return_value=[_sample_trace()],
        ):
            files = recorder.record_window(
                start_ns=0,
                end_ns=10,
                trace_root=trace_root,
                session_instances=bindings,  # type: ignore[dict-item]
            )
        assert len(files) == 1
        assert json.loads(files[0].read_text(encoding="utf-8"))["issue_id"] == "used-instance"
