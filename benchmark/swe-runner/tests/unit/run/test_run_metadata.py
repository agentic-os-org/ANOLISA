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

from __future__ import annotations

from swe_runner.run.io.run_metadata import RunMetadataSnapshot, merge_run_metadata


def test_run_metadata_snapshot_builds_persisted_payload() -> None:
    payload = RunMetadataSnapshot(
        started_at_ns=1_700_000_000_000_000_000,
        ended_at_ns=1_700_000_005_000_000_000,
        agent_name="openclaw",
        workers=4,
        instance_ids=["inst-a", "inst-b"],
        succeeded=1,
        metadata_mappings={"session_ids": {"inst-a": "session-a"}},
    ).to_payload()

    assert payload["started_at"] == "2023-11-14T22:13:20+00:00"
    assert payload["ended_at"] == "2023-11-14T22:13:25+00:00"
    assert payload["instance_count"] == 2
    assert payload["attempt_count"] == 2
    assert payload["failed"] == 1
    assert payload["run_count"] == 1
    assert payload["session_ids"] == {"inst-a": "session-a"}


def test_merge_run_metadata_preserves_attempts_and_overwrites_instance_metadata() -> None:
    existing = RunMetadataSnapshot(
        started_at_ns=10,
        ended_at_ns=20,
        agent_name="openclaw",
        workers=1,
        instance_ids=["inst-a"],
        succeeded=1,
        metadata_mappings={"session_ids": {"inst-a": "session-a-1"}},
    ).to_payload()
    current = RunMetadataSnapshot(
        started_at_ns=30,
        ended_at_ns=40,
        agent_name="openclaw",
        workers=2,
        instance_ids=["inst-a", "inst-b"],
        succeeded=1,
        metadata_mappings={"session_ids": {"inst-a": "session-a-2", "inst-b": "session-b"}},
    ).to_payload()

    payload = merge_run_metadata(existing, current)

    assert payload["started_at_ns"] == 10
    assert payload["ended_at_ns"] == 40
    assert payload["workers"] == 2
    assert payload["instance_ids"] == ["inst-a", "inst-b"]
    assert payload["instance_count"] == 2
    assert payload["attempt_count"] == 3
    assert payload["succeeded"] == 2
    assert payload["failed"] == 1
    assert payload["run_count"] == 2
    assert payload["session_ids"] == {"inst-a": "session-a-2", "inst-b": "session-b"}


def test_merge_ignores_negative_timestamps() -> None:
    merged = merge_run_metadata(
        {"started_at_ns": -1, "ended_at_ns": -2, "run_count": 1},
        {"started_at_ns": 10, "ended_at_ns": 20, "run_count": 1},
    )

    assert merged["started_at_ns"] == 10
    assert merged["ended_at_ns"] == 20


def test_merge_ignores_non_mapping_metadata_values() -> None:
    merged = merge_run_metadata(
        {"session_ids": {"inst-a": "session-a"}, "run_count": 1},
        {"session_ids": "corrupt-non-dict", "run_count": 1},
    )

    assert merged["session_ids"] == {"inst-a": "session-a"}


def test_merge_keeps_valid_entries_from_partially_blank_mappings() -> None:
    merged = merge_run_metadata(
        {"session_ids": {"inst-a": "session-a", "inst-b": ""}, "run_count": 1},
        {"run_count": 1},
    )

    assert merged["session_ids"] == {"inst-a": "session-a"}


def test_merge_counts_legacy_runs_and_honors_zero_attempts() -> None:
    merged = merge_run_metadata(
        {"instance_ids": ["old"], "instance_count": 1},
        {"instance_ids": ["new"], "instance_count": 5, "attempt_count": 0, "run_count": 1},
    )

    assert merged["attempt_count"] == 1
    assert merged["run_count"] == 2


def test_snapshot_limits_each_mapping_to_its_own_instances() -> None:
    for key in ("session_ids", "openclaw_profile_dirs", "custom_tags"):
        raw = {"a": "recorded", "b": "unrelated"}
        snapshot = RunMetadataSnapshot(10, 20, "openclaw", 1, ["a"], 1, {key: raw})

        payload = snapshot.to_payload()

        assert payload[key] == {"a": "recorded"}, key
        assert payload["instance_ids"] == ["a"]
        assert raw == {"a": "recorded", "b": "unrelated"}


def test_explicit_empty_batch_cannot_publish_collector_evidence() -> None:
    mappings = {"session_ids": {"a": "s1"}, "artifacts": {"b": "log"}}
    snapshot = RunMetadataSnapshot(10, 20, "openclaw", 1, [], 0, mappings)
    for payload in (
        snapshot.to_payload(),
        merge_run_metadata(None, {"instance_ids": [], **mappings}),
        merge_run_metadata({}, {"instance_ids": [], **mappings}),
    ):
        assert payload["instance_ids"] == []
        assert "session_ids" not in payload
        assert "artifacts" not in payload


def test_standalone_payload_matches_literal_ids_even_in_a_mixed_list() -> None:
    for owner, other in (("a", " a"), ("A", "a"), ("lib+v1", "lib_v1"), ("项目", "項目")):
        ids = [owner, {"id": other}, [other], None, 1, False]
        raw = {owner: "keep", other: "drop", "1": "not an integer ID", "": "empty"}

        payload = merge_run_metadata(None, {"instance_ids": ids, "labels": raw})

        assert payload["labels"] == {owner: "keep"}, owner
        assert payload["instance_ids"] == ids
        assert payload["instance_ids"] is not ids


def test_current_mapping_cannot_replace_an_unattempted_sibling() -> None:
    for key in ("session_ids", "openclaw_profile_dirs", "trace_paths"):
        old = {"instance_ids": ["keep", "retry"], key: {"keep": "original", "retry": "old"}}
        current = {"instance_ids": ["retry"], key: {"retry": "new", "keep": "unrelated"}}

        merged = merge_run_metadata(old, current)

        assert merged[key] == {"keep": "original", "retry": "new"}, key
        assert merged["instance_ids"] == ["keep", "retry"]
        assert merged["attempt_count"] == 3


def test_stale_entries_in_saved_metadata_do_not_join_the_next_batch() -> None:
    for ids in ([], ["old"], ["old", "old", None, {}, []]):
        old = {
            "instance_ids": ids,
            "session_ids": {"old": "prior", "extra": "ghost"},
            "artifacts": {"extra": "stale.log"},
        }
        merged = merge_run_metadata(old, {"instance_ids": ["new"], "session_ids": {"new": "fresh"}})

        expected = {"new": "fresh"}
        if "old" in ids:
            expected["old"] = "prior"
        assert merged["session_ids"] == expected
        assert "artifacts" not in merged


def test_redo_removes_old_evidence_even_when_all_new_entries_are_rejected() -> None:
    old = {
        "instance_ids": ["retry", "keep"],
        "session_ids": {"retry": "old", "keep": "current"},
        "trace_paths": {"retry": "old.log"},
    }
    for invalid in ("", "  ", None, False, {"id": "retry"}):
        fresh = {"retry": invalid, "keep": "wrong", "unlisted": "other"}
        merged = merge_run_metadata(old, {"instance_ids": ["retry"], "session_ids": fresh, "trace_paths": fresh})

        assert merged["session_ids"] == {"keep": "current"}
        assert "trace_paths" not in merged
        assert merged["attempt_count"] == 3


def test_explicit_empty_update_keeps_old_bindings_and_counts() -> None:
    old = {"instance_ids": ["case"], "session_ids": {"case": "initial"}, "attempt_count": 4, "run_count": 2}
    for case in ("case", "new"):
        current = {"instance_ids": [], "session_ids": {case: "spurious"}, "attempt_count": 0}

        merged = merge_run_metadata(old, current)

        assert merged["session_ids"] == {"case": "initial"}
        assert merged["instance_count"] == 1
        assert merged["attempt_count"] == 4
        assert merged["run_count"] == 3


def test_merge_keeps_history_and_inputs_independent_of_mapping_cleanup() -> None:
    prior = {"a": "first", "unused": "stray"}
    latest = {"b": "second", "a": "wrong"}
    old = {"instance_ids": ["a"], "succeeded": 1, "started_at_ns": 10, "session_ids": prior}
    new = {"instance_ids": ["b"], "failed": 1, "ended_at_ns": 40, "session_ids": latest}

    merged = merge_run_metadata(old, new)

    assert merged["session_ids"] == {"a": "first", "b": "second"}
    assert (merged["started_at_ns"], merged["ended_at_ns"]) == (10, 40)
    assert (merged["succeeded"], merged["failed"], merged["attempt_count"]) == (1, 1, 2)
    merged["session_ids"].clear()
    assert prior == {"a": "first", "unused": "stray"}
    assert latest == {"b": "second", "a": "wrong"}


def test_legacy_owners_survive_subsequent_merges_without_an_explicit_list() -> None:
    for key in ("session_ids", "custom_tags"):
        legacy = {
            key: {"a": "first", "b": "second", "ghost": " "},
            "trace_paths": {"a": "first.log", "c": "third.log"},
            "workers": {"invalid": "core field"},
        }

        first = merge_run_metadata(legacy, {"instance_ids": ["new"]})
        second = merge_run_metadata(first, {"instance_ids": ["later"]})

        assert first["instance_ids"] == ["a", "b", "c", "new"]
        assert second["instance_ids"] == ["a", "b", "c", "new", "later"]
        assert second[key] == {"a": "first", "b": "second"}
        assert second["trace_paths"] == {"a": "first.log", "c": "third.log"}
        assert second["instance_count"] == 5


def test_legacy_partial_update_does_not_imply_a_redo() -> None:
    for key in ("session_ids", "custom_tags"):
        old = {"instance_ids": ["a"], key: {"a": "prior"}, "trace_paths": {"a": "retain.log"}}
        partial = {key: {"a": "changed", "b": "additional"}, "attempt_count": 0}

        merged = merge_run_metadata(old, partial)

        assert merged["instance_ids"] == ["a", "b"]
        assert merged[key] == {"a": "changed", "b": "additional"}
        assert merged["trace_paths"] == {"a": "retain.log"}
        assert merged["attempt_count"] == 1


def test_merging_raw_and_previously_sanitized_inputs_agrees() -> None:
    for ids in (["new"], ["old"], []):
        old = {"instance_ids": ["old"], "session_ids": {"old": "saved", "other": "obsolete"}}
        new = {"instance_ids": ids, "session_ids": {"new": "current", "other": "wrong"}}

        direct = merge_run_metadata(old, new)
        staged = merge_run_metadata(merge_run_metadata(None, old), merge_run_metadata(None, new))

        assert direct == staged
        assert set(direct.get("session_ids", {})) <= set(direct["instance_ids"])
