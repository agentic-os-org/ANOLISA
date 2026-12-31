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

"""The next trace export must use the artifacts of the latest attempted case."""

import hashlib
import json
from pathlib import Path

import pytest

from swe_runner.run.io.output_store import RunOutputStore, load_run_metadata
from swe_runner.run.io.run_metadata import RunMetadataSnapshot
from swe_runner.trace_extraction import ExtractionError, TraceCollectionPlan


def write_session(profile: Path, case: str, session: str, *, tokens: int = 5) -> None:
    path = profile / "agents" / case / "sessions" / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"message": {"role": "assistant", "content": "recorded", "usage": {"input": tokens}}}) + "\n",
        encoding="utf-8",
    )


def persist(store, cases, succeeded, mappings, start):
    return store.write_run_metadata(
        RunMetadataSnapshot(
            started_at_ns=start,
            ended_at_ns=start + 5,
            agent_name="openclaw",
            workers=1,
            instance_ids=cases,
            succeeded=succeeded,
            metadata_mappings=mappings,
        )
    )


def test_failed_redo_cannot_export_the_previous_attempt_as_current(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path / "run")
    profiles = tmp_path / "profiles"
    write_session(profiles / "a", "a", "old-a")
    write_session(profiles / "b", "b", "valid-b")
    initial = {
        "session_ids": {"a": "old-a", "b": "valid-b"},
        "openclaw_profile_dirs": {"a": str(profiles / "a"), "b": str(profiles / "b")},
        "trace_paths": {"a": "a-old.log", "b": "b.log"},
    }
    persist(store, ["a", "b"], 2, initial, 10)
    # Setup fails before the adapter has a session ID or profile to publish.
    path = persist(store, ["a"], 0, {}, 30)
    plan = TraceCollectionPlan.resolve(run_metadata_path=path)
    recorded = plan.collect(tmp_path / "analysis")
    assert recorded is not None
    assert [json.loads(file.read_bytes())["session_id"] for file in recorded] == ["valid-b"]

    merged = load_run_metadata(path)
    assert merged["trace_paths"] == {"b": "b.log"}
    assert merged["attempt_count"] == 3
    assert (merged["instance_count"], merged["succeeded"], merged["failed"]) == (2, 2, 1)

    write_session(profiles / "a", "a", "new-a")
    persist(store, ["a"], 1, {"session_ids": {"a": "new-a"}, "openclaw_profile_dirs": {"a": str(profiles / "a")}}, 50)
    repaired = TraceCollectionPlan.resolve(run_metadata_path=path).collect(tmp_path / "retry")
    assert repaired is not None
    assert {json.loads(file.read_bytes())["session_id"] for file in repaired} == {"new-a", "valid-b"}
    assert load_run_metadata(path)["trace_paths"] == {"b": "b.log"}


def test_redo_that_loses_the_only_session_uses_existing_missing_evidence_error(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path / "run")
    persist(store, ["a"], 1, {"session_ids": {"a": "old-a"}}, 10)
    path = persist(store, ["a"], 0, {"logs": {"a": "new-failure.log"}}, 30)
    with pytest.raises(ExtractionError, match="requires session_ids"):
        TraceCollectionPlan.resolve(run_metadata_path=path)
    merged = load_run_metadata(path)
    assert merged["logs"] == {"a": "new-failure.log"}
    assert merged["run_count"] == 2


def test_partial_redo_mapping_uses_the_run_local_profile_for_the_new_session(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path / "run")
    archived = tmp_path / "previous-location"
    other = tmp_path / "retained-location"
    write_session(archived, "case-a", "before")
    write_session(other, "case-b", "untouched")
    persist(
        store,
        ["case-a", "case-b"],
        2,
        {
            "session_ids": {"case-a": "before", "case-b": "untouched"},
            "openclaw_profile_dirs": {"case-a": str(archived), "case-b": str(other)},
        },
        10,
    )
    write_session(store.output_dir / "openclaw-profiles/case-a", "case-a", "after")
    path = persist(store, ["case-a"], 1, {"session_ids": {"case-a": "after"}}, 30)

    collected = TraceCollectionPlan.resolve(run_metadata_path=path).collect(tmp_path / "collected")
    assert collected is not None
    assert {json.loads(file.read_bytes())["session_id"] for file in collected} == {"after", "untouched"}
    assert load_run_metadata(path)["openclaw_profile_dirs"] == {"case-b": str(other)}


@pytest.mark.parametrize("suffix", ["", "-2"], ids=["digest", "retry"])
def test_partial_redo_recovers_the_profile_owned_by_the_bound_case(tmp_path: Path, suffix: str) -> None:
    store = RunOutputStore(tmp_path / "run")
    root = store.output_dir / "openclaw-profiles"
    first, second = "org-repo", "org/repo"
    digest = hashlib.sha256(second.encode()).hexdigest()[:12]
    sibling = root / first
    allocated = root / f"{first}--{digest}{suffix}"
    write_session(sibling, "agent", "retained", tokens=10)
    write_session(allocated, "agent", "old")
    for profile, owner in ((sibling, first), (allocated, second)):
        (profile / ".swe-runner-instance-id").write_text(owner, encoding="utf-8")
    persist(
        store,
        [first, second],
        2,
        {
            "session_ids": {first: "retained", second: "old"},
            "openclaw_profile_dirs": {first: str(sibling), second: str(allocated)},
        },
        10,
    )
    write_session(allocated, "agent", "new", tokens=100)
    path = persist(store, [second], 1, {"session_ids": {second: "new"}}, 30)
    assert load_run_metadata(path)["openclaw_profile_dirs"] == {first: str(sibling)}

    collected = TraceCollectionPlan.resolve(run_metadata_path=path).collect(tmp_path / "analysis")
    assert collected is not None
    rows = [json.loads(file.read_bytes()) for file in collected]
    assert sorted((r["session_id"], r["issue_id"], r["total_input_tokens"]) for r in rows) == [
        ("new", second, 100),
        ("retained", first, 10),
    ]


def test_partial_redo_skips_a_plain_profile_marked_for_another_case(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path / "run")
    sibling = tmp_path / "retained"
    foreign = store.output_dir / "openclaw-profiles/org-repo"
    write_session(sibling, "agent", "kept")
    write_session(foreign, "agent", "reused")
    (foreign / ".swe-runner-instance-id").write_text("org-repo", encoding="utf-8")
    path = persist(
        store,
        ["other", "org/repo"],
        2,
        {"session_ids": {"other": "kept", "org/repo": "reused"}, "openclaw_profile_dirs": {"other": str(sibling)}},
        10,
    )
    collected = TraceCollectionPlan.resolve(run_metadata_path=path).collect(tmp_path / "analysis")
    assert collected is not None
    assert [json.loads(file.read_bytes())["session_id"] for file in collected] == ["kept"]
