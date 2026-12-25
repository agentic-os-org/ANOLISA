# SPDX-License-Identifier: Apache-2.0
"""The repetition guard should retain distinct answers in mixed-script replies."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from ce_runner import agent


@pytest.mark.parametrize(
    ("replies", "forwarded"),
    [
        (["10份", "20份", "30份"], 3),
        (["选A组", "选B组", "选C组"], 3),
        (["10份", "10份", "10份"], 2),
    ],
)
def test_dialogue_repetition_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replies: list[str], forwarded: int
) -> None:
    task = tmp_path / "task.yaml"
    task.write_text("user_agent:\n  enabled: true\n  max_rounds: 3\n", encoding="utf-8")
    session = tmp_path / "session.jsonl"
    session.write_text(
        '{"type":"message","message":{"role":"assistant","content":"Which group?"}}\n',
        encoding="utf-8",
    )

    def record_turn(session_id, message, *args, **kwargs):
        # Repeated answers still count when the follow-up was recorded.
        with session.open("a", encoding="utf-8") as stream:
            for role, text in [("user", message), ("assistant", "Which group?")]:
                msg = {"role": role, "content": text}
                stream.write(json.dumps({"type": "message", "message": msg}) + "\n")
        return str(session)

    followup = Mock(side_effect=record_turn)
    monkeypatch.setattr(agent, "run_agent", Mock(return_value=str(session)))
    monkeypatch.setattr(agent, "_call_user_agent_llm", Mock(side_effect=replies))
    monkeypatch.setattr(agent, "_run_agent_continue", followup)

    progress = agent.DialogueProgress()
    agent.run_agent_with_user_agent("trial", str(task), 10, {}, progress=progress)

    assert progress.rounds == forwarded
    assert [call.args[1] for call in followup.call_args_list] == [
        f"[user_agent]\n{reply}" for reply in replies[:forwarded]
    ]


def test_tokenize_respects_run_boundaries() -> None:
    assert agent._tokenize("选A组") == {"选", "a", "组"}
    assert agent._tokenize("上海站") == {"上海", "海站"}
    assert agent._tokenize("Route A-12") == {"route", "a-12"}
