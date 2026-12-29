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

"""A successful first turn must leave a transcript before it can be scored."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ce_runner import agent


@pytest.fixture(params=["cli", "http"])
def first_turn(request, tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    task = tmp_path / "task.yaml"
    config = tmp_path / "config.json"
    config.write_text('{"gateway":{"port":1,"auth":{"token":"offline"}}}')
    monkeypatch.setattr(agent, "OPENCLAW_CONFIG", str(config))
    monkeypatch.setattr(agent, "_agent_sessions_dir", lambda _: str(sessions))
    monkeypatch.setattr(agent.time, "sleep", lambda _: None)
    monkeypatch.setattr(agent, "_terminate_process_group", lambda _: None)

    def local_open(path, *args, **kwargs):
        path = Path(path)
        if path.parent == Path("/tmp"):
            path = tmp_path / path.name
        return open(path, *args, **kwargs)

    monkeypatch.setattr(agent, "open", local_open, raising=False)

    def run(write, reported="current"):
        def cli(cmd, *, stdout, **kwargs):
            write()
            meta = {"agentMeta": {"sessionId": reported}}
            json.dump({"result": {"meta": meta}}, stdout)
            return SimpleNamespace(returncode=0, communicate=lambda **kw: None)

        def respond(_):
            write()
            if reported:
                entry = {"sessionId": reported, "updatedAt": 42}
                index = {"agent:worker:openai:turn": entry}
                (sessions / "sessions.json").write_text(json.dumps(index))
            return httpx.Response(200, content=b"data: [DONE]\n\n")

        prompt = {"text": "New task"}
        if request.param == "http":
            (tmp_path / "chart.png").write_bytes(b"image")
            prompt["attachments"] = ["chart.png"]
            client = httpx.Client
            monkeypatch.setattr(
                agent.httpx,
                "Client",
                lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
            )
        else:
            monkeypatch.setattr(agent.subprocess, "Popen", cli)
        task.write_text(json.dumps({"prompt": prompt}))
        return agent.run_agent("requested", str(task), 10, agent_id="worker")

    return sessions, run


@pytest.mark.parametrize("reported", ["", "missing", "previous"])
def test_no_transcript_even_when_gateway_reports_success(first_turn, reported):
    sessions, run = first_turn
    (sessions / "previous.jsonl").write_text("last trial\n")

    def write():
        (sessions / "new.trajectory.jsonl").write_text("snapshot\n")
        if reported == "missing":
            (sessions / "other.jsonl").mkdir()

    assert run(write, reported) == ""
    assert agent.last_agent_error() == "session_file_missing"


@pytest.mark.parametrize("first_turn", ["cli"], indirect=True)
@pytest.mark.parametrize(
    ("reported", "files", "expected"),
    [
        ("current", {"custom": "current", "other": "other"}, "custom"),
        ("current", {"other": "other"}, None),
        ("current", {"current": "other"}, None),
        ("current", {"copy": "current", "custom": "current"}, None),
        ("", {"custom": "requested", "other": "other"}, "custom"),
        ("", {"custom": "one", "other": "two"}, None),
        ("", {"generated": "generated"}, "generated"),
    ],
)
def test_cli_selects_by_session_header(first_turn, reported, files, expected):
    sessions, run = first_turn

    def write():
        for stamp, (name, session_id) in enumerate(files.items(), start=1):
            path = sessions / f"{name}.jsonl"
            header = {"type": "session", "id": session_id, "version": 3}
            path.write_text(json.dumps(header) + "\n", encoding="utf-8-sig")
            os.utime(path, (stamp, stamp))

    result = run(write, reported)
    assert result == (str(sessions / f"{expected}.jsonl") if expected else "")
    assert agent.last_agent_error() == ("" if expected else "session_file_missing")


def test_gateway_generated_name_beats_future_dated_history(first_turn):
    sessions, run = first_turn
    old = sessions / "previous.jsonl"
    old.write_text("last trial\n")
    os.utime(old, (2_000_000_000, 2_000_000_000))
    new = sessions / "generated.jsonl"
    assert run(lambda: new.write_text("answer\n"), "") == str(new)
    assert agent.last_agent_error() == ""


def test_appended_transcript_with_preserved_mtime(first_turn):
    sessions, run = first_turn
    path = sessions / "generated.jsonl"
    path.write_text("earlier\n")
    stamp = path.stat().st_mtime_ns

    def append():
        with path.open("a") as stream:
            stream.write("answer\n")
        os.utime(path, ns=(stamp, stamp))

    assert run(append) == str(path)


def test_reported_fresh_session_has_priority(first_turn):
    sessions, run = first_turn
    current = sessions / "current.jsonl"

    def write():
        current.write_text("answer\n")
        other = sessions / "other.jsonl"
        other.write_text("different turn\n")
        os.utime(other, (2_000_000_000, 2_000_000_000))

    assert run(write) == str(current)


@pytest.mark.parametrize("first_turn", ["http"], indirect=True)
def test_http_retry_cannot_grade_a_timed_out_attempt(first_turn, monkeypatch):
    monkeypatch.setenv("CE_RUNNER_HTTP_MAX_RETRIES", "1")
    sessions, run = first_turn
    calls = 0

    def write():
        nonlocal calls
        calls += 1
        if calls == 1:
            (sessions / "partial.jsonl").write_text("unfinished\n")
            raise httpx.ReadTimeout("first attempt stalled")

    assert run(write, "") == ""
    assert calls == 2
    assert agent.last_agent_error() == "session_file_missing"


@pytest.mark.parametrize("first_turn", ["http"], indirect=True)
@pytest.mark.parametrize("order", ["ab", "ba"])
@pytest.mark.parametrize("watermark", [0, 42])
def test_http_tied_index_never_grades_by_key_order(
    first_turn: tuple, order: str, watermark: int
) -> None:
    sessions, run = first_turn
    index = sessions / "sessions.json"
    prefix = "agent:worker:openai:"
    if watermark:
        old = {"sessionId": "old", "updatedAt": watermark}
        index.write_text(json.dumps({prefix + "old": old}))

    def write() -> None:
        # At the watermark the timestamp poll falls back to the changed
        # entries. Headerless transcripts exercise that path on its own.
        for sid in "ab":
            row = {"type": "session", "id": sid} if not watermark else {}
            (sessions / f"{sid}.jsonl").write_text(json.dumps(row) + "\n")
        entries = {prefix + sid: {"sessionId": sid, "updatedAt": 42} for sid in order}
        index.write_text(json.dumps(entries))

    assert run(write, "") == ""
    assert agent.last_agent_error() == "session_file_missing"


@pytest.mark.parametrize("first_turn", ["http"], indirect=True)
def test_http_tied_index_can_resolve_during_polling(
    first_turn: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, run = first_turn
    index = sessions / "sessions.json"
    prefix = "agent:worker:openai:"
    entries = {prefix + sid: {"sessionId": sid, "updatedAt": 42} for sid in "ab"}

    def write() -> None:
        for sid in "ab":
            (sessions / f"{sid}.jsonl").write_text("answer\n")
        index.write_text(json.dumps(entries))

    def flush(_: float) -> None:
        latest = {"sessionId": "b", "updatedAt": 43}
        entries.update({prefix + "b": latest, prefix + "alias": latest})
        index.write_text(json.dumps(entries))

    monkeypatch.setattr(agent.time, "sleep", flush)
    assert run(write, "") == str(sessions / "b.jsonl")
    assert agent.last_agent_error() == ""


@pytest.mark.parametrize("first_turn", ["http"], indirect=True)
def test_http_first_turn_grades_custom_transcript_not_newer_sibling(first_turn):
    sessions, run = first_turn

    def write():
        custom = sessions / "custom.jsonl"
        custom.write_text(
            json.dumps({"type": "session", "version": 3, "id": "current"}) + "\n"
        )
        sibling = sessions / "sibling.jsonl"
        sibling.write_text(
            json.dumps({"type": "session", "version": 3, "id": "sibling"}) + "\n"
        )
        os.utime(custom, (1, 1))
        os.utime(sibling, (2, 2))

    assert run(write, "current") == str(sessions / "custom.jsonl")
    assert agent.last_agent_error() == ""


@pytest.mark.parametrize("first_turn", ["http"], indirect=True)
def test_http_first_turn_rejects_contradicting_direct_transcript(first_turn):
    sessions, run = first_turn

    def write():
        current = sessions / "current.jsonl"
        current.write_text(
            json.dumps({"type": "session", "version": 3, "id": "other"}) + "\n"
        )

    assert run(write, "current") == ""
    assert agent.last_agent_error() == "session_file_missing"


@pytest.mark.parametrize("first_turn", ["http"], indirect=True)
def test_http_first_turn_rejects_sibling_when_indexed_transcript_unchanged(
    first_turn,
):
    sessions, run = first_turn
    current = sessions / "current.jsonl"
    current.write_text("previous turn\n")

    def write():
        sibling = sessions / "sibling.jsonl"
        sibling.write_text(
            json.dumps({"type": "session", "version": 3, "id": "sibling"}) + "\n"
        )

    assert run(write, "current") == ""
    assert agent.last_agent_error() == "session_file_missing"


@pytest.mark.parametrize("first_turn", ["http"], indirect=True)
def test_http_first_turn_ignores_stale_index_for_new_custom_transcript(first_turn):
    sessions, run = first_turn
    (sessions / "sessions.json").write_text(
        json.dumps(
            {"agent:worker:openai:turn": {"sessionId": "old", "updatedAt": 42}}
        )
    )

    def write():
        custom = sessions / "custom.jsonl"
        custom.write_text(
            json.dumps({"type": "session", "version": 3, "id": "current"}) + "\n"
        )

    assert run(write, "") == str(sessions / "custom.jsonl")
    assert agent.last_agent_error() == ""


@pytest.mark.parametrize("first_turn", ["http"], indirect=True)
def test_http_first_turn_rejects_conflict_with_fresh_index_entry(first_turn):
    sessions, run = first_turn
    (sessions / "sessions.json").write_text(
        json.dumps(
            {"agent:worker:openai:turn": {"sessionId": "old", "updatedAt": 41}}
        )
    )

    def write():
        custom = sessions / "custom.jsonl"
        custom.write_text(
            json.dumps({"type": "session", "version": 3, "id": "other"}) + "\n"
        )

    assert run(write, "current") == ""
    assert agent.last_agent_error() == "session_file_missing"


@pytest.mark.parametrize("first_turn", ["http"], indirect=True)
def test_http_first_turn_keeps_requested_prefix_for_fresh_index(first_turn):
    sessions, run = first_turn
    (sessions / "sessions.json").write_text(
        json.dumps(
            {
                "agent:worker:openai:turn": {"sessionId": "old", "updatedAt": 41},
                "agent:main:openai:turn": {"sessionId": "old-main", "updatedAt": 41},
            }
        )
    )

    def write():
        main = sessions / "main.jsonl"
        main.write_text(
            json.dumps({"type": "session", "version": 3, "id": "main-session"}) + "\n"
        )
        (sessions / "sessions.json").write_text(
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
            )
        )

    assert run(write, "") == ""
    assert agent.last_agent_error() == "session_file_missing"

@pytest.mark.parametrize("first_turn", ["http"], indirect=True)
@pytest.mark.parametrize("index_at", ["before", "after", "both", "neither"])
@pytest.mark.parametrize("target", ["missing", "unchanged", "written"])
def test_http_first_turn_checks_appended_legacy_file(first_turn, index_at, target):
    sessions, run = first_turn
    index = sessions / "sessions.json"
    prefix = "agent:worker:openai:"
    old = {prefix + "old": {"sessionId": "sibling", "updatedAt": 41}}
    if index_at in ("before", "both"):
        index.write_text(json.dumps(old), encoding="utf-8")
    sibling = sessions / "sibling.jsonl"
    sibling.write_text("previous\n", encoding="utf-8")
    direct = sessions / "target.jsonl"
    if target == "unchanged":
        direct.write_text("old answer\n", encoding="utf-8")

    def write():
        entries = {prefix + "turn": {"sessionId": "target", "updatedAt": 42}}
        if index_at in ("after", "both"):
            entries.update(old)
        index.write_text(json.dumps(entries), encoding="utf-8")
        with sibling.open("a", encoding="utf-8") as stream:
            stream.write("late answer\n")
        if target == "written":
            direct.write_text("current answer\n", encoding="utf-8")

    result = run(write, "")
    if target == "written":
        assert result == str(direct)
    elif index_at == "neither":
        assert result == str(sibling)
    else:
        assert result == ""
        assert agent.last_agent_error() == "session_file_missing"


@pytest.mark.parametrize("first_turn", ["http"], indirect=True)
def test_http_first_turn_rejects_new_headerless_sibling_for_fresh_id(first_turn):
    sessions, run = first_turn

    def write():
        (sessions / "sibling.jsonl").write_text("answer\n", encoding="utf-8")

    assert run(write) == ""
    assert agent.last_agent_error() == "session_file_missing"
