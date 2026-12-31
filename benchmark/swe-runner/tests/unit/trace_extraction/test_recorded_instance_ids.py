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

"""Check identity across OpenClaw recording, analysis, and CSV export."""

import csv
import json
from pathlib import Path

import pytest

from swe_runner.agents.openclaw.identifiers import build_openclaw_agent_id
from swe_runner.trace_extraction import TraceCollectionPlan, analyze_trace_files, write_trace_analysis_csvs


@pytest.mark.parametrize("scan", [False, True])
def test_recorded_instances_sharing_a_directory_keep_their_own_metrics(tmp_path: Path, scan: bool) -> None:
    cases = {"lib+v1": ("first", 11), "lib_v1": ("second", 31), "项目甲": ("third", 4), "项目乙": ("fourth", 8)}
    metadata = tmp_path / "run_metadata.json"
    sessions = {name: sid for name, (sid, _) in cases.items()}
    metadata.write_text(json.dumps({"started_at_ns": 1, "ended_at_ns": 2, "session_ids": sessions}), encoding="utf-8")
    for name, (sid, tokens) in cases.items():
        folder = tmp_path / "openclaw-profiles" / name / "agents" / build_openclaw_agent_id(name) / "sessions"
        folder.mkdir(parents=True)
        records = [
            {"type": "session", "id": sid},
            {"role": "user", "content": "Fix the test."},
            {"role": "assistant", "usage": {"input": tokens, "output": 3}},
        ]
        (folder / "session.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")

    root = tmp_path / "traces"
    files = TraceCollectionPlan.resolve(run_metadata_path=metadata).collect(root)
    assert files is not None and len(files) == 4
    assert {path.parent.name for path in files} == {"lib_v1", "___"}
    selected = None if scan else files
    traces, summary = analyze_trace_files(root, trace_files=selected, include_metrics=True)
    assert {row["instance_id"]: row["task_id"] for row in traces} == sessions
    assert {row["instance_id"]: (row["execution_count"], row["avg_input_tokens"]) for row in summary} == {
        name: (1, f"{tokens:.2f}") for name, (_, tokens) in cases.items()
    }

    details, summary_csv = write_trace_analysis_csvs(root, tmp_path / "out", trace_files=selected)
    with summary_csv.open(encoding="utf-8", newline="") as stream:
        assert [row[0] for row in list(csv.reader(stream))[1:]] == sorted(cases)
    exported = {}
    for path in details.glob("*.csv"):
        with path.open(encoding="utf-8", newline="") as stream:
            (row,) = list(csv.reader(stream))[1:]
        exported[path.name] = row[0]
    assert exported["lib_v1.csv"] == "lib_v1"
    assert set(exported.values()) == set(cases)


@pytest.mark.parametrize(
    ("folder", "data"),
    [
        ("legacy_id", {"issue_id": "legacy+id"}),
        ("other_id", {"source": "custom", "issue_id": "other+id"}),
        ("renamed", {"source": "openclaw-jsonl", "issue_id": "original"}),
        ("untagged", {"source": "openclaw-jsonl"}),
        ("bad", {"source": "openclaw-jsonl", "issue_id": ["bad"]}),
        ("___", {"source": "openclaw-jsonl", "issue_id": "   "}),
        ("a_b", {"source": "openclaw-jsonl", "issue_id": "a\nb"}),
        ("__unknown__", {"source": "openclaw-jsonl", "issue_id": ".."}),
    ],
)
def test_other_traces_still_use_the_directory(tmp_path: Path, folder: str, data: dict[str, object]) -> None:
    directory = tmp_path / folder
    directory.mkdir()
    (directory / "trace1.json").write_text(json.dumps(data), encoding="utf-8")
    traces, summary = analyze_trace_files(tmp_path)
    assert traces[0]["instance_id"] == summary[0]["instance_id"] == folder


def test_case_variant_issue_id_matches_the_same_directory(tmp_path: Path) -> None:
    """A case-insensitive directory can hold case variants of one sanitized id."""
    from swe_runner.trace_extraction.analysis import _trace_instance_id

    directory = tmp_path / "Project__case-123"
    directory.mkdir()
    alias = tmp_path / "project__case-123"
    if not alias.exists():
        try:
            alias.symlink_to(directory, target_is_directory=True)
        except OSError:
            pytest.skip("requires a case-insensitive filesystem or symlink support")
    trace = {"source": "openclaw-jsonl", "issue_id": "project__case-123"}
    assert _trace_instance_id(directory.name, trace, directory) == "project__case-123"


def test_case_only_rename_still_uses_directory_on_case_sensitive_fs(tmp_path: Path) -> None:
    from swe_runner.trace_extraction.analysis import _trace_instance_id

    directory = tmp_path / "Project__case-123"
    directory.mkdir()
    if (tmp_path / "project__case-123").exists():
        pytest.skip("case-only rename is not distinguishable on this filesystem")
    trace = {"source": "openclaw-jsonl", "issue_id": "project__case-123"}
    assert _trace_instance_id(directory.name, trace, directory) == directory.name


@pytest.mark.parametrize("scan", [False, True])
def test_long_recorded_ids_round_trip(tmp_path: Path, scan: bool) -> None:
    prefix = "project__" + "a" * 280
    ids = {prefix + "-1": "a", prefix + "-2": "b", "b" * 255: "c"}
    metadata = tmp_path / "run_metadata.json"
    metadata.write_text(json.dumps({"started_at_ns": 1, "ended_at_ns": 2, "session_ids": ids}), encoding="utf-8")
    folder = tmp_path / "openclaw-profiles/case/agents/test/sessions"
    folder.mkdir(parents=True)
    for sid in ids.values():
        rows = [{"type": "session", "id": sid}, {"role": "assistant", "usage": {"input": 1}}]
        (folder / f"{sid}.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")

    root = tmp_path / "traces"
    files = TraceCollectionPlan.resolve(run_metadata_path=metadata).collect(root)
    assert files and len(files) == len(ids)
    assert len({path.parent for path in files}) == len(ids)
    assert all(len(path.parent.name.encode()) <= 255 for path in files)
    assert (root / ("b" * 255)).is_dir()

    selected = None if scan else files
    traces, _ = analyze_trace_files(root, trace_files=selected)
    assert {row["instance_id"]: row["task_id"] for row in traces} == ids
    details, summary = write_trace_analysis_csvs(root, tmp_path / "out", trace_files=selected)
    assert len(list(details.glob("*.csv"))) == len(ids)
    with summary.open(encoding="utf-8", newline="") as stream:
        assert [row[0] for row in list(csv.reader(stream))[1:]] == sorted(ids)
