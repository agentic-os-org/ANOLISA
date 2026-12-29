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

"""Regression tests protecting reserved core keys and mapping hygiene in run metadata."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from swe_runner.agents import metadata as metadata_module
from swe_runner.agents.metadata import CollectedMetadata
from swe_runner.common.models import AgentResult, InstanceResult, Prediction, SWEInstance
from swe_runner.run.io.output_store import RunOutputStore, RunResumeError
from swe_runner.run.io.report import RunReport
from swe_runner.run.io.run_metadata import (
    RUN_METADATA_CORE_KEYS,
    RunMetadataSnapshot,
    merge_run_metadata,
)

STARTED_1 = 1_700_000_000_000_000_000
ENDED_1 = 1_700_000_100_000_000_000
STARTED_2 = 1_700_000_200_000_000_000
ENDED_2 = 1_700_000_300_000_000_000


def _instance(instance_id: str = "inst-1") -> SWEInstance:
    return SWEInstance(
        instance_id=instance_id,
        repo="example/repo",
        version="1.0",
        base_commit="abc123",
        problem_statement="Fix it",
        patch="",
        test_patch="",
    )


def _result(
    instance_id: str = "inst-1",
    *,
    success: bool = True,
    session_id: str | None = "sess-1",
    tag: str | None = "tag-1",
) -> InstanceResult:
    metadata: dict[str, str] = {}
    if session_id is not None:
        metadata["session_id"] = session_id
    if tag is not None:
        metadata["custom_tag"] = tag
    prediction = Prediction(instance_id=instance_id, model_name_or_path="cosh", model_patch="diff") if success else None
    return InstanceResult(
        instance=_instance(instance_id),
        prediction=prediction,
        agent_result=AgentResult(
            raw_output="ok" if success else "fail",
            patch="diff" if success else None,
            success=success,
            error=None if success else "failed",
            duration_seconds=1.5,
            metadata=metadata,
        ),
        success=success,
    )


def _install_colliding_collector(monkeypatch: pytest.MonkeyPatch) -> None:
    def collector(metadata: Mapping[str, object]) -> CollectedMetadata:
        mappings = {key: f"hijacked-{key}" for key in sorted(RUN_METADATA_CORE_KEYS)}
        tag = metadata.get("custom_tag")
        if isinstance(tag, str) and tag:
            mappings["custom_tags"] = tag
        return CollectedMetadata(run_metadata_mappings=mappings)

    monkeypatch.setattr(metadata_module, "iter_metadata_collectors", lambda: (collector,))
    monkeypatch.setattr(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [])


def test_collector_core_keys_do_not_overwrite_run_metadata_on_first_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert len(RUN_METADATA_CORE_KEYS) == 13
    _install_colliding_collector(monkeypatch)

    report = RunReport.from_results([_result("inst-1")], started_at_ns=STARTED_1, ended_at_ns=ENDED_1)
    store = RunOutputStore(tmp_path)

    with caplog.at_level(logging.WARNING, logger="swe_runner.run.io.run_metadata"):
        path = store.write_run_metadata(
            RunMetadataSnapshot(
                started_at_ns=report.started_at_ns,
                ended_at_ns=report.ended_at_ns,
                agent_name="cosh",
                workers=2,
                instance_ids=report.instance_ids,
                succeeded=report.succeeded,
                metadata_mappings=report.metadata_mappings,
            )
        )

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved == {
        "started_at_ns": STARTED_1,
        "ended_at_ns": ENDED_1,
        "started_at": "2023-11-14T22:13:20+00:00",
        "ended_at": "2023-11-14T22:15:00+00:00",
        "agent_name": "cosh",
        "workers": 2,
        "instance_ids": ["inst-1"],
        "instance_count": 1,
        "attempt_count": 1,
        "succeeded": 1,
        "failed": 0,
        "run_count": 1,
        "session_ids": {"inst-1": "sess-1"},
        "custom_tags": {"inst-1": "tag-1"},
    }
    assert "agent_names" not in saved

    warning_messages = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    for reserved_key in RUN_METADATA_CORE_KEYS:
        assert f"RUN_METADATA_RESERVED_KEY_IGNORED key={reserved_key}" in warning_messages


def test_two_run_merge_and_redo_survive_collector_core_key_collisions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_colliding_collector(monkeypatch)
    store = RunOutputStore(tmp_path)

    report_1 = RunReport.from_results(
        [
            _result("inst-1", success=True, session_id="sess-1", tag="tag-1"),
            _result("inst-2", success=True, session_id="sess-2", tag="tag-2"),
        ],
        started_at_ns=STARTED_1,
        ended_at_ns=ENDED_1,
    )
    store.write_run_metadata(
        RunMetadataSnapshot(
            started_at_ns=report_1.started_at_ns,
            ended_at_ns=report_1.ended_at_ns,
            agent_name="cosh",
            workers=2,
            instance_ids=report_1.instance_ids,
            succeeded=report_1.succeeded,
            metadata_mappings=report_1.metadata_mappings,
        )
    )

    # Run 2 redoes inst-1 with a new session, redoes inst-2 without a session, and adds inst-3.
    report_2 = RunReport.from_results(
        [
            _result("inst-1", success=True, session_id="sess-1-redo", tag="tag-1-redo"),
            _result("inst-2", success=False, session_id=None, tag="tag-2-redo"),
            _result("inst-3", success=True, session_id="sess-3", tag="tag-3"),
        ],
        started_at_ns=STARTED_2,
        ended_at_ns=ENDED_2,
    )
    path = store.write_run_metadata(
        RunMetadataSnapshot(
            started_at_ns=report_2.started_at_ns,
            ended_at_ns=report_2.ended_at_ns,
            agent_name="cosh",
            workers=4,
            instance_ids=report_2.instance_ids,
            succeeded=report_2.succeeded,
            metadata_mappings=report_2.metadata_mappings,
        )
    )

    merged = json.loads(path.read_text(encoding="utf-8"))
    assert merged["started_at_ns"] == STARTED_1
    assert merged["ended_at_ns"] == ENDED_2
    assert merged["started_at"] == "2023-11-14T22:13:20+00:00"
    assert merged["ended_at"] == "2023-11-14T22:18:20+00:00"
    assert merged["agent_name"] == "cosh"
    assert merged["agent_names"] == ["cosh"]
    assert merged["workers"] == 4
    assert merged["instance_ids"] == ["inst-1", "inst-2", "inst-3"]
    assert merged["instance_count"] == 3
    assert merged["attempt_count"] == 5
    assert merged["succeeded"] == 4
    assert merged["failed"] == 1
    assert merged["run_count"] == 2
    assert merged["session_ids"] == {"inst-1": "sess-1-redo", "inst-3": "sess-3"}
    assert merged["custom_tags"] == {
        "inst-1": "tag-1-redo",
        "inst-2": "tag-2-redo",
        "inst-3": "tag-3",
    }


def test_check_resume_still_rejects_foreign_agent_when_collector_emits_agent_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def collector(metadata: Mapping[str, object]) -> CollectedMetadata:
        del metadata
        return CollectedMetadata(
            run_metadata_mappings={
                "agent_name": "spoofed-agent",
                "agent_names": "spoofed-history",
                "custom_tags": "kept",
            }
        )

    monkeypatch.setattr(metadata_module, "iter_metadata_collectors", lambda: (collector,))
    monkeypatch.setattr(metadata_module, "_LEGACY_REGISTERED_COLLECTORS", [])

    report = RunReport.from_results([_result("inst-1")], started_at_ns=STARTED_1, ended_at_ns=ENDED_1)
    store = RunOutputStore(tmp_path)
    store.write_run_metadata(
        RunMetadataSnapshot(
            started_at_ns=report.started_at_ns,
            ended_at_ns=report.ended_at_ns,
            agent_name="cosh",
            workers=1,
            instance_ids=report.instance_ids,
            succeeded=report.succeeded,
            metadata_mappings=report.metadata_mappings,
        )
    )

    assert store.check_resume("cosh") == set()
    with pytest.raises(RunResumeError, match="run_metadata.json records agent 'cosh'"):
        store.check_resume("other-agent")


def test_snapshot_to_payload_sanitizes_mappings_and_does_not_alias_caller_inputs() -> None:
    instance_ids = ["inst-1", "inst-2"]
    custom_map: dict[Any, Any] = {
        "inst-1": "ok",
        "inst-2": "",
        "inst-3": "   ",
        "": "blank-key",
        "   ": "space-key",
        "inst-4": None,
        "inst-5": 42,
        7: "int-key",
    }
    metadata_mappings: dict[Any, Any] = {
        "custom": custom_map,
        "empty_after_sanitize": {"inst-1": "", "inst-2": "   ", "inst-3": None},
        "non_dict": "corrupt",
        "": {"inst-1": "blank-top-key"},
        "   ": {"inst-1": "space-top-key"},
    }
    snapshot = RunMetadataSnapshot(
        started_at_ns=STARTED_1,
        ended_at_ns=ENDED_1,
        agent_name="cosh",
        workers=2,
        instance_ids=instance_ids,
        succeeded=2,
        metadata_mappings=metadata_mappings,
    )

    payload = snapshot.to_payload()

    assert payload["instance_ids"] == ["inst-1", "inst-2"]
    assert payload["custom"] == {"inst-1": "ok"}
    assert "empty_after_sanitize" not in payload
    assert "non_dict" not in payload
    assert "" not in payload
    assert "   " not in payload

    assert payload["instance_ids"] is not instance_ids
    assert payload["custom"] is not custom_map

    payload["instance_ids"].append("mutated-in-payload")
    payload["custom"]["inst-1"] = "mutated-in-payload"
    assert instance_ids == ["inst-1", "inst-2"]
    assert custom_map["inst-1"] == "ok"

    fresh_payload = snapshot.to_payload()
    instance_ids.append("mutated-in-caller")
    custom_map["inst-1"] = "mutated-in-caller"
    assert fresh_payload["instance_ids"] == ["inst-1", "inst-2"]
    assert fresh_payload["custom"] == {"inst-1": "ok"}


def test_snapshot_to_payload_logs_warning_for_each_reserved_core_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    colliding: dict[str, dict[str, str]] = {key: {"inst-1": f"bad-{key}"} for key in sorted(RUN_METADATA_CORE_KEYS)}
    colliding["workers"] = {}
    colliding["valid_map"] = {"inst-1": "kept"}

    snapshot = RunMetadataSnapshot(
        started_at_ns=STARTED_1,
        ended_at_ns=ENDED_1,
        agent_name="cosh",
        workers=3,
        instance_ids=["inst-1"],
        succeeded=1,
        metadata_mappings=colliding,
    )

    with caplog.at_level(logging.WARNING, logger="swe_runner.run.io.run_metadata"):
        payload = snapshot.to_payload()

    assert payload["workers"] == 3
    assert payload["agent_name"] == "cosh"
    assert "agent_names" not in payload
    assert payload["valid_map"] == {"inst-1": "kept"}

    warning_messages = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    for reserved_key in RUN_METADATA_CORE_KEYS:
        assert f"RUN_METADATA_RESERVED_KEY_IGNORED key={reserved_key}" in warning_messages


def test_merge_run_metadata_without_existing_sanitizes_mappings_and_copies_collections() -> None:
    raw_instance_ids = ["inst-1"]
    raw_agent_names = ["cosh"]
    raw_session_ids: dict[Any, Any] = {
        "inst-1": "sess-1",
        "inst-2": "",
        "inst-3": "   ",
        "inst-4": None,
        "": "drop",
    }
    raw_payload: dict[str, Any] = {
        "started_at_ns": STARTED_1,
        "ended_at_ns": ENDED_1,
        "agent_name": "cosh",
        "agent_names": raw_agent_names,
        "instance_ids": raw_instance_ids,
        "run_count": 1,
        "session_ids": raw_session_ids,
        "empty_map": {"inst-1": "", "inst-2": "   "},
        "bad_map": "not-a-dict",
        "": {"inst-1": "drop"},
    }

    merged = merge_run_metadata(None, raw_payload)

    assert merged["started_at_ns"] == STARTED_1
    assert merged["ended_at_ns"] == ENDED_1
    assert merged["instance_ids"] == ["inst-1"]
    assert merged["agent_names"] == ["cosh"]
    assert merged["session_ids"] == {"inst-1": "sess-1"}
    assert "empty_map" not in merged
    assert "bad_map" not in merged
    assert "" not in merged

    assert merged["instance_ids"] is not raw_instance_ids
    assert merged["agent_names"] is not raw_agent_names
    assert merged["session_ids"] is not raw_session_ids

    merged["instance_ids"].append("mutated")
    merged["agent_names"].append("mutated")
    merged["session_ids"]["inst-1"] = "mutated"
    assert raw_instance_ids == ["inst-1"]
    assert raw_agent_names == ["cosh"]
    assert raw_session_ids["inst-1"] == "sess-1"


def test_merge_run_metadata_retains_current_agent_history() -> None:
    current = merge_run_metadata({"agent_name": "agent-b"}, {"agent_name": "agent-c"})

    merged = merge_run_metadata({"agent_name": "agent-a"}, current)

    assert merged["agent_names"] == ["agent-a", "agent-b", "agent-c"]


def test_merge_run_metadata_keeps_agent_history_without_current_agent_name() -> None:
    merged = merge_run_metadata(
        {"agent_name": "agent-b", "agent_names": ["agent-a", "agent-b"]},
        {"agent_names": ["agent-c", "agent-a", None, "", "agent-d"]},
    )

    assert merged["agent_names"] == ["agent-a", "agent-b", "agent-c", "agent-d"]
    assert merged["agent_name"] is None


def test_merge_run_metadata_preserves_agent_order_when_an_earlier_agent_returns() -> None:
    first_run = {"agent_name": "agent-a"}
    second_run = {"agent_name": "agent-b"}
    third_run = {"agent_name": "agent-a"}

    sequential = merge_run_metadata(merge_run_metadata(first_run, second_run), third_run)
    grouped = merge_run_metadata(first_run, merge_run_metadata(second_run, third_run))

    assert grouped["agent_names"] == sequential["agent_names"] == ["agent-a", "agent-b"]
    assert grouped["agent_name"] == sequential["agent_name"] == "agent-a"


def test_merge_run_metadata_includes_latest_agent_names_with_partial_histories() -> None:
    merged = merge_run_metadata(
        {"agent_name": "agent-b", "agent_names": ["agent-a"]},
        {"agent_name": "agent-d", "agent_names": ["agent-c"]},
    )

    assert merged["agent_names"] == ["agent-a", "agent-b", "agent-c", "agent-d"]
    assert merged["agent_name"] == "agent-d"


def test_metadata_mapping_sanitization_preserves_literal_spaces() -> None:
    profile_path = "/tmp/my profiles/case 1"
    snapshot = RunMetadataSnapshot(
        started_at_ns=STARTED_1,
        ended_at_ns=ENDED_1,
        agent_name="openclaw",
        workers=1,
        instance_ids=["inst-1"],
        succeeded=1,
        metadata_mappings={
            "openclaw_profile_dirs": {"inst-1": profile_path, "inst-2": "   "},
        },
    )

    payload = snapshot.to_payload()
    assert payload["openclaw_profile_dirs"] == {"inst-1": profile_path}

    merged = merge_run_metadata(payload, {"started_at_ns": STARTED_2, "ended_at_ns": ENDED_2, "run_count": 1})
    assert merged["openclaw_profile_dirs"] == {"inst-1": profile_path}
