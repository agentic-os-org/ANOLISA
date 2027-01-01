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

"""Regression tests for metadata collector isolation, dedupe, and validation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase
from unittest.mock import Mock, patch

import pytest

from swe_runner.agents import metadata as metadata_module
from swe_runner.agents.metadata import CollectedMetadata, _merge_collected_metadata, collect_result_metadata
from swe_runner.common.models import AgentResult, InstanceResult, Prediction, SWEInstance
from swe_runner.run.io.instance_result_summary import build_instance_result_summary
from swe_runner.run.io.output_store import RunOutputStore, load_run_metadata
from swe_runner.run.io.report import RunReport
from swe_runner.run.io.run_metadata import RunMetadataSnapshot, merge_run_metadata


def _result(metadata: dict[str, str]) -> InstanceResult:
    instance = SWEInstance(
        instance_id="inst-1",
        repo="example/repo",
        version="1.0",
        base_commit="abc123",
        problem_statement="Fix it",
        patch="",
        test_patch="",
    )
    return InstanceResult(
        instance=instance,
        prediction=Prediction(instance_id="inst-1", model_name_or_path="cosh", model_patch="diff"),
        agent_result=AgentResult(
            raw_output="ok", patch="diff", success=True, duration_seconds=1.5, metadata=metadata
        ),
        success=True,
    )


class _BoundCollector:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def collect(self, metadata: Mapping[str, object]) -> CollectedMetadata:
        del metadata
        self.calls.append("bound")
        return CollectedMetadata(instance_result_fields={"bound": "1"})


def test_collect_result_metadata_keeps_input_mapping_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    def mutator(metadata: Mapping[str, object]) -> CollectedMetadata:
        with pytest.raises(TypeError):
            metadata["session_id"] = "mutated"  # type: ignore[index]
        return CollectedMetadata(instance_result_fields={"custom": "1"})

    monkeypatch.setattr(metadata_module, "iter_metadata_collectors", lambda: (mutator,))
    monkeypatch.setattr(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [])

    raw = {"session_id": "sess-1"}
    collected = collect_result_metadata(raw)

    assert raw == {"session_id": "sess-1"}
    assert collected.instance_result_fields == {"session_id": "sess-1", "custom": "1"}
    assert collected.run_metadata_mappings == {"session_ids": "sess-1"}


def test_collect_result_metadata_dedupes_descriptor_and_legacy_collectors(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    holder = _BoundCollector(calls)

    monkeypatch.setattr(metadata_module, "iter_metadata_collectors", lambda: (holder.collect, holder.collect))
    monkeypatch.setattr(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [holder.collect])

    collected = collect_result_metadata({})

    assert calls == ["bound"]
    assert collected.instance_result_fields == {"bound": "1"}


@pytest.mark.parametrize("bad_result", [None, {"session_id": "x"}, "not-metadata"])
def test_collect_result_metadata_rejects_non_collected_metadata_return(
    monkeypatch: pytest.MonkeyPatch, bad_result: object
) -> None:
    def bad_collector(metadata: Mapping[str, object]) -> object:
        del metadata
        return bad_result

    monkeypatch.setattr(metadata_module, "iter_metadata_collectors", lambda: (bad_collector,))
    monkeypatch.setattr(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [])

    with pytest.raises(TypeError, match="must return CollectedMetadata"):
        collect_result_metadata({})


def test_merge_collected_metadata_rejects_non_collected_items() -> None:
    with pytest.raises(TypeError, match="Expected CollectedMetadata item"):
        _merge_collected_metadata([CollectedMetadata(), {"session_id": "x"}])  # type: ignore[list-item]


def test_collect_result_metadata_merges_collectors_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    def first(metadata: Mapping[str, object]) -> CollectedMetadata:
        del metadata
        return CollectedMetadata(
            instance_result_fields={"a": "1", "shared": "first"},
            run_metadata_mappings={"m1": "x"},
        )

    def second(metadata: Mapping[str, object]) -> CollectedMetadata:
        del metadata
        return CollectedMetadata(
            instance_result_fields={"b": "2", "shared": "second"},
            run_metadata_mappings={"m2": "y"},
        )

    monkeypatch.setattr(metadata_module, "iter_metadata_collectors", lambda: (first, second))
    monkeypatch.setattr(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [])

    collected = collect_result_metadata({})

    assert collected.instance_result_fields == {"a": "1", "b": "2", "shared": "second"}
    assert collected.run_metadata_mappings == {"m1": "x", "m2": "y"}


def test_summary_and_report_keep_original_session_after_collector_mutation(monkeypatch: pytest.MonkeyPatch) -> None:
    def mutator(metadata: Mapping[str, object]) -> CollectedMetadata:
        with pytest.raises(TypeError):
            metadata["session_id"] = "mutated"  # type: ignore[index]
        return CollectedMetadata(instance_result_fields={"custom": "1"})

    monkeypatch.setattr(metadata_module, "iter_metadata_collectors", lambda: (mutator,))
    monkeypatch.setattr(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [])

    result = _result({"session_id": "sess-1"})
    summary = build_instance_result_summary(result)
    report = RunReport.from_results([result], started_at_ns=1, ended_at_ns=2)

    assert summary["metadata"] == {"session_id": "sess-1"}
    assert summary["session_id"] == "sess-1"
    assert summary["custom"] == "1"
    assert report.metadata_mappings == {"session_ids": {"inst-1": "sess-1"}}


def test_collect_result_metadata_gives_collectors_a_deepcopyable_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import copy

    snapshots: list[object] = []

    def snapshot_collector(metadata: Mapping[str, object]) -> CollectedMetadata:
        snapshots.append(copy.deepcopy(metadata))
        return CollectedMetadata(instance_result_fields={"custom": "1"})

    monkeypatch.setattr(metadata_module, "iter_metadata_collectors", lambda: (snapshot_collector,))
    monkeypatch.setattr(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [])

    raw = {"session_id": "sess-1", "nested": {"k": [1, 2]}}
    collected = collect_result_metadata(raw)

    assert snapshots == [{"session_id": "sess-1", "nested": {"k": [1, 2]}}]
    assert collected.instance_result_fields == {"session_id": "sess-1", "custom": "1"}
    assert raw == {"session_id": "sess-1", "nested": {"k": [1, 2]}}


class TestMetadataOutputs(TestCase):
    """Exercise the actual report model and both JSON projections."""

    def setUp(self) -> None:
        legacy = patch.object(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [])
        self.addCleanup(legacy.stop)
        legacy.start()

    @staticmethod
    def _run_snapshot(report: RunReport) -> RunMetadataSnapshot:
        return RunMetadataSnapshot(
            started_at_ns=report.started_at_ns,
            ended_at_ns=report.ended_at_ns,
            agent_name="cosh",
            workers=1,
            instance_ids=report.instance_ids,
            succeeded=report.succeeded,
            metadata_mappings=report.metadata_mappings,
        )

    def _snapshot(self, report: RunReport) -> dict[str, Any]:
        return self._run_snapshot(report).to_payload()

    def test_report_accepts_good_mappings_alongside_non_string_values(self) -> None:
        for invalid in (None, 42, True, [], {"nested": "value"}, b"text"):
            with self.subTest(invalid=invalid):
                mappings: dict[str, Any] = {"tags": "ok", "other": invalid}
                collector = Mock(return_value=CollectedMetadata(run_metadata_mappings=mappings))
                with patch.object(metadata_module, "iter_metadata_collectors", return_value=(collector,)):
                    report = RunReport.from_results([_result({})], started_at_ns=1, ended_at_ns=2)

                self.assertEqual(report.metadata_mappings, {"tags": {"inst-1": "ok"}})
                payload = self._snapshot(report)
                self.assertNotIn("other", payload)
                self.assertEqual(payload["tags"], {"inst-1": "ok"})
                self.assertEqual(payload["succeeded"], 1)

    def test_report_discards_bad_keys_before_pydantic_can_coerce_them(self) -> None:
        for key in (b"session_ids", 42, None, " ", "\u3000"):
            with self.subTest(key=key):
                entries: dict[Any, str] = {key: "wrong", "custom": "valid"}
                collector = Mock(return_value=CollectedMetadata(run_metadata_mappings=entries))
                result = _result({"session_id": "original"})
                with patch.object(metadata_module, "iter_metadata_collectors", return_value=(collector,)):
                    report = RunReport.from_results([result], started_at_ns=10, ended_at_ns=20)

                self.assertEqual(
                    report.metadata_mappings,
                    {"session_ids": {"inst-1": "original"}, "custom": {"inst-1": "valid"}},
                )

    def test_summary_keeps_raw_metadata_when_promoted_session_is_blank(self) -> None:
        for session in (" ", "\n", "\u2003\t"):
            with self.subTest(session=session):
                raw = {"session_id": session, "other": "retained"}
                result = _result(raw)
                summary = build_instance_result_summary(result)
                report = RunReport.from_results([result], started_at_ns=1, ended_at_ns=2)

                self.assertEqual(summary["metadata"], raw)
                self.assertNotIn("session_id", summary)
                self.assertEqual(report.metadata_mappings, {})
                self.assertNotIn("session_ids", self._snapshot(report))

    def test_summary_drops_values_that_cannot_be_serialized(self) -> None:
        for invalid in (b"utf8", object(), {1, 2}, float("nan")):
            with self.subTest(invalid=invalid):
                fields: dict[str, Any] = {"extra": invalid, "score": "0", "success": "no"}
                collector = Mock(return_value=CollectedMetadata(instance_result_fields=fields))
                with patch.object(metadata_module, "iter_metadata_collectors", return_value=(collector,)):
                    summary = build_instance_result_summary(_result({"session_id": "a"}))

                restored = json.loads(json.dumps(summary, allow_nan=False))
                self.assertNotIn("extra", restored)
                self.assertEqual(restored["score"], "0")
                self.assertIs(restored["success"], True)
                self.assertEqual(restored["session_id"], "a")

    def test_legacy_collector_cannot_discard_the_common_session(self) -> None:
        for invalid in (None, 0, "", "\t ", b"changed"):
            with self.subTest(invalid=invalid):
                fields: dict[str, Any] = {"session_id": invalid, "tag": "ok"}
                mappings: dict[str, Any] = {"session_ids": invalid, "tags": "ok"}
                collector = Mock(return_value=CollectedMetadata(fields, mappings))
                result = _result({"session_id": "original"})
                with patch.object(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [collector]):
                    summary = build_instance_result_summary(result)
                    report = RunReport.from_results([result], started_at_ns=1, ended_at_ns=2)

                self.assertEqual(summary["session_id"], "original")
                self.assertEqual(summary["tag"], "ok")
                self.assertEqual(report.metadata_mappings["session_ids"], {"inst-1": "original"})
                self.assertEqual(report.metadata_mappings["tags"], {"inst-1": "ok"})
                self.assertEqual(collector.call_count, 2)

    def test_openclaw_artifacts_survive_a_blank_legacy_override(self) -> None:
        for path in ("profiles/one", "profiles/分组 1", " profiles/with spaces "):
            with self.subTest(path=path):
                raw = {"openclaw_profile_dir": path, "openclaw_returncode": "0"}
                override = CollectedMetadata(
                    instance_result_fields={"openclaw_returncode": " "},
                    run_metadata_mappings={"openclaw_profile_dirs": "\n"},
                )
                with patch.object(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [Mock(return_value=override)]):
                    result = _result(raw)
                    summary = build_instance_result_summary(result)
                    report = RunReport.from_results([result], started_at_ns=1, ended_at_ns=2)

                self.assertEqual(summary["openclaw_returncode"], "0")
                self.assertEqual(summary["metadata"], raw)
                self.assertEqual(self._snapshot(report)["openclaw_profile_dirs"], {"inst-1": path})

    def test_valid_legacy_values_keep_precedence_and_duplicate_hooks_run_once(self) -> None:
        for value in ("override", "  literal  ", "会话二"):
            with self.subTest(value=value):
                first = Mock(return_value=CollectedMetadata({"tag": "first"}, {"tags": "first"}))
                second = Mock(return_value=CollectedMetadata({"tag": value}, {"tags": value}))
                descriptor = patch.object(metadata_module, "iter_metadata_collectors", return_value=(first,))
                legacy = patch.object(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [first, second])
                with descriptor, legacy:
                    collected = collect_result_metadata({})

                self.assertEqual(collected.instance_result_fields, {"tag": value})
                self.assertEqual(collected.run_metadata_mappings, {"tags": value})
                first.assert_called_once()
                second.assert_called_once()

    def test_bad_entry_is_local_to_one_instance_in_either_batch_order(self) -> None:
        def by_instance(metadata: Mapping[str, object]) -> CollectedMetadata:
            tag = "good" if metadata["session_id"] == "s2" else None
            mappings: dict[str, Any] = {"tags": tag, "common": "kept"}
            return CollectedMetadata(run_metadata_mappings=mappings)

        first = _result({"session_id": "s1"})
        second = _result({"session_id": "s2"})
        second.instance.instance_id = "inst-2"
        assert second.prediction is not None
        second.prediction.instance_id = "inst-2"
        for batch in ([first, second], [second, first]):
            with self.subTest(first=batch[0].instance.instance_id):
                with patch.object(metadata_module, "iter_metadata_collectors", return_value=(by_instance,)):
                    report = RunReport.from_results(batch, started_at_ns=1, ended_at_ns=2)

                payload = self._snapshot(report)
                self.assertEqual(payload["tags"], {"inst-2": "good"})
                self.assertEqual(payload["common"], {"inst-1": "kept", "inst-2": "kept"})
                self.assertEqual(payload["session_ids"], {"inst-1": "s1", "inst-2": "s2"})
                self.assertEqual(payload["instance_count"], 2)

    def test_retry_replaces_only_the_attempted_session(self) -> None:
        previous = {
            "instance_ids": ["inst-1", "inst-2"],
            "session_ids": {"inst-1": "old", "inst-2": "untouched"},
            "run_count": 1,
        }
        for current in ("new", " ", ""):
            with self.subTest(current=current):
                invalid = CollectedMetadata(run_metadata_mappings={"session_ids": " "})
                collector = Mock(return_value=invalid)
                with patch.object(metadata_module, "iter_metadata_collectors", return_value=(collector,)):
                    result = _result({"session_id": current})
                    report = RunReport.from_results([result], started_at_ns=1, ended_at_ns=2)

                merged = merge_run_metadata(previous, self._snapshot(report))
                expected = {"inst-2": "untouched"}
                if current.strip():
                    expected["inst-1"] = current
                self.assertEqual(merged["session_ids"], expected)
                self.assertEqual(merged["run_count"], 2)
                self.assertEqual(previous["session_ids"]["inst-1"], "old")

    def test_reserved_keys_still_reach_the_snapshot_warning(self) -> None:
        for name, expected in (("workers", 1), ("agent_name", "cosh"), ("succeeded", 1)):
            with self.subTest(name=name):
                mappings = {name: "ignored", "tags": "kept", "empty": " "}
                collector = Mock(return_value=CollectedMetadata(run_metadata_mappings=mappings))
                with patch.object(metadata_module, "iter_metadata_collectors", return_value=(collector,)):
                    report = RunReport.from_results([_result({})], started_at_ns=1, ended_at_ns=2)

                with self.assertLogs("swe_runner.run.io.run_metadata", level="WARNING") as logs:
                    payload = self._snapshot(report)
                self.assertEqual(payload[name], expected)
                self.assertEqual(payload["tags"], {"inst-1": "kept"})
                self.assertNotIn("empty", report.metadata_mappings)
                self.assertIn("RUN_METADATA_RESERVED_KEY_IGNORED key=" + name, logs.output[0])

    def test_json_key_conversion_cannot_shadow_a_string_field(self) -> None:
        for key, text in ((1, "1"), (None, "null"), (False, "false")):
            with self.subTest(key=key):
                fields: dict[Any, str] = {text: "expected", key: "duplicate"}
                collector = Mock(return_value=CollectedMetadata(instance_result_fields=fields))
                with patch.object(metadata_module, "iter_metadata_collectors", return_value=(collector,)):
                    summary = build_instance_result_summary(_result({}))

                # JSON would stringify both keys identically, losing the first
                # value on read or invalidating the result on a strict resume.
                pairs = json.loads(json.dumps(summary), object_pairs_hook=list)
                matching_values = [value for name, value in pairs if name == text]
                self.assertEqual(matching_values, ["expected"])
                self.assertNotIn(key, summary)

    def test_saved_result_and_run_retain_the_same_session_on_resume(self) -> None:
        collector = Mock()
        metadata_module.register_metadata_collector(collector)
        for value in ("  ", None, b"other"):
            with self.subTest(override=value), TemporaryDirectory() as output:
                store = RunOutputStore(output)
                result = _result({"session_id": "agent-session"})
                fields: dict[Any, Any] = {"session_id": value, "1": "kept", 1: "collision"}
                mappings: dict[str, Any] = {"session_ids": value, "tags": "trial"}
                collector.return_value = CollectedMetadata(fields, mappings)

                store.save_instance_result(result)
                report = RunReport.from_results([result], started_at_ns=1, ended_at_ns=2)
                path = store.write_run_metadata(self._run_snapshot(report))

                saved = json.loads(store.result_path("inst-1").read_text(encoding="utf-8"))
                run = load_run_metadata(path)
                self.assertEqual(saved["1"], "kept")
                self.assertEqual(saved["session_id"], "agent-session")
                self.assertEqual(run["session_ids"], {"inst-1": saved["session_id"]})
                self.assertEqual(run["tags"], {"inst-1": "trial"})
                self.assertEqual(store.check_resume("cosh", candidates=[result.instance]), {"inst-1"})
