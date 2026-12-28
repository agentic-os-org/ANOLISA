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

"""Read-only result metadata views stay isolated and copy to plain dictionaries."""

from __future__ import annotations

import copy
from collections.abc import Mapping

import pytest

from swe_runner.agents import metadata as metadata_module
from swe_runner.agents.metadata import CollectedMetadata, collect_result_metadata
from swe_runner.agents.readonly_mapping import ReadOnlyMapping


def test_readonly_mapping_reads_and_copies_like_a_mapping() -> None:
    view = ReadOnlyMapping({"session_id": "sess-1", "nested": {"k": 1}})

    assert view["session_id"] == "sess-1"
    assert len(view) == 2
    assert dict(view.items()) == {"session_id": "sess-1", "nested": {"k": 1}}
    assert view.copy() == {"session_id": "sess-1", "nested": {"k": 1}}
    assert copy.deepcopy(view) == {"session_id": "sess-1", "nested": {"k": 1}}
    with pytest.raises(TypeError):
        view["session_id"] = "mutated"  # type: ignore[index]
    with pytest.raises(KeyError):
        _ = view["missing"]


def test_collect_result_metadata_copy_stays_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    copies: list[dict[str, object]] = []

    def copying_collector(metadata: Mapping[str, object]) -> CollectedMetadata:
        snapshot = copy.deepcopy(metadata)
        assert isinstance(snapshot, dict)
        with pytest.raises(TypeError):
            metadata["session_id"] = "mutated"  # type: ignore[index]
        snapshot["session_id"] = "copied"
        copies.append(snapshot)
        return CollectedMetadata(instance_result_fields={"custom": "1"})

    monkeypatch.setattr(metadata_module, "iter_metadata_collectors", lambda: (copying_collector,))
    monkeypatch.setattr(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [])

    raw = {"session_id": "sess-1"}
    collected = collect_result_metadata(raw)

    assert copies == [{"session_id": "copied"}]
    assert raw == {"session_id": "sess-1"}
    assert collected.instance_result_fields == {"session_id": "sess-1", "custom": "1"}
