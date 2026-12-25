"""UserAgent turn state and conversation share one recorded session snapshot."""

import builtins
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch):
    package = ModuleType("ce_runner")
    package.__path__ = [str(Path(__file__).parents[1] / "src/ce_runner")]
    monkeypatch.setitem(sys.modules, "ce_runner", package)
    # _common adjusts proxy variables on import. Isolate those changes.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    common_spec = importlib.util.spec_from_file_location(
        "ce_runner._common", Path(__file__).parents[1] / "src/ce_runner/_common.py"
    )
    common = importlib.util.module_from_spec(common_spec)
    monkeypatch.setitem(sys.modules, common_spec.name, common)
    common_spec.loader.exec_module(common)
    common.OPENCLAW_CONFIG = "unused"
    common.SESSIONS_DIR = "unused"
    common._agent_sessions_dir = lambda *args: "unused"
    common.load_task_yaml = lambda *args: {
        "user_agent": {"persona": "test", "max_rounds": 3}
    }
    warnings = []
    common.log = warnings.append
    path = Path(__file__).parents[1] / "src/ce_runner/agent.py"
    spec = importlib.util.spec_from_file_location("ce_runner.agent", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module, warnings


def message(role, content):
    return {"type": "message", "message": {"role": role, "content": content}}


def write_session(path: Path, rows: list) -> None:
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        [],
        7,
        {"type": "message", "message": None},
        message("assistant", [None, "bad", {"type": "text", "text": 42}]),
    ],
)
def test_bad_record_does_not_discard_later_conversation(agent, tmp_path: Path, invalid):
    module, warnings = agent
    path = tmp_path / "session.jsonl"
    write_session(
        path, [message("user", "before"), invalid, message("assistant", "after")]
    )
    assert module._build_conversation_for_user_agent(str(path)) == [
        {"role": "user", "text": "before"},
        {"role": "assistant", "text": "after"},
    ]
    assert warnings


def test_latest_plain_text_assistant_clears_previous_tool_state(agent, tmp_path: Path):
    module, _ = agent
    path = tmp_path / "session.jsonl"
    write_session(
        path,
        [
            message("assistant", [{"type": "toolCall", "name": "read"}]),
            message("assistant", "done"),
        ],
    )
    assert module._get_last_assistant_has_tool_calls(str(path)) is False


def test_bad_record_does_not_hide_later_tool_state(agent, tmp_path: Path):
    module, _ = agent
    path = tmp_path / "session.jsonl"
    write_session(
        path,
        [
            message("assistant", "before"),
            None,
            message("assistant", [{"type": "toolCall", "name": "read"}]),
        ],
    )
    assert module._get_last_assistant_has_tool_calls(str(path)) is True


def test_valid_text_blocks_and_tools_preserve_existing_projection(
    agent, tmp_path: Path
):
    module, _ = agent
    path = tmp_path / "session.jsonl"
    write_session(
        path,
        [
            message("user", [{"type": "text", "text": "first"}, {"type": "image"}]),
            message("toolResult", [{"type": "text", "text": "hidden"}]),
            message(
                "assistant",
                [
                    {"type": "text", "text": "one"},
                    {"type": "toolCall", "name": "read"},
                    {"type": "text", "text": "two"},
                ],
            ),
        ],
    )
    assert module._get_last_assistant_has_tool_calls(str(path)) is True
    assert module._build_conversation_for_user_agent(str(path)) == [
        {"role": "user", "text": "first"},
        {"role": "assistant", "text": "one\ntwo"},
    ]


def test_each_dialogue_round_reads_one_snapshot(agent, tmp_path: Path, monkeypatch):
    module, _ = agent
    path = tmp_path / "session.jsonl"
    write_session(path, [message("user", "question"), message("assistant", "answer")])
    original_open = builtins.open
    reads = []

    def opened(file, *args, **kwargs):
        if Path(file) == path:
            reads.append(file)
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", opened)
    monkeypatch.setattr(module, "run_agent", lambda *args, **kwargs: str(path))
    conversations = []
    monkeypatch.setattr(
        module,
        "_call_user_agent_llm",
        lambda cfg, persona, history: conversations.append(history),
    )
    assert module.run_agent_with_user_agent("id", "unused", 10, {}) == str(path)
    assert len(reads) == 1
    assert conversations == [
        [{"role": "user", "text": "question"}, {"role": "assistant", "text": "answer"}]
    ]


def test_no_user_agent_call_for_in_progress_snapshot(
    agent, tmp_path: Path, monkeypatch
):
    module, _ = agent
    path = tmp_path / "session.jsonl"
    write_session(path, [message("assistant", [{"type": "toolCall", "name": "read"}])])
    monkeypatch.setattr(module, "run_agent", lambda *args, **kwargs: str(path))
    monkeypatch.setattr(
        module,
        "_call_user_agent_llm",
        lambda *args: pytest.fail("tool work is still in progress"),
    )
    assert module.run_agent_with_user_agent("id", "unused", 10, {}) == str(path)


def test_unreadable_session_keeps_empty_defaults_with_diagnostic(agent, tmp_path: Path):
    module, warnings = agent
    path = tmp_path / "missing.jsonl"
    assert module._build_conversation_for_user_agent(str(path)) == []
    assert module._get_last_assistant_has_tool_calls(str(path)) is None
    assert any("missing.jsonl" in item for item in warnings)


def test_malformed_blocks_retain_valid_text_and_tool_evidence(agent, tmp_path: Path):
    module, warnings = agent
    path = tmp_path / "session.jsonl"
    write_session(
        path,
        [
            message(
                "assistant",
                [
                    None,
                    {"type": "text", "text": "usable"},
                    {"type": "text", "text": 42},
                    {"type": "toolCall", "name": "read"},
                ],
            )
        ],
    )
    assert module._get_last_assistant_has_tool_calls(str(path)) is True
    assert module._build_conversation_for_user_agent(str(path)) == [
        {"role": "assistant", "text": "usable"}
    ]
    assert len(warnings) == 2  # One warning per read, rather than per malformed block.


def test_invalid_content_does_not_clear_known_in_progress_state(agent, tmp_path: Path):
    module, _ = agent
    path = tmp_path / "session.jsonl"
    write_session(
        path,
        [
            message("assistant", [{"type": "toolCall", "name": "read"}]),
            message("assistant", [None]),
        ],
    )
    assert module._get_last_assistant_has_tool_calls(str(path)) is True


@pytest.mark.parametrize("reason", ["aborted", "error"])
def test_latest_failure_is_reported_until_successful_retry(agent, tmp_path, reason):
    module, _ = agent
    path = tmp_path / "session.jsonl"
    failure = message("assistant", "partial")
    failure["message"]["stopReason"] = reason
    rows = [message("user", "hi"), failure]
    write_session(path, rows)
    with pytest.raises(module.session_order.FailedTurn, match=reason):
        module._read_user_agent_session(str(path))
    write_session(path, [*rows, message("assistant", "ok")])
    assert module._read_user_agent_session(str(path)) == (
        False,
        [{"role": "user", "text": "hi"}, {"role": "assistant", "text": "ok"}],
    )


def test_snapshot_follows_active_branch_through_tool_results(agent, tmp_path: Path):
    module, _ = agent
    path = tmp_path / "branched.jsonl"
    rows = [
        dict(message("user", "question"), id="q", parentId=None),
        dict(message("assistant", [{"type": "toolCall"}]), id="old", parentId="q"),
        dict(message("toolResult", "internal"), id="tool", parentId="q"),
        dict(message("assistant", "answer"), id="a", parentId="tool"),
    ]
    write_session(path, rows)
    assert module._read_user_agent_session(str(path)) == (
        False,
        [{"role": "user", "text": "question"}, {"role": "assistant", "text": "answer"}],
    )
    rows[-1]["parentId"] = "missing"
    write_session(path, rows)
    assert module._read_user_agent_session(str(path)) == (None, [])
