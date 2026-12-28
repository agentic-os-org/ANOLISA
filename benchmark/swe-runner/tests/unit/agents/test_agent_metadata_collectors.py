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

from collections.abc import Mapping

import pytest

from swe_runner.agents import metadata as metadata_module
from swe_runner.agents.metadata import CollectedMetadata, _merge_collected_metadata, collect_result_metadata
from swe_runner.common.models import AgentResult, InstanceResult, Prediction, SWEInstance
from swe_runner.run.io.instance_result_summary import build_instance_result_summary
from swe_runner.run.io.report import RunReport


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
