"""JSONL conversion keeps measurements and user turns across sparse content blocks."""

from pathlib import Path

import pytest
from test_batch_analyze import batch_analyze
from test_batch_terminal_usage import record, write_session


@pytest.mark.parametrize(
    ("tail", "expected"),
    [
        ({"output_tokens": 9}, {"prompt_tokens": 120, "cached_tokens": 20, "completion_tokens": 9}),
        (
            {"input_tokens": 30, "cache_read_input_tokens": 0, "output_tokens": 0},
            {"prompt_tokens": 30, "cached_tokens": 0, "completion_tokens": 0},
        ),
        (
            {
                "input_tokens": None,
                "cache_read_input_tokens": False,
                "cache_creation_input_tokens": 5,
            },
            {"prompt_tokens": 125, "cached_tokens": 20, "completion_tokens": 1},
        ),
    ],
)
def test_claude_merges_latest_valid_counters(tmp_path: Path, tail: dict, expected: dict) -> None:
    path = write_session(
        tmp_path,
        [
            record(
                "answer", {"input_tokens": 100, "cache_read_input_tokens": 20, "output_tokens": 1}
            ),
            record([], tail),
            record("end", {"input_tokens": -1}),
        ],
    )
    steps = batch_analyze.jsonl_to_atif(path)["steps"]
    assert [step.get("metrics") for step in steps] == [None, expected, None]


def test_interleaved_messages_keep_separate_cache_counters(tmp_path: Path) -> None:
    path = write_session(
        tmp_path,
        [
            record([], {"cache_creation_input_tokens": 7}, "a"),
            record("other", {"input_tokens": 20, "cache_read_input_tokens": 4}, "b"),
            record("answer", {"input_tokens": 10}, "a"),
            record([], {"cache_read_input_tokens": 0}, "b"),
        ],
    )
    steps = batch_analyze.jsonl_to_atif(path)["steps"]
    assert len(steps) == 3
    assert [step.get("metrics") for step in steps if "metrics" in step] == [
        {"prompt_tokens": 17},
        {"prompt_tokens": 20, "cached_tokens": 0},
    ]


@pytest.mark.parametrize(
    ("agent", "identity"), [("qoder", "shared"), ("qoderwork", "shared"), ("claude-code", "")]
)
def test_independent_usage_stays_per_record(tmp_path: Path, agent: str, identity: str) -> None:
    path = write_session(
        tmp_path,
        [
            record("start", {"input_tokens": 100, "cache_read_input_tokens": 20}, identity),
            record([], {"cache_creation_input_tokens": 5}, identity),
            record([], {"output_tokens": 9}, identity),
            {"type": "runtime-config", "entrypoint": agent},
        ],
    )
    steps = batch_analyze.jsonl_to_atif(path)["steps"]
    assert [step["metrics"] for step in steps] == [
        {"prompt_tokens": 120, "cached_tokens": 20},
        {"extra": {"cache_creation_input_tokens": 5}},
        {"completion_tokens": 9},
    ]
    assert [step["step_id"] for step in steps] == [1, 2, 3]


def test_claude_merges_cache_only_snapshots_once_without_input(tmp_path: Path) -> None:
    path = write_session(
        tmp_path,
        [
            record([], {"cache_creation_input_tokens": 500}),
            record([], {"cache_creation_input_tokens": 0}),
            record([], {"output_tokens": 9}),
        ],
    )
    (step,) = batch_analyze.jsonl_to_atif(path)["steps"]
    assert step["metrics"] == {
        "completion_tokens": 9,
        "extra": {"cache_creation_input_tokens": 0},
    }


TIMESTAMP = "2026-01-01T00:00:01.123Z"
IMAGE = {"type": "image", "source": {"type": "url", "url": "https://example.invalid/chart.png"}}


def user(content: list) -> dict:
    return {"type": "user", "timestamp": TIMESTAMP, "message": {"content": content}}


@pytest.mark.parametrize(
    "block",
    [
        IMAGE,
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AQID"}},
        {"type": "image_url", "image_url": {"url": "https://example.invalid/chart.png"}},
        {"type": "input_image", "file_id": "file-123"},
    ],
)
def test_image_only_session(tmp_path: Path, block: dict) -> None:
    path = write_session(tmp_path, [user([block])])
    trajectory = batch_analyze.jsonl_to_atif(path)
    assert trajectory is not None
    (step,) = trajectory["steps"]
    assert (step["step_id"], step["source"], step["timestamp"]) == (1, "user", TIMESTAMP)
    assert isinstance(step["message"], str) and step["message"].strip()
    assert step["extra"] == {"image_count": 1, "image_types": [block["type"]]}


def test_image_and_orphan_result_before_assistant_reply(tmp_path: Path) -> None:
    result = {"type": "tool_result", "tool_use_id": "unknown", "content": "tool output"}
    path = write_session(
        tmp_path, [user([{"type": "text", "text": " "}, IMAGE, result]), record("reply", {})]
    )
    trajectory = batch_analyze.jsonl_to_atif(path)
    steps = trajectory["steps"]
    assert [(step["step_id"], step["source"]) for step in steps] == [(1, "user"), (2, "agent")]
    assert steps[0]["timestamp"] == TIMESTAMP
    assert steps[0]["observation"]["results"] == [
        {"source_call_id": "unknown", "content": "tool output"}
    ]
    assert "extra" not in trajectory


@pytest.mark.parametrize("text_type", ["text", "input_text"])
def test_text_with_images_keeps_text_and_image_metadata(tmp_path: Path, text_type: str) -> None:
    content = [
        IMAGE,
        {"type": text_type, "text": "Compare these"},
        {"type": "input_image", "file_id": "file-2"},
    ]
    path = write_session(tmp_path, [user(content)])
    (step,) = batch_analyze.jsonl_to_atif(path)["steps"]
    assert step["message"] == "Compare these"
    assert step["extra"] == {"image_count": 2, "image_types": ["image", "input_image"]}


def test_tool_result_image_belongs_only_to_tool_call(tmp_path: Path) -> None:
    call = {"type": "tool_use", "name": "inspect", "id": "tool-1", "input": {}}
    result = {"type": "tool_result", "tool_use_id": "tool-1", "content": [IMAGE]}
    path = write_session(tmp_path, [record([call], {}), user([result])])
    (step,) = batch_analyze.jsonl_to_atif(path)["steps"]
    assert step["source"] == "agent"
    assert step["observation"]["results"][0]["source_call_id"] == "tool-1"
    assert step["tool_calls"][0]["extra"]["result_timestamp"] == TIMESTAMP
