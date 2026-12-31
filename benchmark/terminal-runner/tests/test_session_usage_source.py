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

"""Verify the usage that reaches Harbor after a real adapter loop."""

import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

Trial = tuple[Path, Callable[..., dict[str, Any] | None]]


def usage(inputs: int, outputs: int) -> dict:
    counters = {"input": inputs, "output": outputs, "totalTokens": inputs + outputs}
    return {"type": "message", "message": {"role": "assistant", "usage": counters}}


def write_rows(path: Path, stamp: int, *rows: dict) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    os.utime(path, ns=(stamp, stamp))


@pytest.fixture
def trial(runner: Any) -> Trial:
    adapter = runner.OpenClawExternalAgent()
    adapter._profile_name = "trial"
    context = SimpleNamespace()
    execute = AsyncMock(return_value=SimpleNamespace(return_code=0))
    sessions = Path.home() / "recordings"
    sessions.mkdir(parents=True)

    def run(
        session_id: str | None = None, failed: bool = False
    ) -> dict[str, Any] | None:
        def reply(text: str) -> str:
            meta = {"agentMeta": {"sessionId": session_id}} if session_id else {}
            return json.dumps({"meta": meta, "payloads": [{"text": text}]})

        async def invoke(
            cmd: list[str], *args: Any, **kwargs: Any
        ) -> tuple[int, str, str]:
            # The runner reserves its own profile before invoking the CLI.
            if sessions.exists():
                profile = cmd[cmd.index("--profile") + 1]
                target = Path.home() / f".openclaw-{profile}" / "agents" / "main"
                sessions.rename(target / "sessions")
                return 0, reply("```bash\nprintf test\n```"), ""
            if failed:
                return 1, "", "provider offline"
            return 0, reply("TASK_COMPLETE"), ""

        adapter._run_openclaw = invoke
        task = adapter.run("fixture", SimpleNamespace(exec=execute), context)
        if failed:
            with pytest.raises(RuntimeError, match="provider offline"):
                asyncio.run(task)
        else:
            asyncio.run(task)
        execute.assert_awaited_once_with("printf test")
        assert context.metadata["exit_code"] == int(failed)
        assert context.metadata["iterations"] == 2
        return context.metadata.get("session_tokens")

    return sessions, run


@pytest.mark.parametrize("failed", [False, True])
def test_sidecar_does_not_hide_trial_rounds(trial: Trial, failed: bool) -> None:
    sessions, run = trial
    write_rows(sessions / "old.jsonl", 10, usage(90, 1))
    write_rows(sessions / "active.jsonl", 20, usage(8, 2), usage(13, 4))
    write_rows(
        sessions / "active.trajectory.jsonl",
        30,
        {"type": "run", "phase": "end", "sessionId": "active"},
    )
    report = run(failed=failed)
    assert report is not None
    assert report["session_file"] == "active.jsonl"
    assert report["num_rounds"] == 2
    assert report["total_input"] == 21
    assert report["total_output"] == 6
    assert report["total_tokens"] == 27
    assert [r["input_delta"] for r in report["rounds"]] == [8, 5]
    assert [r["cumulative"] for r in report["rounds"]] == [10, 27]


@pytest.mark.parametrize("kind", ["directory", "vanished"])
def test_non_file_cannot_break_completed_trial(trial: Trial, kind: str) -> None:
    sessions, run = trial
    write_rows(sessions / "active.jsonl", 20, usage(8, 2))
    extra = sessions / "other.jsonl"
    if kind == "directory":
        extra.mkdir()
    else:
        try:
            extra.symlink_to("missing")
        except OSError:
            pytest.skip("symlinks not available")
    report = run()
    assert report is not None and report["total_tokens"] == 10


@pytest.mark.parametrize("requested", ["active", "absent", None])
def test_empty_current_transcript_never_borrows_usage(
    trial: Trial, requested: str | None
) -> None:
    sessions, run = trial
    write_rows(sessions / "prior.jsonl", 10, usage(90, 1))
    write_rows(sessions / "active.jsonl", 20, {"type": "session", "id": "active"})
    write_rows(sessions / "active.trajectory.jsonl", 30, {"type": "run"})
    assert run(requested) is None


def test_newest_transcript_uses_the_recorded_timestamp_precision(trial: Trial) -> None:
    sessions, run = trial
    now = 1790000000000000000
    earlier = sessions / "a.jsonl"
    later = sessions / "b.jsonl"
    write_rows(earlier, now, usage(90, 1))
    write_rows(later, now + 1, usage(8, 2))
    if earlier.stat().st_mtime_ns == later.stat().st_mtime_ns:
        pytest.skip("filesystem rounds timestamps to the same instant")
    report = run()
    assert report is not None and report["session_file"] == "b.jsonl"


def test_known_id_still_wins_over_newer_transcript_and_trajectory(trial: Trial) -> None:
    sessions, run = trial
    write_rows(sessions / "active.jsonl", 10, usage(8, 2))
    write_rows(sessions / "other.jsonl", 20, usage(90, 1))
    write_rows(sessions / "other.trajectory.jsonl", 30, {"type": "run"})
    report = run("active")
    assert report is not None and report["total_tokens"] == 10


@pytest.mark.parametrize("failed", [False, True])
def test_rewritten_tool_result_counts_only_the_active_rounds(trial: Trial, failed: bool) -> None:
    sessions, run = trial
    result = {"type": "message", "parentId": "a", "message": {"role": "toolResult"}}
    write_rows(
        sessions / "active.jsonl",
        20,
        {"type": "session", "version": 3, "id": "active"},
        dict(usage(10, 2), id="a", parentId=None),
        dict(result, id="full"),
        dict(usage(11, 2), id="b", parentId="full"),
        # Shortening the first result replays the suffix with fresh IDs.
        dict(result, id="short"),
        dict(usage(11, 2), id="replayed", parentId="short"),
        {"type": "thinking_level_change", "id": "level", "parentId": "replayed"},
        dict(usage(11, 2), id="repeat", parentId="level"),
        dict(usage(8, 1), id="answer", parentId="repeat"),
    )
    report = run("active", failed=failed)
    assert report is not None
    assert report["num_rounds"] == 4
    assert report["total_input"] == 40
    assert report["total_output"] == 7
    assert report["total_tokens"] == 47
    assert [r["input_delta"] for r in report["rounds"]] == [10, 1, 0, -3]
    assert [r["cumulative"] for r in report["rounds"]] == [12, 25, 38, 47]


def test_non_assistant_leaf_does_not_borrow_an_abandoned_answer(trial: Trial) -> None:
    sessions, run = trial
    write_rows(
        sessions / "active.jsonl",
        20,
        {"type": "message", "id": "u", "parentId": None, "message": {"role": "user"}},
        dict(usage(10, 2), id="old", parentId="u"),
        {"type": "custom", "id": "leaf", "parentId": "u"},
    )
    assert run("active") is None


@pytest.mark.parametrize(
    "link",
    [
        {"id": "b", "parentId": "missing"},
        {"id": "b", "parentId": "b"},
        {"id": "a", "parentId": None},
        {"id": "b", "parentId": []},
        {"parentId": "a"},
        {"id": "b"},
    ],
)
def test_ambiguous_session_links_omit_usage(trial: Trial, link: dict) -> None:
    sessions, run = trial
    write_rows(
        sessions / "active.jsonl",
        20,
        dict(usage(10, 2), id="a", parentId=None),
        dict(usage(20, 3), **link),
    )
    assert run("active") is None


def test_one_file_two_sessions(trial: Trial) -> None:
    sessions, run = trial
    fixture = Path(__file__).resolve().parent / "fixtures" / "conflicting_session_headers.jsonl"
    (sessions / "active.jsonl").write_bytes(fixture.read_bytes())
    assert run("active") is None


def test_matching_filename_with_other_session_header_is_rejected(trial: Trial) -> None:
    sessions, run = trial
    write_rows(
        sessions / "active.jsonl",
        2_000_000_000,
        {"type": "session", "id": "other"},
        usage(8, 2),
    )
    assert run("active") is None


def test_repeated_same_session_header_still_reports_usage(trial: Trial) -> None:
    sessions, run = trial
    write_rows(
        sessions / "active.jsonl",
        2_000_000_000,
        {"type": "session", "id": "active"},
        usage(8, 2),
        {"type": "session", "id": "active"},
        usage(5, 1),
    )
    report = run("active")
    assert report is not None
    assert report["num_rounds"] == 2
    assert report["total_tokens"] == 16


@pytest.mark.parametrize("failed", [False, True])
def test_tied_latest_sessions_omit_ambiguous_usage(trial: Trial, failed: bool) -> None:
    sessions, run = trial
    write_rows(sessions / "old.jsonl", 10, usage(1, 1))
    write_rows(sessions / "a.jsonl", 20, usage(90, 1))
    write_rows(sessions / "b.jsonl", 20, usage(8, 2))
    assert run(failed=failed) is None


@pytest.mark.parametrize("known", [False, True])
def test_session_identity_or_newer_file_resolves_a_tie(trial: Trial, known: bool) -> None:
    sessions, run = trial
    write_rows(sessions / "a.jsonl", 10, usage(90, 1))
    write_rows(sessions / "b.jsonl", 10, usage(12, 1))
    write_rows(sessions / "c.jsonl", 10 if known else 20, usage(8, 2))
    report = run("c" if known else None)
    assert report is not None and report["total_tokens"] == 10
