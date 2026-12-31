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

"""Profile discovery must visit each selected directory exactly once."""

import json
import os
import shutil
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.trace_extraction import recording
from swe_runner.trace_extraction.helpers import ExtractionError
from swe_runner.trace_extraction.openclaw_jsonl import iter_openclaw_jsonl_traces


def _jsonl_profile(root: Path, name: str) -> Path:
    profile = root / name
    session = profile / "agents" / name / "sessions" / "session.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text(
        json.dumps({"type": "session", "id": name})
        + "\n"
        + json.dumps(
            {
                "type": "message",
                "timestamp_ns": 1,
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "done"}],
                    "usage": {"input": 10, "output": 2},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return profile


def _sqlite_profile(root: Path, name: str) -> Path:
    profile = root / name
    store = profile / "agents" / name / "agent" / "openclaw-agent.sqlite"
    store.parent.mkdir(parents=True)
    # Discovery tests identify the unsupported store without opening its schema.
    store.touch()
    return profile


@pytest.mark.parametrize("explicit_profiles", [False, True])
def test_profile_aliases_do_not_repeat_traces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit_profiles: bool
) -> None:
    root = tmp_path / "profiles"
    first = _jsonl_profile(root, "case-a")
    # A distinct profile with the same session ID and filename still counts.
    second = shutil.copytree(first, root / "second")
    directories = None
    if explicit_profiles:
        monkeypatch.chdir(tmp_path)
        directories = [first, first.relative_to(tmp_path), second]
    else:
        try:
            (root / "current").symlink_to(first, target_is_directory=True)
        except OSError as error:
            pytest.skip(f"directory symlinks unavailable: {error}")

    traces = iter_openclaw_jsonl_traces(profiles_root=root, profile_dirs=directories, start_ns=0, end_ns=2)

    session = Path("agents/case-a/sessions/session.jsonl")
    assert sorted(Path(trace["session_file"]).resolve() for trace in traces) == [
        (first / session).resolve(),
        (second / session).resolve(),
    ]


def test_case_variant_profile_paths_follow_the_filesystem(tmp_path: Path) -> None:
    first = _jsonl_profile(tmp_path, "case-a")
    variant = tmp_path / "CASE-A"
    if not variant.exists():
        shutil.copytree(first, variant)

    traces = iter_openclaw_jsonl_traces(
        profiles_root=None, profile_dirs=[variant, first], start_ns=0, end_ns=2
    )

    profiles = [Path(trace["session_file"]).parents[3] for trace in traces]
    if first.samefile(variant):
        assert profiles == [variant]
    else:
        assert sorted(profiles) == sorted([first, variant])


@pytest.mark.parametrize("shared_directory", [True, False])
def test_shared_transcript_does_not_determine_profile_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_directory: bool
) -> None:
    first = _jsonl_profile(tmp_path, "case-a")
    second = tmp_path / "second"
    try:
        shutil.copytree(first, second, copy_function=os.link)
    except OSError as error:
        pytest.skip(f"hardlinks unavailable: {error}")
    if shared_directory:
        # Model a second mount of the directory without mounting a filesystem.
        original_stat = Path.stat

        def mounted_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            return original_stat(first if path == second else path, follow_symlinks=follow_symlinks)

        monkeypatch.setattr(Path, "stat", mounted_stat)

    traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2)

    assert [Path(trace["session_file"]).parents[3] for trace in traces] == (
        [first] if shared_directory else [first, second]
    )


def test_missing_inode_keeps_distinct_profile_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _jsonl_profile(tmp_path, "case-a")
    second = _jsonl_profile(tmp_path, "case-b")
    original_stat = Path.stat

    def without_inode(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        info = original_stat(path, follow_symlinks=follow_symlinks)
        if path in (first, second):
            fields = list(info)
            fields[stat.ST_INO] = 0
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(Path, "stat", without_inode)
    traces = iter_openclaw_jsonl_traces(
        profiles_root=None, profile_dirs=[first, first, second], start_ns=0, end_ns=2
    )

    assert sorted(trace["session_id"] for trace in traces) == ["case-a", "case-b"]


@pytest.mark.parametrize("sqlite_first", [False, True])
@pytest.mark.parametrize("explicit_profiles", [False, True])
def test_mixed_profiles_raise_before_returning_partial_traces(
    tmp_path: Path, sqlite_first: bool, explicit_profiles: bool
) -> None:
    jsonl = _jsonl_profile(tmp_path, "z-jsonl" if sqlite_first else "a-jsonl")
    sqlite = _sqlite_profile(tmp_path, "a-sqlite" if sqlite_first else "z-sqlite")
    selection = {"profiles_root": tmp_path}
    if explicit_profiles:
        selection = {"profiles_root": None, "profile_dirs": [jsonl, sqlite]}

    with pytest.raises(ExtractionError, match="has no session JSONL") as error:
        iter_openclaw_jsonl_traces(start_ns=0, end_ns=2, **selection)
    assert str(sqlite) in str(error.value)


def test_jsonl_profiles_and_empty_profiles_keep_complete_exports(tmp_path: Path) -> None:
    _jsonl_profile(tmp_path, "case-b")
    _jsonl_profile(tmp_path, "case-a")
    (tmp_path / "empty-profile").mkdir()

    traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2)

    assert {trace["session_id"] for trace in traces} == {"case-a", "case-b"}
    assert sum(trace["total_input_tokens"] for trace in traces) == 20


def test_jsonl_remains_readable_when_its_profile_also_contains_sqlite(tmp_path: Path) -> None:
    _jsonl_profile(tmp_path, "case-a")
    _sqlite_profile(tmp_path, "case-a")

    traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2)

    assert [trace["session_id"] for trace in traces] == ["case-a"]


def test_sqlite_only_root_keeps_the_existing_diagnostic(tmp_path: Path) -> None:
    _sqlite_profile(tmp_path, "case-a")

    with pytest.raises(ExtractionError, match="Use the SQLite reader instead"):
        iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2)


@pytest.mark.parametrize("explicit", [False, True])
def test_trajectory_is_not_a_second_session(tmp_path: Path, explicit: bool) -> None:
    profile = _jsonl_profile(tmp_path, "case-a")
    sessions = profile / "agents/case-a/sessions"
    transcript = (sessions / "session.jsonl").rename(sessions / "trajectory-run.jsonl")
    # Even message-shaped records in a trajectory must not add billed turns.
    shutil.copyfile(transcript, sessions / "trajectory-run.trajectory.jsonl")
    traces = iter_openclaw_jsonl_traces(
        profiles_root=None if explicit else tmp_path,
        profile_dirs=[profile] if explicit else None,
        start_ns=0,
        end_ns=2,
    )
    assert [Path(trace["session_file"]) for trace in traces] == [transcript]
    assert sum(trace["total_input_tokens"] for trace in traces) == 10


def _artifacts(output: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in output.rglob("*") if p.suffix in {".csv", ".json"}}


@pytest.mark.parametrize("other_profile", [False, True])
def test_one_bound_session_cannot_publish_two_executions(tmp_path: Path, other_profile: bool) -> None:
    profiles = tmp_path / "openclaw-profiles"
    _jsonl_profile(profiles, "case-a")
    source = _jsonl_profile(profiles, "case-b") / "agents/case-b/sessions/session.jsonl"
    metadata = tmp_path / "run_metadata.json"
    run = {"started_at_ns": 0, "ended_at_ns": 2, "session_ids": {"first": "case-a", "second": "case-b"}}
    metadata.write_text(json.dumps(run), encoding="utf-8")
    output = tmp_path / "output"
    args = ["analyze-traces", "--run-metadata", str(metadata), "--output", str(output)]
    runner = CliRunner()
    first = runner.invoke(app, args)
    assert first.exit_code == 0, first.output
    saved = _artifacts(output)
    assert len([p for p in saved if p.suffix == ".json"]) == 2

    copy = source.with_name("backup.jsonl")
    if other_profile:
        copy = _jsonl_profile(profiles, "stale") / "agents/stale/sessions/old.jsonl"
    shutil.copyfile(source, copy)
    if other_profile:
        with copy.open("a", encoding="utf-8") as handle:
            handle.write('{"usage":{"input":90}}\n')

    rerun = runner.invoke(app, args)
    assert rerun.exit_code == 1, rerun.output
    assert "case-b" in rerun.output and copy.name in rerun.output
    # Even the unambiguous first binding must not leave a new numbered trace.
    assert _artifacts(output) == saved

    run["session_ids"] = {"first": "case-a"}
    metadata.write_text(json.dumps(run), encoding="utf-8")
    selected = runner.invoke(app, args)
    assert selected.exit_code == 0, selected.output
    assert len([p for p in _artifacts(output) if p.suffix == ".json"]) == 3


@pytest.mark.parametrize("replaced", ["case-a", "case-b"])
def test_session_replacement_cannot_double_count_a_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replaced: str
) -> None:
    profiles = tmp_path / "openclaw-profiles"
    sessions = {
        name: _jsonl_profile(profiles, name) / "agents" / name / "sessions/session.jsonl"
        for name in ("case-a", "case-b")
    }
    metadata = tmp_path / "run_metadata.json"
    run = {"started_at_ns": 0, "ended_at_ns": 2, "session_ids": {"first": "case-a", "second": "case-b"}}
    metadata.write_text(json.dumps(run), encoding="utf-8")
    output = tmp_path / "output"
    args = ["analyze-traces", "--run-metadata", str(metadata), "--output", str(output)]
    runner = CliRunner()
    first = runner.invoke(app, args)
    assert first.exit_code == 0, first.output
    saved = _artifacts(output)
    select = recording.iter_openclaw_jsonl_traces

    def refresh_profiles(**kwargs: Any) -> list[dict[str, Any]]:
        summaries = select(**kwargs)
        sibling = "case-b" if replaced == "case-a" else "case-a"
        shutil.copyfile(sessions[sibling], sessions[replaced])
        return summaries

    monkeypatch.setattr(recording, "iter_openclaw_jsonl_traces", refresh_profiles)
    rerun = runner.invoke(app, args)
    assert rerun.exit_code == 1, rerun.output
    assert "session changed" in rerun.output and replaced in rerun.output
    assert _artifacts(output) == saved
    assert not list(output.rglob(".recording-*"))


@pytest.mark.parametrize("selected", ["case-a", "other"])
def test_joined_sessions_cannot_replace_the_selected_report(tmp_path: Path, selected: str) -> None:
    profiles = tmp_path / "openclaw-profiles"
    source = _jsonl_profile(profiles, "case-a") / "agents/case-a/sessions/session.jsonl"
    sibling = source.with_name("other.jsonl")
    sibling.write_text('{"type":"session","id":"other"}\n{"usage":{"input":90}}\n', encoding="utf-8")
    metadata = tmp_path / "run_metadata.json"
    run = {"started_at_ns": 0, "ended_at_ns": 2, "session_ids": {"demo": selected}}
    metadata.write_text(json.dumps(run), encoding="utf-8")
    output = tmp_path / "output"
    args = ["analyze-traces", "--run-metadata", str(metadata), "--output", str(output)]
    runner = CliRunner()
    first = runner.invoke(app, args)
    assert first.exit_code == 0, first.output
    saved = _artifacts(output)
    assert any(p.name == "demo.csv" for p in saved)

    source.write_bytes(source.read_bytes() + sibling.read_bytes())
    sibling.unlink()
    rerun = runner.invoke(app, args)
    assert rerun.exit_code == 1, rerun.output
    assert "multiple OpenClaw sessions" in rerun.output
    assert source.name in rerun.output
    assert _artifacts(output) == saved


def test_repeated_id_does_not_split_a_session(tmp_path: Path) -> None:
    source = _jsonl_profile(tmp_path, "same") / "agents/same/sessions/session.jsonl"
    with source.open("a", encoding="utf-8") as handle:
        handle.write('{"type":"session","id":"same"}\n{"usage":{"input":7}}\n')
    traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2, session_ids={"same"})
    assert [t["total_input_tokens"] for t in traces] == [17]


def test_joined_sessions_respect_explicit_selection(tmp_path: Path) -> None:
    _jsonl_profile(tmp_path, "valid")
    path = _jsonl_profile(tmp_path, "old") / "agents/old/sessions/session.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"type":"session","id":"other"}\n{"message":{"role":"toolResult","content":"done"}}\n')

    traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2, session_ids={"valid"})
    assert [t["session_id"] for t in traces] == ["valid"]
    with pytest.raises(ExtractionError, match="multiple OpenClaw sessions"):
        iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2)

    selected = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2, instance_ids={"valid"})
    assert [t["session_id"] for t in selected] == ["valid"]
    assert not iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=3, end_ns=4)


def test_trajectory_does_not_hide_sqlite_or_replace_previous_export(tmp_path: Path) -> None:
    profiles = tmp_path / "profiles"
    output = tmp_path / "output"
    _jsonl_profile(profiles, "case-a")
    profile = _jsonl_profile(profiles, "case-b")
    args = ["analyze-traces", "--start", "0", "--openclaw-profiles-dir", str(profiles), "--output", str(output)]
    runner = CliRunner()
    first = runner.invoke(app, args)
    assert first.exit_code == 0, first.output

    saved = _artifacts(output)
    assert any(p.name == "case-b.csv" for p in saved)
    _sqlite_profile(profiles, "case-b")
    sessions = profile / "agents/case-b/sessions"
    (sessions / "session.jsonl").unlink()
    (sessions / "session.trajectory.jsonl").write_text('{"type":"trajectory"}\n', encoding="utf-8")
    rerun = runner.invoke(app, args)
    assert rerun.exit_code == 1 and "SQLite" in rerun.output
    assert _artifacts(output) == saved


def _deny_listing(monkeypatch: pytest.MonkeyPatch, denied: Path) -> None:
    original = Path.iterdir

    def fail_scan(path: Path) -> Iterator[Path]:
        if path == denied:
            raise PermissionError("cannot enumerate sessions")
        return original(path)

    monkeypatch.setattr(Path, "iterdir", fail_scan)


@pytest.mark.parametrize("blocked", ["agents", "agents/case-b/sessions"])
def test_failed_session_scan_preserves_previous_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked: str
) -> None:
    profiles = tmp_path / "profiles"
    _jsonl_profile(profiles, "case-a")
    second = _jsonl_profile(profiles, "case-b")
    output = tmp_path / "output"
    runner = CliRunner()
    args = ["analyze-traces", "--start", "0", "--openclaw-profiles-dir", str(profiles), "--output", str(output)]
    initial = runner.invoke(app, args)
    assert initial.exit_code == 0, initial.output
    saved = _artifacts(output)
    assert any(p.name == "case-b.csv" for p in saved)

    denied = second / blocked
    _deny_listing(monkeypatch, denied)
    rerun = runner.invoke(app, args)
    assert rerun.exit_code == 1, rerun.output
    assert str(denied) in rerun.output
    assert _artifacts(output) == saved


@pytest.mark.parametrize("blocked", ["agents", "agents/case-b/sessions"])
def test_explicit_sessions_do_not_return_a_partial_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked: str
) -> None:
    first = _jsonl_profile(tmp_path, "case-a")
    second = _jsonl_profile(tmp_path, "case-b")
    denied = second / blocked
    _deny_listing(monkeypatch, denied)
    with pytest.raises(ExtractionError) as error:
        iter_openclaw_jsonl_traces(
            profiles_root=None, profile_dirs=[first, second], session_ids={"case-a", "case-b"}, start_ns=0, end_ns=2
        )
    assert str(denied) in str(error.value)


def test_stat_error_does_not_hide_a_sqlite_only_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _jsonl_profile(tmp_path, "case-a")
    profile = _sqlite_profile(tmp_path, "case-b")
    store = profile / "agents/case-b/agent/openclaw-agent.sqlite"
    original = Path.stat

    def fail_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if path == store:
            raise PermissionError("cannot inspect store")
        return original(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", fail_stat)
    with pytest.raises(ExtractionError) as error:
        iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2)
    assert str(store) in str(error.value)
    assert "cannot inspect store" in str(error.value)


def test_unused_profile_without_sessions_is_optional(tmp_path: Path) -> None:
    _jsonl_profile(tmp_path, "case-a")
    (tmp_path / "empty").mkdir()
    (tmp_path / "unused/agents/idle").mkdir(parents=True)
    (tmp_path / "unused/agents/notes.txt").touch()
    traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2)
    assert [trace["session_id"] for trace in traces] == ["case-a"]


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
@pytest.mark.parametrize("explicit", [False, True])
def test_transcript_aliases_do_not_repeat_usage(tmp_path: Path, kind: str, explicit: bool) -> None:
    profile = _jsonl_profile(tmp_path, "case-a")
    original = profile / "agents/case-a/sessions/session.jsonl"
    copy = original.with_name("independent.jsonl")
    shutil.copyfile(original, copy)
    try:
        if kind == "symlink":
            original.with_name("alias.jsonl").symlink_to(original)
        else:
            original.with_name("second-name.jsonl").hardlink_to(original)
    except OSError as error:
        pytest.skip(f"{kind} unavailable: {error}")

    traces = iter_openclaw_jsonl_traces(
        profiles_root=tmp_path, start_ns=0, end_ns=2, session_ids={"case-a"} if explicit else None
    )
    assert sum(t["total_input_tokens"] for t in traces) == 20
    paths = [Path(t["session_file"]) for t in traces]
    assert len(paths) == 2
    assert copy in paths
    assert any(p.samefile(original) for p in paths)
    if kind == "symlink":
        assert original in paths


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
@pytest.mark.parametrize("name", ["a", "z"])
def test_headerless_transcript_can_be_selected_by_alias(tmp_path: Path, kind: str, name: str) -> None:
    profile = _jsonl_profile(tmp_path, "case-a")
    original = profile / "agents/case-a/sessions/session.jsonl"
    original.write_text(original.read_text().split("\n", 1)[1])
    alias = original.with_name(f"{name}.jsonl")
    try:
        if kind == "symlink":
            alias.symlink_to(original)
        else:
            alias.hardlink_to(original)
    except OSError as error:
        pytest.skip(f"{kind} unavailable: {error}")

    for selected in (alias, original):
        traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2, session_ids={selected.stem})
        assert [trace["total_input_tokens"] for trace in traces] == [10]
        assert traces[0]["session_id"] == selected.stem
        assert Path(traces[0]["session_file"]) == selected
    both = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2, session_ids={name, "session"})
    assert len(both) == 1
    assert not iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2, session_ids={"absent"})


def test_explicit_session_header_takes_precedence_over_alias(tmp_path: Path) -> None:
    profile = _jsonl_profile(tmp_path, "case-a")
    original = profile / "agents/case-a/sessions/session.jsonl"
    try:
        original.with_name("z.jsonl").hardlink_to(original)
    except OSError as error:
        pytest.skip(f"hardlinks unavailable: {error}")
    assert not iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2, session_ids={"z"})


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
@pytest.mark.parametrize("name", ["a", "z"])
def test_agent_selection_precedes_alias_deduplication(tmp_path: Path, kind: str, name: str) -> None:
    profile = _jsonl_profile(tmp_path, "case-a")
    original = profile / "agents/case-a/sessions/session.jsonl"
    alias = profile / "agents" / name / "sessions/session.jsonl"
    alias.parent.mkdir(parents=True)
    try:
        if kind == "symlink":
            alias.symlink_to(original)
        else:
            alias.hardlink_to(original)
    except OSError as error:
        pytest.skip(f"{kind} unavailable: {error}")

    for selected in (alias, original):
        agent = selected.parents[1].name
        traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2, instance_ids={agent})
        assert [t["issue_id"] for t in traces] == [agent]
        assert Path(traces[0]["session_file"]) == selected
    both = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=2, instance_ids={name, "case-a"})
    assert [t["total_input_tokens"] for t in both] == [10]
