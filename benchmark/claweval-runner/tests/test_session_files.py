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

"""Session snapshots match custom transcript filenames by their header ID."""

import importlib.util
import json
import os
from pathlib import Path

import pytest
from ce_runner import agent
from ce_runner.session_files import SessionSnapshot, _index_state, read_session_id


def _write_header(path: Path, session_id: str) -> None:
    path.write_text(
        json.dumps({"type": "session", "version": 3, "id": session_id}) + "\n",
        encoding="utf-8",
    )


def _stamp(path: Path, mtime: int) -> None:
    os.utime(path, (mtime, mtime))


def _snapshot_with(
    directory: Path, *files: tuple[str, str, int]
) -> SessionSnapshot:
    snapshot = SessionSnapshot(directory)
    for name, session_id, mtime in files:
        path = directory / name
        _write_header(path, session_id)
        _stamp(path, mtime)
    return snapshot


def test_device_id_recovers_the_valid_transcript_for_the_same_agent(tmp_path):
    snapshot = _snapshot_with(
        tmp_path, ("turn.jsonl", "turn", 1), ("other.jsonl", "other", 2)
    )
    (tmp_path / "sessions.json").write_text(
        json.dumps({
            "agent:main:openai:1": {"sessionId": "turn", "updatedAt": 1},
            "agent:main:openai:2": {"sessionId": "NuL.turn", "updatedAt": 2},
            "agent:other:openai:3": {"sessionId": "other", "updatedAt": 3},
        }),
        encoding="utf-8",
    )
    assert snapshot.by_id("NuL.turn") == str(tmp_path / "turn.jsonl")


def test_by_id_matches_custom_filename_by_header(tmp_path):
    snapshot = _snapshot_with(tmp_path, ("custom.jsonl", "current", 1))
    assert snapshot.by_id("current") == str(tmp_path / "custom.jsonl")


def test_by_id_prefers_direct_filename_over_header_match(tmp_path):
    snapshot = _snapshot_with(
        tmp_path,
        ("current.jsonl", "current", 1),
        ("custom.jsonl", "current", 2),
    )
    assert snapshot.by_id("current") == str(tmp_path / "current.jsonl")


def test_by_id_rejects_ambiguous_header_matches(tmp_path):
    snapshot = _snapshot_with(
        tmp_path,
        ("copy.jsonl", "current", 1),
        ("custom.jsonl", "current", 2),
    )
    assert snapshot.by_id("current") == ""


def test_by_id_rejects_contradicting_direct_header(tmp_path):
    snapshot = _snapshot_with(tmp_path, ("current.jsonl", "other", 1))
    assert snapshot.by_id("current") == ""


def test_by_id_finds_custom_match_when_direct_header_contradicts(tmp_path):
    snapshot = _snapshot_with(
        tmp_path,
        ("current.jsonl", "other", 1),
        ("custom.jsonl", "current", 2),
    )
    assert snapshot.by_id("current") == str(tmp_path / "custom.jsonl")


def test_by_id_accepts_legacy_headerless_direct_file(tmp_path):
    snapshot = SessionSnapshot(tmp_path)
    path = tmp_path / "current.jsonl"
    path.write_text("answer\n", encoding="utf-8")
    assert snapshot.by_id("current") == str(path)


def test_by_id_ignores_unchanged_custom_transcript(tmp_path):
    path = tmp_path / "custom.jsonl"
    _write_header(path, "current")
    snapshot = SessionSnapshot(tmp_path)
    assert snapshot.by_id("current") == ""


@pytest.mark.parametrize(
    "session_id",
    [
        "",
        "../current",
        "sub/current",
        "current.trajectory",
        "C:current",
        " current ",
        "current\n",
        "current\x00",
    ],
)
def test_by_id_rejects_unsafe_or_trajectory_ids(tmp_path, session_id):
    snapshot = _snapshot_with(tmp_path, ("current.jsonl", "current", 1))
    assert snapshot.by_id(session_id) == ""


def test_snapshot_ignores_null_byte_directory(tmp_path):
    snapshot = SessionSnapshot(Path(str(tmp_path) + "\x00bad"))
    assert snapshot.by_id("current") == ""
    assert snapshot.latest() == ""


def test_snapshot_ignores_symlinked_transcript(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "target.jsonl"
    _write_header(target, "current")
    link = tmp_path / "link.jsonl"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    snapshot = SessionSnapshot(tmp_path)
    _stamp(target, 2)
    assert snapshot.by_id("link") == ""
    assert snapshot.latest() == ""


def test_http_index_selects_custom_transcript_over_newer_sibling(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(agent.time, "sleep", lambda _: None)
    snapshot = SessionSnapshot(tmp_path)
    custom = tmp_path / "custom.jsonl"
    sibling = tmp_path / "sibling.jsonl"
    _write_header(custom, "current")
    _write_header(sibling, "sibling")
    _stamp(custom, 1)
    _stamp(sibling, 2)
    (tmp_path / "sessions.json").write_text(
        json.dumps(
            {"agent:worker:openai:turn": {"sessionId": "current", "updatedAt": 42}}
        ),
        encoding="utf-8",
    )
    assert agent._find_new_session_by_timestamp(
        snapshot, "agent:worker:openai:", 0
    ) == str(custom)


def test_latest_rejects_conflicting_changed_session_ids(tmp_path):
    snapshot = _snapshot_with(
        tmp_path,
        ("first.jsonl", "first", 1),
        ("second.jsonl", "second", 2),
    )
    assert snapshot.latest() == ""


def test_latest_keeps_deterministic_order_for_headerless_files(tmp_path):
    snapshot = SessionSnapshot(tmp_path)
    first, last = tmp_path / "a.jsonl", tmp_path / "z.jsonl"
    for path in (first, last):
        path.write_text("answer\n", encoding="utf-8")
        _stamp(path, 2)
    assert snapshot.latest() == str(last)


def test_latest_accepts_one_changed_session_with_header(tmp_path):
    snapshot = _snapshot_with(tmp_path, ("custom.jsonl", "current", 1))
    assert snapshot.latest() == str(tmp_path / "custom.jsonl")


def test_latest_ignores_stale_index_entry_for_new_custom_transcript(tmp_path):
    (tmp_path / "sessions.json").write_text(
        json.dumps(
            {"agent:main:openai:turn": {"sessionId": "old", "updatedAt": 42}}
        ),
        encoding="utf-8",
    )
    snapshot = SessionSnapshot(tmp_path)
    custom = tmp_path / "custom.jsonl"
    _write_header(custom, "current")
    _stamp(custom, 1)
    assert snapshot.latest() == str(custom)


def test_latest_ignores_stale_index_entry_for_requested_prefix(tmp_path):
    (tmp_path / "sessions.json").write_text(
        json.dumps(
            {"agent:worker:openai:turn": {"sessionId": "old", "updatedAt": 42}}
        ),
        encoding="utf-8",
    )
    snapshot = SessionSnapshot(tmp_path)
    custom = tmp_path / "custom.jsonl"
    _write_header(custom, "current")
    _stamp(custom, 1)
    assert snapshot.latest("agent:worker:openai:") == str(custom)


def test_latest_keeps_requested_prefix_for_fresh_index_entries(tmp_path):
    index = tmp_path / "sessions.json"
    index.write_text(
        json.dumps(
            {
                "agent:worker:openai:turn": {"sessionId": "old", "updatedAt": 41},
                "agent:main:openai:turn": {"sessionId": "old-main", "updatedAt": 41},
            }
        ),
        encoding="utf-8",
    )
    snapshot = SessionSnapshot(tmp_path)
    main = tmp_path / "main.jsonl"
    _write_header(main, "main-session")
    _stamp(main, 1)
    index.write_text(
        json.dumps(
            {
                "agent:worker:openai:turn": {
                    "sessionId": "worker-session",
                    "updatedAt": 42,
                },
                "agent:main:openai:turn": {
                    "sessionId": "main-session",
                    "updatedAt": 43,
                },
            }
        ),
        encoding="utf-8",
    )
    assert snapshot.latest("agent:worker:openai:") == ""
    assert snapshot.latest("agent:main:openai:") == str(main)


def test_latest_rejects_fresh_index_without_requested_prefix(tmp_path):
    snapshot = SessionSnapshot(tmp_path)
    main = tmp_path / "main.jsonl"
    _write_header(main, "main-session")
    _stamp(main, 1)
    (tmp_path / "sessions.json").write_text(
        json.dumps(
            {"agent:main:openai:turn": {"sessionId": "main-session", "updatedAt": 42}}
        ),
        encoding="utf-8",
    )
    assert snapshot.latest("agent:worker:openai:") == ""


def test_latest_uses_fresh_index_entry_over_stale_entry(tmp_path):
    index = tmp_path / "sessions.json"
    index.write_text(
        json.dumps(
            {"agent:main:openai:turn": {"sessionId": "old", "updatedAt": 42}}
        ),
        encoding="utf-8",
    )
    snapshot = SessionSnapshot(tmp_path)
    custom = tmp_path / "custom.jsonl"
    _write_header(custom, "current")
    _stamp(custom, 1)
    index.write_text(
        json.dumps(
            {"agent:main:openai:turn": {"sessionId": "current", "updatedAt": 43}}
        ),
        encoding="utf-8",
    )
    assert snapshot.latest() == str(custom)


def test_latest_rejects_conflict_with_fresh_index_entry(tmp_path):
    snapshot = SessionSnapshot(tmp_path)
    custom = tmp_path / "custom.jsonl"
    _write_header(custom, "other")
    _stamp(custom, 1)
    (tmp_path / "sessions.json").write_text(
        json.dumps(
            {"agent:main:openai:turn": {"sessionId": "current", "updatedAt": 42}}
        ),
        encoding="utf-8",
    )
    assert snapshot.latest() == ""


def test_latest_rejects_conflict_with_updated_index_entry(tmp_path):
    index = tmp_path / "sessions.json"
    index.write_text(
        json.dumps(
            {"agent:main:openai:turn": {"sessionId": "old", "updatedAt": 42}}
        ),
        encoding="utf-8",
    )
    snapshot = SessionSnapshot(tmp_path)
    custom = tmp_path / "custom.jsonl"
    _write_header(custom, "other")
    _stamp(custom, 1)
    index.write_text(
        json.dumps(
            {"agent:main:openai:turn": {"sessionId": "current", "updatedAt": 43}}
        ),
        encoding="utf-8",
    )
    assert snapshot.latest() == ""


def test_cli_fallback_skips_contradicting_direct_header(tmp_path):
    snapshot = _snapshot_with(tmp_path, ("requested.jsonl", "other", 1))
    assert (
        snapshot.cli_fallback("requested", allow_generated=True, first_turn=True)
        == ""
    )


def test_cli_fallback_rejects_contradicting_direct_with_sibling(tmp_path):
    snapshot = _snapshot_with(
        tmp_path,
        ("requested.jsonl", "other", 1),
        ("sibling.jsonl", "sibling", 2),
    )
    assert (
        snapshot.cli_fallback("requested", allow_generated=True, first_turn=True)
        == ""
    )


def test_cli_fallback_rejects_unsafe_expected(tmp_path):
    snapshot = _snapshot_with(tmp_path, ("custom.jsonl", "current", 1))
    assert (
        snapshot.cli_fallback("../current", allow_generated=True, first_turn=True)
        == ""
    )


def test_latest_prefers_recorded_session_over_newer_headerless_file(tmp_path):
    snapshot = SessionSnapshot(tmp_path)
    custom = tmp_path / "custom.jsonl"
    legacy = tmp_path / "legacy.jsonl"
    _write_header(custom, "current")
    legacy.write_text("answer\n", encoding="utf-8")
    _stamp(custom, 1)
    _stamp(legacy, 2)
    assert snapshot.latest() == str(custom)


def test_read_session_id_ignores_leading_non_session_object(tmp_path):
    path = tmp_path / "session.jsonl"
    path.write_text(
        json.dumps({"type": "message", "message": {"role": "user"}}) + "\n"
        + json.dumps({"type": "session", "version": 3, "id": "later"}) + "\n",
        encoding="utf-8",
    )
    assert read_session_id(path) == ""


def test_read_session_id_accepts_bom_and_whitespace(tmp_path):
    path = tmp_path / "session.jsonl"
    path.write_text(
        "\n  " + json.dumps({"type": "session", "version": 3, "id": "current"}) + "\n",
        encoding="utf-8-sig",
    )
    assert read_session_id(path) == "current"


@pytest.mark.parametrize(
    "content",
    [
        b"\xff\xfe\n",
        b'{"a":' * 1200 + b"1" + b"}" * 1200 + b"\n",
        b"[]\n",
        b'{"type": "session", "id": 123}\n',
        b'{"type": "session", "id": ["current"]}\n',
    ],
)
def test_read_session_id_ignores_unusable_headers(tmp_path, content):
    path = tmp_path / "session.jsonl"
    path.write_bytes(content)
    assert read_session_id(path) == ""


def test_read_session_id_ignores_directory(tmp_path):
    path = tmp_path / "session.jsonl"
    path.mkdir()
    assert read_session_id(path) == ""


def test_read_session_id_requires_single_line_header(tmp_path):
    path = tmp_path / "session.jsonl"
    path.write_text(
        '{\n  "type": "session",\n  "version": 3,\n  "id": "current"\n}\n',
        encoding="utf-8",
    )
    assert read_session_id(path) == ""


def _load_prompt_task():
    path = Path(__file__).resolve().parents[1] / "scripts" / "prompt_task.py"
    spec = importlib.util.spec_from_file_location("prompt_task", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _prompt_task_fixture(tmp_path, monkeypatch, write):
    prompt_task = _load_prompt_task()
    config = tmp_path / "openclaw.json"
    config.write_text(
        json.dumps({"gateway": {"port": 1, "auth": {"token": "offline"}}}),
        encoding="utf-8",
    )
    sessions = tmp_path / "agents" / "worker" / "sessions"
    sessions.mkdir(parents=True)

    class Response:
        def raise_for_status(self):
            pass

    def post(*args, **kwargs):
        write(sessions)
        return Response()

    monkeypatch.setattr("httpx.post", post)
    return prompt_task, config, sessions


def test_prompt_task_selects_single_custom_transcript(tmp_path, monkeypatch):
    prompt_task, config, sessions = _prompt_task_fixture(
        tmp_path,
        monkeypatch,
        lambda root: _write_header(root / "custom.jsonl", "current"),
    )
    assert prompt_task._send_prompt(
        "hello", "worker", 10, config_path=config
    ) == str(sessions / "custom.jsonl")


def test_prompt_task_rejects_conflicting_transcripts(tmp_path, monkeypatch):
    def write(root):
        _write_header(root / "custom.jsonl", "current")
        _write_header(root / "sibling.jsonl", "sibling")
        _stamp(root / "custom.jsonl", 1)
        _stamp(root / "sibling.jsonl", 2)

    prompt_task, config, _ = _prompt_task_fixture(tmp_path, monkeypatch, write)
    assert prompt_task._send_prompt("hello", "worker", 10, config_path=config) == ""

def test_latest_rejects_headerless_sibling_for_fresh_index_entry(tmp_path):
    index = tmp_path / "sessions.json"
    index.write_text(
        json.dumps(
            {"agent:worker:openai:old": {"sessionId": "old", "updatedAt": 42}}
        ),
        encoding="utf-8",
    )
    snapshot = SessionSnapshot(tmp_path)
    index.write_text(
        json.dumps(
            {
                "agent:worker:openai:old": {"sessionId": "old", "updatedAt": 42},
                "agent:worker:openai:new": {"sessionId": "target", "updatedAt": 43},
            }
        ),
        encoding="utf-8",
    )
    sibling = tmp_path / "sibling.jsonl"
    sibling.write_text("answer\n", encoding="utf-8")
    _stamp(sibling, 2)
    assert snapshot.latest("agent:worker:openai:") == ""
    assert snapshot.latest_after("agent:worker:openai:", 42) == ""


def test_latest_rejects_headerless_sibling_for_changed_same_timestamp_entry(tmp_path):
    index = tmp_path / "sessions.json"
    index.write_text(
        json.dumps(
            {"agent:worker:openai:old": {"sessionId": "old", "updatedAt": 42}}
        ),
        encoding="utf-8",
    )
    snapshot = SessionSnapshot(tmp_path)
    index.write_text(
        json.dumps(
            {
                "agent:worker:openai:old": {"sessionId": "old", "updatedAt": 42},
                "agent:worker:openai:new": {"sessionId": "target", "updatedAt": 42},
            }
        ),
        encoding="utf-8",
    )
    sibling = tmp_path / "sibling.jsonl"
    sibling.write_text("answer\n", encoding="utf-8")
    _stamp(sibling, 2)
    assert snapshot.latest("agent:worker:openai:") == ""


def test_latest_accepts_changed_headerless_direct_for_fresh_index_entry(tmp_path):
    index = tmp_path / "sessions.json"
    index.write_text(
        json.dumps(
            {"agent:worker:openai:old": {"sessionId": "old", "updatedAt": 42}}
        ),
        encoding="utf-8",
    )
    snapshot = SessionSnapshot(tmp_path)
    index.write_text(
        json.dumps(
            {
                "agent:worker:openai:old": {"sessionId": "old", "updatedAt": 42},
                "agent:worker:openai:new": {"sessionId": "target", "updatedAt": 43},
            }
        ),
        encoding="utf-8",
    )
    target = tmp_path / "target.jsonl"
    target.write_text("answer\n", encoding="utf-8")
    _stamp(target, 2)
    assert snapshot.latest("agent:worker:openai:") == str(target)
    assert snapshot.latest_after("agent:worker:openai:", 42) == str(target)


def test_read_session_id_rejects_duplicate_header_fields(tmp_path):
    path = tmp_path / "dup.jsonl"
    path.write_text(
        '{"type": "session", "id": "first", "id": "second"}\n',
        encoding="utf-8",
    )
    assert read_session_id(path) == ""


def test_index_state_rejects_duplicate_session_keys(tmp_path):
    (tmp_path / "sessions.json").write_text(
        '{"agent:main:openai:1": {"sessionId": "first", "updatedAt": 1}, '
        '"agent:main:openai:1": {"sessionId": "second", "updatedAt": 2}}',
        encoding="utf-8",
    )
    assert _index_state(tmp_path) == {}
