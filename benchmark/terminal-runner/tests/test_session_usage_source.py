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


def test_named_transcript_rejects_a_different_session_id(trial: Trial) -> None:
    sessions, run = trial
    write_rows(
        sessions / "active.jsonl", 10, {"type": "session", "id": "Active"}, usage(90, 1)
    )
    assert run("active") is None


def test_duplicate_header_id_cannot_mask_a_different_session(trial: Trial) -> None:
    sessions, run = trial
    (sessions / "active.jsonl").write_text(
        '{"type":"session","id":"other","id":"active"}\n' + json.dumps(usage(90, 1)),
        encoding="utf-8",
    )
    assert run("active") is None


@pytest.mark.parametrize("requested", ["active", None])
@pytest.mark.parametrize("failed", [False, True])
def test_mixed_session_headers_omit_usage_without_fallback(
    trial: Trial, requested: str | None, failed: bool
) -> None:
    sessions, run = trial
    write_rows(sessions / "old.jsonl", 1_000_000_000, usage(30, 2))
    write_rows(
        sessions / "active.jsonl",
        2_000_000_000,
        {"type": "session", "id": "active"},
        usage(8, 2),
        {"type": "session", "id": "other"},
        usage(90, 1),
    )
    assert run(requested, failed=failed) is None


@pytest.mark.parametrize("requested", ["active", None])
def test_repeated_matching_session_header_preserves_usage(
    trial: Trial, requested: str | None
) -> None:
    sessions, run = trial
    write_rows(
        sessions / "active.jsonl",
        10,
        {"type": "session", "id": "active"},
        usage(8, 2),
        {"type": "session", "id": " active "},
        usage(13, 4),
    )
    report = run(requested)
    assert report is not None and report["total_tokens"] == 27
    assert [r["input_delta"] for r in report["rounds"]] == [8, 5]
