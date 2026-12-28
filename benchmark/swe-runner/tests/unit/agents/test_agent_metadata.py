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

"""Tests for agent run metadata collection."""

from collections.abc import Mapping

import pytest

from swe_runner.agents import metadata as metadata_module
from swe_runner.agents.metadata import CollectedMetadata, collect_result_metadata


def test_collect_result_metadata_extracts_common_session_id() -> None:
    collected = collect_result_metadata({"session_id": "sess-1"})

    assert collected.instance_result_fields == {"session_id": "sess-1"}
    assert collected.run_metadata_mappings == {"session_ids": "sess-1"}


def test_collect_result_metadata_extracts_openclaw_fields() -> None:
    collected = collect_result_metadata(
        {
            "session_id": "sess-1",
            "openclaw_profile_dir": "/tmp/profile",
            "openclaw_returncode": "2",
            "openclaw_error_log": "/tmp/openclaw-errors/case.log",
        }
    )

    assert collected.instance_result_fields == {
        "session_id": "sess-1",
        "openclaw_returncode": "2",
        "openclaw_error_log": "/tmp/openclaw-errors/case.log",
    }
    assert collected.run_metadata_mappings == {
        "session_ids": "sess-1",
        "openclaw_profile_dirs": "/tmp/profile",
    }


@pytest.mark.parametrize("bad_path", [" /tmp/profile\x85", " /tmp/profile\u200b", " /tmp/profile\ufeff"])
def test_collect_result_metadata_drops_invalid_openclaw_profile_path(bad_path: str) -> None:
    collected = collect_result_metadata({"openclaw_profile_dir": bad_path})
    assert "openclaw_profile_dirs" not in collected.run_metadata_mappings


def test_collect_result_metadata_preserves_the_profile_path_spelling() -> None:
    raw_path = "run/openclaw-profiles/ profile "
    collected = collect_result_metadata({"openclaw_profile_dir": raw_path})
    assert collected.run_metadata_mappings["openclaw_profile_dirs"] == raw_path
    edge_spaced_path = " profile "
    collected = collect_result_metadata({"openclaw_profile_dir": edge_spaced_path})
    assert collected.run_metadata_mappings["openclaw_profile_dirs"] == edge_spaced_path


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


def test_collect_result_metadata_dedupes_legacy_and_descriptor_collectors(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def collector(metadata: Mapping[str, object]) -> CollectedMetadata:
        del metadata
        calls.append("once")
        return CollectedMetadata(instance_result_fields={"custom": "1"})

    monkeypatch.setattr(metadata_module, "iter_metadata_collectors", lambda: (collector,))
    monkeypatch.setattr(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [collector])

    collected = collect_result_metadata({})

    assert calls == ["once"]
    assert collected.instance_result_fields == {"custom": "1"}
