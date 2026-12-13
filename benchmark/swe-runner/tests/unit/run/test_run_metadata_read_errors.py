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

"""Metadata reads must not silently discard earlier run evidence."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.run.io.output_store import RunOutputStore
from swe_runner.run.io.run_metadata import RunMetadataSnapshot


def _snapshot(case: str, session: str) -> RunMetadataSnapshot:
    return RunMetadataSnapshot(
        started_at_ns=100,
        ended_at_ns=200,
        agent_name="openclaw",
        workers=1,
        instance_ids=[case],
        succeeded=1,
        metadata_mappings={"session_ids": {case: session}},
    )


def test_read_error_preserves_metadata_and_retry_merges(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    store.write_run_metadata(_snapshot("old", "old-session"))
    original = store.run_metadata_path.read_bytes()
    read_text = Path.read_text

    def fail_metadata_read(path: Path, *args, **kwargs):
        if path == store.run_metadata_path:
            raise PermissionError("temporary read failure")
        return read_text(path, *args, **kwargs)

    with (
        patch.object(Path, "read_text", fail_metadata_read),
        pytest.raises(PermissionError, match="temporary read failure"),
    ):
        store.write_run_metadata(_snapshot("new", "new-session"))

    assert store.run_metadata_path.read_bytes() == original
    store.write_run_metadata(_snapshot("new", "new-session"))
    merged = json.loads(store.run_metadata_path.read_text(encoding="utf-8"))
    assert merged["run_count"] == 2
    assert merged["session_ids"] == {"old": "old-session", "new": "new-session"}


def test_false_existence_probe_does_not_hide_read_error(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    store.write_run_metadata(_snapshot("old", "old-session"))
    original = store.run_metadata_path.read_bytes()
    with (
        patch.object(Path, "exists", return_value=False),
        patch.object(Path, "read_text", side_effect=PermissionError("cannot read metadata")),
        pytest.raises(PermissionError, match="cannot read metadata"),
    ):
        store.write_run_metadata(_snapshot("new", "new-session"))
    assert store.run_metadata_path.read_bytes() == original


def test_first_metadata_write_still_succeeds(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    store.write_run_metadata(_snapshot("new", "new-session"))
    payload = json.loads(store.run_metadata_path.read_text(encoding="utf-8"))
    assert payload["run_count"] == 1
    assert payload["session_ids"] == {"new": "new-session"}
