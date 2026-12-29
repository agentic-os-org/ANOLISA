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

"""Test session to trace conversion logic.

Covers:
- Basic message conversion (user/assistant/toolResult)
- toolCall argument parsing (dict/JSON string/kwargs wrapper)
- mcporter virtual tool_dispatch extraction
- Timestamp normalization (Z suffix handling)
- trace_start event completeness
- trace_end event fields (scores/tokens/timing)
- audit_data fetching (success/failure/partial)
- Edge cases (empty session/invalid JSON/missing timestamp)

Task type coverage:
- T tasks: standard tool_dispatch + audit_snapshot
- M tasks: + image content blocks (base64 data URI)
- C tasks: multi-turn user messages ([user_agent] prefix)
"""

import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))


class TestMessageConversion:
    """Test basic message conversion."""

    def test_convert_user_message(self, tmp_path):
        """Convert user message with text content."""
        from ce_runner.session_trace_converter import convert_session_to_trace
        
        # Create session file
        session_file = tmp_path / "session.jsonl"
        session_file.write_text(
            '{"type": "message", "timestamp": "2024-01-15T10:00:00.000Z", '
            '"message": {"role": "user", "content": [{"type": "text", "text": "Hello"}]}}\n'
        )
        
        # Create task yaml
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T001\nservices: []\ntools: []\n")
        
        output_file = tmp_path / "output.jsonl"
        from ce_runner._common import load_task_yaml

        task = load_task_yaml(str(task_yaml))

        result = convert_session_to_trace(str(session_file), task, str(output_file))
        
        assert output_file.exists()
        events = [json.loads(line) for line in output_file.read_text().strip().split('\n')]
        
        # Check user message converted
        user_events = [e for e in events if e.get("message", {}).get("role") == "user"]
        assert len(user_events) > 0

    def test_convert_assistant_message_with_tool(self, tmp_path):
        """Convert assistant message with tool call."""
        from ce_runner.session_trace_converter import convert_session_to_trace
        
        session_file = tmp_path / "session.jsonl"
        session_file.write_text(
            '{"type": "message", "timestamp": "2024-01-15T10:00:05.000Z", '
            '"message": {"role": "assistant", '
            '"content": [{"type": "text", "text": "Using tool"}, '
            '{"type": "toolCall", "id": "tool_001", "name": "test_tool", '
            '"arguments": {"param1": "value1"}}], '
            '"usage": {"input": 100, "output": 50}}}\n'
        )
        
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T001\nservices: []\ntools: []\n")
        
        output_file = tmp_path / "output.jsonl"
        from ce_runner._common import load_task_yaml

        task = load_task_yaml(str(task_yaml))

        convert_session_to_trace(str(session_file), task, str(output_file))
        
        events = [json.loads(line) for line in output_file.read_text().strip().split('\n')]
        assistant_events = [e for e in events if e.get("message", {}).get("role") == "assistant"]
        assert len(assistant_events) > 0
        
        # Check tool_use block
        content = assistant_events[0]["message"]["content"]
        tool_use_blocks = [c for c in content if c.get("type") == "tool_use"]
        assert len(tool_use_blocks) > 0
        assert tool_use_blocks[0]["name"] == "test_tool"


@pytest.mark.parametrize("role", ["user", "assistant", "toolResult"])
def test_string_content_matches_text_block(tmp_path, role):
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    output = tmp_path / "trace.jsonl"
    text = "你好\nsecond line"

    def convert(content):
        message = {"role": role, "content": content, "toolCallId": "call-1"}
        session.write_text(json.dumps({"type": "message", "message": message}))
        convert_session_to_trace(str(session), {"task_id": "T001"}, str(output))
        events = [
            json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()
        ]
        body = next(e["message"] for e in events if e["type"] == "message")
        return body, events[-1]["final_text"]

    expected = convert([{"type": "text", "text": text}])
    assert convert(text) == expected
    if role == "assistant":
        assert expected[1] == text


class TestToolCallParsing:
    """Test toolCall argument parsing."""

    def test_parse_dict_arguments(self):
        """Parse direct dict arguments."""
        from ce_runner.session_trace_converter import parse_openclaw_arguments
        
        args = {"query": "test", "limit": 10}
        result = parse_openclaw_arguments(args)
        assert result == args

    def test_parse_json_string_arguments(self):
        """Parse JSON string arguments."""
        from ce_runner.session_trace_converter import parse_openclaw_arguments
        
        args = '{"query": "test", "limit": 10}'
        result = parse_openclaw_arguments(args)
        assert result["query"] == "test"
        assert result["limit"] == 10

    def test_parse_kwargs_wrapper(self):
        """Parse kwargs wrapper format."""
        from ce_runner.session_trace_converter import parse_openclaw_arguments
        
        args = {"kwargs": '{"param1": "value1"}'}
        result = parse_openclaw_arguments(args)
        assert result["param1"] == "value1"


class TestTimestampNormalization:
    """Test timestamp normalization."""

    def test_normalize_z_suffix(self):
        """Convert Z suffix to +00:00."""
        from ce_runner.session_trace_converter import normalize_timestamp
        
        assert normalize_timestamp("2024-01-15T10:00:00.000Z") == "2024-01-15T10:00:00.000+00:00"

    def test_no_change_for_valid_offset(self):
        """Don't modify timestamps with valid offset."""
        from ce_runner.session_trace_converter import normalize_timestamp
        
        ts = "2024-01-15T10:00:00.000+08:00"
        assert normalize_timestamp(ts) == ts


class TestTraceEvents:
    """Test trace event structure."""

    def test_trace_start_event(self, tmp_path):
        """Verify trace_start event completeness."""
        from ce_runner.session_trace_converter import convert_session_to_trace
        
        session_file = tmp_path / "session.jsonl"
        session_file.write_text(
            '{"type": "message", "timestamp": "2024-01-15T10:00:00.000Z", '
            '"message": {"role": "user", "content": []}}\n'
        )
        
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: M001\nservices: []\ntools: []\n")
        
        output_file = tmp_path / "output.jsonl"
        from ce_runner._common import load_task_yaml

        task = load_task_yaml(str(task_yaml))

        convert_session_to_trace(str(session_file), task, str(output_file))
        
        events = [json.loads(line) for line in output_file.read_text().strip().split('\n')]
        trace_start = events[0]
        
        assert trace_start["type"] == "trace_start"
        assert "trace_id" in trace_start
        assert "timestamp" in trace_start

    def test_trace_end_event_fields(self, tmp_path):
        """Verify trace_end event has all required fields."""
        from ce_runner.session_trace_converter import convert_session_to_trace
        
        session_file = tmp_path / "session.jsonl"
        session_file.write_text(
            '{"type": "message", "timestamp": "2024-01-15T10:00:00.000Z", '
            '"message": {"role": "user", "content": []}}\n'
            '{"type": "message", "timestamp": "2024-01-15T10:00:05.000Z", '
            '"message": {"role": "assistant", "content": [], '
            '"usage": {"input": 100, "output": 50}, "stopReason": "endTurn"}}\n'
        )
        
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T001\nservices: []\ntools: []\n")
        
        output_file = tmp_path / "output.jsonl"
        from ce_runner._common import load_task_yaml

        task = load_task_yaml(str(task_yaml))

        result = convert_session_to_trace(str(session_file), task, str(output_file))
        
        events = [json.loads(line) for line in output_file.read_text().strip().split('\n')]
        trace_end = events[-1]
        
        assert trace_end["type"] == "trace_end"
        assert "task_score" in trace_end
        assert "scores" in trace_end
        assert "wall_time_s" in trace_end
        assert "total_turns" in trace_end


class TestMultimodalContent:
    """Test multimodal content conversion (M tasks)."""

    def test_convert_image_content(self, tmp_path):
        """Convert image content block with base64 data."""
        from ce_runner.session_trace_converter import convert_session_to_trace

        session_file = tmp_path / "session.jsonl"
        session_file.write_text(
            '{"type": "message", "timestamp": "2024-01-15T10:00:00.000Z", '
            '"message": {"role": "user", '
            '"content": [{"type": "text", "text": "Describe this image"}, '
            '{"type": "image", "data": "iVBORw0KGgo=", '
            '"mime_type": "image/png"}]}}\n'
        )

        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: M001\nservices: []\ntools: []\n")

        output_file = tmp_path / "output.jsonl"
        from ce_runner._common import load_task_yaml

        task = load_task_yaml(str(task_yaml))

        convert_session_to_trace(str(session_file), task, str(output_file))

        events = [
            json.loads(line) for line in output_file.read_text().strip().split("\n")
        ]
        user_events = [e for e in events if e.get("message", {}).get("role") == "user"]

        assert len(user_events) == 1
        content = user_events[0]["message"]["content"]
        (image,) = [c for c in content if c.get("type") == "image"]
        assert image["data"] == "iVBORw0KGgo="
        (load,) = [event for event in events if event["type"] == "media_load"]
        assert load["mime_type"] == "image/png"


def _convert_images(tmp_path, *rows):
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    session.write_text("".join(json.dumps(row) + "\n" for row in rows))
    trace = tmp_path / "trace.jsonl"
    task = {"task_id": "M100", "prompt": {"attachments": ["declared.jpg"]}}
    convert_session_to_trace(str(session), task, str(trace), preloaded_audit_data={})
    return [json.loads(line) for line in trace.read_text().splitlines()]


def _image_turn(second, *blocks, role="user"):
    return {
        "type": "message",
        "timestamp": f"2026-01-01T00:00:0{second}Z",
        "message": {"role": role, "content": list(blocks)},
    }


@pytest.mark.parametrize("reverse", [False, True])
def test_prompt_images_have_native_load_evidence(tmp_path, reverse):
    image = {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"}
    second = dict(image, source_path="plot.png")
    prompt = _image_turn(1, {"type": "text", "text": "Compare"}, image, second)
    answer = _image_turn(2, {"type": "text", "text": "Same"}, role="assistant")
    rows = [answer, prompt] if reverse else [prompt, answer]
    events = _convert_images(tmp_path, *rows)
    assert [e["type"] for e in events[:4]] == [
        "trace_start",
        "media_load",
        "media_load",
        "message",
    ]
    user = events[3]
    assert user["message"]["content"][1]["data"] == image["data"]
    expected = {
        "type": "media_load",
        "trace_id": events[0]["trace_id"],
        "timestamp": user["timestamp"],
        "modality": "image",
        "mime_type": "image/png",
        "source_path": "",
        "size_bytes": 8,
        "sha256": hashlib.sha256(b"\x89PNG\r\n\x1a\n").hexdigest(),
        "status": "loaded",
    }
    assert [e for e in events if e["type"] == "media_load"] == [
        expected,
        dict(expected, source_path="plot.png"),
    ]


def test_only_loaded_images_in_the_active_prompt_count(tmp_path):
    image = {"type": "image", "data": "iVBORw0KGgo=", "mime_type": "image/png"}
    prompt = _image_turn(
        1,
        {"type": "text", "text": "Describe"},
        dict(image, data=""),
        dict(image, data="invalid!"),
        dict(image, mime_type="text/plain"),
    )
    reply = _image_turn(4, {"type": "text", "text": "Done"}, role="assistant")
    rows = [
        dict(_image_turn(0, image), id="old", parentId=None),
        dict(prompt, id="new", parentId=None),
        dict(_image_turn(2, image, role="assistant"), id="answer", parentId="new"),
        dict(_image_turn(3, image), id="later", parentId="answer"),
        dict(reply, id="end", parentId="later"),
    ]
    events = _convert_images(tmp_path, *rows)
    assert not any(e["type"] == "media_load" for e in events)
    assert len([e for e in events if e["type"] == "message"]) == 4


@pytest.mark.parametrize(
    ("with_text", "image_count"), [(True, 0), (True, 1), (False, 1), (True, 2)]
)
def test_tool_result_images_survive_conversion(tmp_path, with_text, image_count):
    png = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42"
        "YAAAAASUVORK5CYII="
    )
    frames = [
        {"type": "image", "data": png, "mimeType": "image/png"},
        {
            "type": "image",
            "data": png,
            "mime_type": "image/png",
            "source_path": "preview.png",
        },
    ]
    text = [{"type": "text", "text": "Screenshot ready"}] if with_text else []
    call = _image_turn(
        1,
        {
            "type": "toolCall",
            "id": "call-1",
            "name": "BrowserScreenshot",
            "arguments": {},
        },
        role="assistant",
    )
    result = _image_turn(2, *frames[:image_count], *text, role="toolResult")
    result["message"].update(toolCallId="call-1", toolName="BrowserScreenshot")
    answer = _image_turn(3, {"type": "text", "text": "Done"}, role="assistant")

    events = _convert_images(tmp_path, call, result, answer)
    (user,) = [
        e["message"] for e in events if e.get("message", {}).get("role") == "user"
    ]
    tool_result, *images = user["content"]
    assert tool_result == {
        "type": "tool_result",
        "tool_use_id": "call-1",
        "content": text or [{"type": "text", "text": ""}],
        "is_error": False,
    }
    assert images == [
        {"type": "image", "data": png, "mime_type": "image/png", "source_path": source}
        for source in (None, "preview.png")[:image_count]
    ]
    (dispatch,) = [e for e in events if e["type"] == "tool_dispatch"]
    assert dispatch["response_status"] == 200
    assert dispatch["response_body"] == ("Screenshot ready" if with_text else "")
    assert not any(e["type"] == "media_load" for e in events)
    assert events[-1]["final_text"] == "Done"


def test_leading_tool_result_image_is_not_prompt_media(tmp_path):
    image = {"type": "image", "data": "iVBORw0KGgo=", "mime_type": "image/png"}
    result = _image_turn(1, image, role="toolResult")
    answer = _image_turn(2, {"type": "text", "text": "Done"}, role="assistant")
    events = _convert_images(tmp_path, result, answer)

    assert not any(e["type"] == "media_load" for e in events)
    blocks = events[1]["message"]["content"]
    assert [block["type"] for block in blocks] == ["tool_result", "image"]
    assert blocks[1]["data"] == image["data"]


class TestUserAgentMessages:
    """Test UserAgent multi-turn messages (C tasks)."""

    def test_convert_user_agent_messages(self, tmp_path):
        """Convert multi-turn conversation with [user_agent] prefix."""
        from ce_runner.session_trace_converter import convert_session_to_trace

        session_file = tmp_path / "session.jsonl"
        session_file.write_text(
            '{"type": "message", "timestamp": "2024-01-15T10:00:00.000Z", '
            '"message": {"role": "user", "content": [{"type": "text", "text": "Question"}]}}\n'
            '{"type": "message", "timestamp": "2024-01-15T10:00:05.000Z", '
            '"message": {"role": "assistant", "content": [{"type": "text", "text": "Answer"}]}}\n'
            '{"type": "message", "timestamp": "2024-01-15T10:00:10.000Z", '
            '"message": {"role": "user", "content": [{"type": "text", "text": "[user_agent]\\nFollow-up"}]}}\n'
        )

        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: C01\nservices: []\ntools: []\n")

        output_file = tmp_path / "output.jsonl"
        from ce_runner._common import load_task_yaml

        task = load_task_yaml(str(task_yaml))

        with pytest.raises(ValueError, match="unanswered"):
            convert_session_to_trace(str(session_file), task, str(output_file))
        assert not output_file.exists()

        with session_file.open("a", encoding="utf-8") as stream:
            stream.write(
                '{"type":"message","timestamp":"2024-01-15T10:00:12.000Z",'
                '"message":{"role":"assistant","content":"Updated"}}\n'
            )
        convert_session_to_trace(str(session_file), task, str(output_file))
        assert output_file.exists()
        events = [json.loads(line) for line in output_file.read_text().splitlines()]
        assert events[-1]["final_text"] == "Updated"
        user_events = [e for e in events if e.get("message", {}).get("role") == "user"]
        assert len(user_events) == 2  # Initial + follow-up


@pytest.mark.parametrize(
    "prefix",
    [
        "[Wed 2026-05-27 11:09 GMT+8] ",
        "[Thu 2026-01-15 12:00 UTC] ",
        "[Thu 2026-01-15 07:00 PST] ",
        "[Thu 2026-01-15 12:00 GMT] ",
        "[Thu 2026-01-15 17:45 GMT+5:45] ",
        "[Thu 2026-01-15 12:00 BST] ",
    ],
)
def test_strip_compact_gateway_timestamp_prefixes(prefix):
    from ce_runner.session_trace_converter import strip_timestamp_prefix

    assert strip_timestamp_prefix(prefix + "[user_agent]\nUse the second one.") == (
        "[user_agent]\nUse the second one."
    )


@pytest.mark.parametrize(
    "text",
    [
        "[Thu 2026-01-15 12:00 Meeting]\nKeep this label",
        "[Thu 2026-01-15 12:00 UTC-ish]\nKeep this label",
        "[Note 2026-01-15 12:00 UTC]\nKeep this label",
    ],
)
def test_strip_timestamp_prefix_preserves_other_bracketed_text(text):
    from ce_runner.session_trace_converter import strip_timestamp_prefix

    assert strip_timestamp_prefix(text) == text


@pytest.mark.parametrize(
    "prefix",
    ["[Thu 2026-01-15 20:00 GMT+8] ", "[Thu 2026-01-15 12:00 UTC] "],
)
def test_compact_timezone_prefix_keeps_the_dialogue_round(tmp_path, prefix):
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    rows = [
        {"type": "message", "timestamp": "2026-01-15T12:00:00Z", "message": {"role": "user", "content": "Start"}},
        {"type": "message", "timestamp": "2026-01-15T12:00:01Z", "message": {"role": "assistant", "content": "Which one?"}},
        {"type": "message", "timestamp": "2026-01-15T12:00:02Z", "message": {"role": "user", "content": prefix + "[user_agent]\nUse the second one."}},
        {"type": "message", "timestamp": "2026-01-15T12:00:03Z", "message": {"role": "assistant", "content": "Done"}},
    ]
    session.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    trace = tmp_path / "trace.jsonl"
    task = {"task_id": "C11", "user_agent": {"enabled": True, "max_rounds": 2}}

    convert_session_to_trace(str(session), task, str(trace))

    events = [json.loads(line) for line in trace.read_text().splitlines()]
    end = events[-1]
    assert end["user_agent_rounds"] == 1
    user_texts = [
        block["text"]
        for event in events
        if event.get("message", {}).get("role") == "user"
        for block in event["message"].get("content", [])
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    assert "[user_agent]\nUse the second one." in user_texts


class TestEdgeCases:
    """Test edge cases and error handling."""

    def test_empty_session(self, tmp_path):
        """Handle empty session file."""
        from ce_runner.session_trace_converter import convert_session_to_trace
        
        session_file = tmp_path / "session.jsonl"
        session_file.write_text("")
        
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T001\nservices: []\ntools: []\n")
        
        output_file = tmp_path / "output.jsonl"
        from ce_runner._common import load_task_yaml

        task = load_task_yaml(str(task_yaml))

        result = convert_session_to_trace(str(session_file), task, str(output_file))
        
        # Should still create trace with start/end events
        assert output_file.exists()
        events = [json.loads(line) for line in output_file.read_text().strip().split('\n')]
        assert len(events) >= 2  # At least trace_start and trace_end

    def test_invalid_json_lines(self, tmp_path):
        """Skip invalid JSON lines."""
        from ce_runner.session_trace_converter import convert_session_to_trace
        
        session_file = tmp_path / "session.jsonl"
        session_file.write_text(
            "invalid json line\n"
            '{"type": "message", "timestamp": "2024-01-15T10:00:00.000Z", '
            '"message": {"role": "user", "content": []}}\n'
            "another invalid line\n"
        )
        
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T001\nservices: []\ntools: []\n")
        
        output_file = tmp_path / "output.jsonl"
        from ce_runner._common import load_task_yaml

        task = load_task_yaml(str(task_yaml))

        result = convert_session_to_trace(str(session_file), task, str(output_file))
        
        assert output_file.exists()


class TestTokenConsistency:
    """Ensure token usage stats are preserved 1:1 from session to trace.

    Guarantees that for every trial we keep two consistent records:
      - openclaw session.jsonl:  message.usage.input / .output / .totalTokens
      - ce-runner trace.jsonl:   per-message usage.input_tokens / .output_tokens
                                  and trace_end.model_input_tokens / .model_output_tokens
    """

    @staticmethod
    def _assistant_msg(ts, input_tok, output_tok, cache_read=0, cache_write=0):
        msg = {
            "type": "message",
            "timestamp": ts,
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": f"reply@{ts}"}],
                "usage": {
                    "input": input_tok,
                    "output": output_tok,
                    "cacheRead": cache_read,
                    "cacheWrite": cache_write,
                    "totalTokens": input_tok + output_tok,
                },
                "stopReason": "endTurn",
            },
        }
        return json.dumps(msg) + "\n"

    @staticmethod
    def _user_msg(ts, text="hi"):
        msg = {
            "type": "message",
            "timestamp": ts,
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": text}],
            },
        }
        return json.dumps(msg) + "\n"

    def _run(self, tmp_path, lines):
        from ce_runner._common import load_task_yaml
        from ce_runner.session_trace_converter import convert_session_to_trace

        session_file = tmp_path / "session.jsonl"
        session_file.write_text("".join(lines), encoding="utf-8")
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T001\nservices: []\ntools: []\n")
        task = load_task_yaml(str(task_yaml))
        output_file = tmp_path / "output.jsonl"
        convert_session_to_trace(str(session_file), task, str(output_file))
        return [json.loads(l) for l in output_file.read_text().splitlines() if l]

    def test_per_turn_tokens_match(self, tmp_path):
        """Each assistant message in trace carries the exact input/output from session."""
        turns = [(5688, 625), (6150, 2206), (8182, 111), (9230, 698)]
        lines = [self._user_msg("2024-01-15T10:00:00.000Z", "go")]
        for i, (in_tok, out_tok) in enumerate(turns):
            ts = f"2024-01-15T10:00:{(i + 1) * 5:02d}.000Z"
            lines.append(self._assistant_msg(ts, in_tok, out_tok))
        events = self._run(tmp_path, lines)

        assistant_events = [
            e for e in events
            if e.get("type") == "message"
            and e.get("message", {}).get("role") == "assistant"
        ]
        assert len(assistant_events) == len(turns)
        for ev, (in_tok, out_tok) in zip(assistant_events, turns):
            assert ev["usage"]["input_tokens"] == in_tok
            assert ev["usage"]["output_tokens"] == out_tok

    def test_trace_end_totals_match_session_sum(self, tmp_path):
        """trace_end aggregates equal sum of per-turn session usage."""
        turns = [(5688, 625), (6150, 2206), (8182, 111), (9230, 698),
                 (9507, 2810), (12260, 83), (13532, 694)]
        lines = [self._user_msg("2024-01-15T10:00:00.000Z", "go")]
        for i, (in_tok, out_tok) in enumerate(turns):
            ts = f"2024-01-15T10:00:{(i + 1) * 5:02d}.000Z"
            lines.append(self._assistant_msg(ts, in_tok, out_tok))
        events = self._run(tmp_path, lines)

        in_sum = sum(t[0] for t in turns)
        out_sum = sum(t[1] for t in turns)
        trace_end = next(e for e in events if e.get("type") == "trace_end")
        assert trace_end["model_input_tokens"] == in_sum
        assert trace_end["model_output_tokens"] == out_sum
        assert trace_end["input_tokens"] == in_sum
        assert trace_end["output_tokens"] == out_sum
        assert trace_end["total_tokens"] == in_sum + out_sum

    def test_first_assistant_usage_after_bom(self, tmp_path):
        ts = "2024-01-15T10:00:00.000Z"
        events = self._run(tmp_path, ["\ufeff" + self._assistant_msg(ts, 13, 7)])
        end = events[-1]
        assert end["final_text"] == f"reply@{ts}"
        assert (end["model_input_tokens"], end["model_output_tokens"]) == (13, 7)

    def test_zero_token_session(self, tmp_path):
        """A session with no assistant turns yields zero totals (and no NaN)."""
        events = self._run(tmp_path, [self._user_msg("2024-01-15T10:00:00.000Z")])
        trace_end = next(e for e in events if e.get("type") == "trace_end")
        assert trace_end["model_input_tokens"] == 0
        assert trace_end["model_output_tokens"] == 0
        assert trace_end["total_tokens"] == 0

    def test_cache_tokens_do_not_corrupt_totals(self, tmp_path):
        """Non-zero cacheRead/cacheWrite must not leak into input/output sums.

        The current trace schema does not surface cache fields, but we lock in
        the invariant that input/output_tokens stay equal to session.usage.input
        and .output regardless of cache values.
        """
        lines = [
            self._user_msg("2024-01-15T10:00:00.000Z"),
            self._assistant_msg(
                "2024-01-15T10:00:05.000Z",
                input_tok=1000,
                output_tok=200,
                cache_read=4096,
                cache_write=8192,
            ),
        ]
        events = self._run(tmp_path, lines)
        assistant = next(
            e for e in events
            if e.get("type") == "message"
            and e.get("message", {}).get("role") == "assistant"
        )
        assert assistant["usage"]["input_tokens"] == 1000
        assert assistant["usage"]["output_tokens"] == 200

        trace_end = next(e for e in events if e.get("type") == "trace_end")
        assert trace_end["model_input_tokens"] == 1000
        assert trace_end["model_output_tokens"] == 200
        assert trace_end["total_tokens"] == 1200


class TestMcporterDispatchStatus:
    """The virtual mcporter tool_dispatch status must reflect real failures only.

    claw-eval's AbstractGrader.compute_robustness counts status >= 400 as an
    error, so a successful MCP call mis-recorded as 500 halves robustness.
    """

    def _convert(self, tmp_path, result_body, is_error=False):
        from ce_runner.session_trace_converter import convert_session_to_trace
        from ce_runner._common import load_task_yaml

        session_file = tmp_path / "session.jsonl"
        lines = [
            {
                "type": "message",
                "timestamp": "2024-01-15T10:00:05.000Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "toolCall",
                            "id": "tool_mcp_1",
                            "name": "exec",
                            "arguments": {
                                "command": (
                                    "mcporter call --config /tmp/mcp.json "
                                    "claw-eval-mock search foo"
                                )
                            },
                        }
                    ],
                },
            },
            {
                "type": "message",
                "timestamp": "2024-01-15T10:00:06.000Z",
                "message": {
                    "role": "toolResult",
                    "toolName": "exec",
                    "toolCallId": "tool_mcp_1",
                    "isError": is_error,
                    "content": [{"type": "text", "text": result_body}],
                },
            },
        ]
        session_file.write_text(
            "".join(json.dumps(line) + "\n" for line in lines)
        )

        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T001\nservices: []\ntools:\n  - name: search\n")
        task = load_task_yaml(str(task_yaml))

        output_file = tmp_path / "output.jsonl"
        convert_session_to_trace(str(session_file), task, str(output_file))
        return [
            json.loads(line)
            for line in output_file.read_text().strip().split("\n")
            if line.strip()
        ]

    @staticmethod
    def _virtual_dispatch(events):
        matches = [
            e for e in events
            if e.get("tool_use_id") == "mcporter_tool_mcp_1"
        ]
        assert len(matches) == 1, matches
        return matches[0]

    def test_unknown_substring_in_success_body_stays_200(self, tmp_path):
        """A body containing "unknown" is not an mcporter error marker."""
        events = self._convert(tmp_path, '{"from": "unknown@example.com"}')

        dispatch = self._virtual_dispatch(events)
        assert dispatch["tool_name"] == "search"
        assert dispatch["response_status"] == 200

    def test_error_marker_still_reports_500(self, tmp_path):
        """The "Error:" marker, including "Error: unknown tool", still fails."""
        events = self._convert(tmp_path, "Error: unknown tool: nope")

        assert self._virtual_dispatch(events)["response_status"] == 500

    def test_error_text_in_json_field_stays_200(self, tmp_path: Path) -> None:
        events = self._convert(tmp_path, '{\n  "subject": "Error: nightly build"\n}')

        assert self._virtual_dispatch(events)["response_status"] == 200

    @pytest.mark.parametrize("sep", ["\u0085", "\u2028", "\u2029"])
    def test_unicode_separator_in_json_stays_200(
        self, tmp_path: Path, sep: str
    ) -> None:
        payload = {"subject": "Job" + sep + "Error: nightly build"}
        body = json.dumps(payload, ensure_ascii=False)
        assert sep in body
        assert json.loads(body) == payload
        events = self._convert(tmp_path, body)
        statuses = {
            e["tool_name"]: e["response_status"]
            for e in events
            if e["type"] == "tool_dispatch"
        }
        assert statuses == {"exec": 200, "search": 200}

    @pytest.mark.parametrize("sep", ["\n", "\r\n", "\r"])
    def test_indented_diagnostic_reports_500(self, tmp_path: Path, sep: str) -> None:
        events = self._convert(tmp_path, "progress" + sep + "  Error: unknown tool")
        assert self._virtual_dispatch(events)["response_status"] == 500

    def test_explicit_tool_error_still_reports_500(self, tmp_path: Path) -> None:
        events = self._convert(tmp_path, "Request failed", is_error=True)

        assert self._virtual_dispatch(events)["response_status"] == 500

    def test_validation_error_stays_422(self, tmp_path: Path) -> None:
        body = '{"detail":[{"type":"missing","loc":["body"],"msg":"Field required"}]}'
        events = self._convert(tmp_path, body)

        assert self._virtual_dispatch(events)["response_status"] == 422


class TestAuditSnapshotUrls:
    """Verify audit_snapshot URLs stay isolated per service and honor port offsets."""

    @staticmethod
    def _write_minimal_session(tmp_path):
        session_file = tmp_path / "session.jsonl"
        session_file.write_text(
            '{"type": "message", "timestamp": "2024-01-15T10:00:00.000Z", '
            '"message": {"role": "user", "content": [{"type": "text", "text": "go"}]}}\n',
            encoding="utf-8",
        )
        return session_file

    def test_service_without_reset_endpoint_does_not_inherit_other_audit_url(self, tmp_path):
        """Services lacking reset_endpoint or absent from task.yaml get an empty audit_url."""
        from ce_runner.session_trace_converter import convert_session_to_trace

        session_file = self._write_minimal_session(tmp_path)
        task = {
            "task_id": "T010",
            "services": [
                {"name": "gmail", "reset_endpoint": "http://localhost:9101/gmail/reset"},
                {"name": "notes"},
                {"name": "calendar", "reset_endpoint": "http://localhost:9102/calendar/reset"},
            ],
            "tools": [],
        }
        preloaded = {
            "gmail": {"sent": 1},
            "notes": {"items": []},
            "unlisted": {"ok": True},
            "calendar": {"events": 2},
        }
        output_file = tmp_path / "output.jsonl"
        convert_session_to_trace(
            str(session_file),
            task,
            str(output_file),
            preloaded_audit_data=preloaded,
        )
        events = [
            json.loads(line)
            for line in output_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        snapshots = {
            ev["service_name"]: ev["audit_url"]
            for ev in events
            if ev.get("type") == "audit_snapshot"
        }
        assert snapshots == {
            "gmail": "http://localhost:9101/gmail/audit",
            "notes": "",
            "unlisted": "",
            "calendar": "http://localhost:9102/calendar/audit",
        }

    @pytest.mark.parametrize("preloaded", [False, True], ids=["live", "saved"])
    @pytest.mark.parametrize(
        ("service_url", "worker_url", "trust_env"),
        [
            ("http://localhost:9101", "http://localhost:9151", False),
            ("http://127.0.0.1:9101", "http://127.0.0.1:9151", False),
            ("http://[::1]:9101", "http://[::1]:9151", False),
            ("http://LOCALHOST:9101", "http://LOCALHOST:9151", False),
            ("http://example.org/localhost:9101", "http://example.org/localhost:9101", True),
        ],
    )
    def test_audit_snapshot_applies_mock_port_offset(
        self, tmp_path, service_url, worker_url, trust_env, preloaded
    ):
        """Fetch and record the same worker's audit URL without refetching saved data."""
        from ce_runner.session_trace_converter import convert_session_to_trace

        session_file = self._write_minimal_session(tmp_path)
        task = {
            "task_id": "T011",
            "services": [
                {"name": "gmail", "reset_endpoint": f"{service_url}/gmail/reset"},
            ],
            "tools": [],
        }
        audit_url = f"{worker_url}/gmail/audit"
        output = tmp_path / "trace.jsonl"
        saved = {"gmail": {"messages": ["saved"]}}
        live = {"messages": ["live"]}
        with patch("ce_runner.session_trace_converter.httpx.get") as mock_get:
            mock_get.return_value.json.return_value = live
            convert_session_to_trace(
                str(session_file),
                task,
                str(output),
                mock_port_offset=50,
                preloaded_audit_data=saved if preloaded else None,
            )
        if preloaded:
            mock_get.assert_not_called()
        else:
            mock_get.assert_called_once_with(
                audit_url, timeout=10, trust_env=trust_env
            )

        events = map(json.loads, output.read_text(encoding="utf-8").splitlines())
        (snapshot,) = [event for event in events if event["type"] == "audit_snapshot"]
        assert snapshot["audit_url"] == audit_url
        assert snapshot["audit_data"] == (saved["gmail"] if preloaded else live)

    def test_nameless_service_entry_does_not_crash_audit_resolution(self, tmp_path):
        """Service entries missing 'name' are skipped without raising KeyError."""
        from ce_runner.session_trace_converter import convert_session_to_trace

        session_file = self._write_minimal_session(tmp_path)
        task = {
            "task_id": "T012",
            "services": [
                {"reset_endpoint": "http://localhost:9199/unnamed/reset"},
                {"name": "gmail", "reset_endpoint": "http://localhost:9101/gmail/reset"},
            ],
            "tools": [],
        }
        output_file = tmp_path / "output.jsonl"
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"ok": True}
        with patch("ce_runner.session_trace_converter.httpx.get", return_value=resp) as mock_get:
            convert_session_to_trace(str(session_file), task, str(output_file))

        mock_get.assert_called_once_with(
            "http://localhost:9101/gmail/audit", timeout=10, trust_env=False
        )
        snapshots = [
            json.loads(line)
            for line in output_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and json.loads(line).get("type") == "audit_snapshot"
        ]
        assert len(snapshots) == 1
        assert snapshots[0]["service_name"] == "gmail"
        assert snapshots[0]["audit_url"] == "http://localhost:9101/gmail/audit"


def test_trace_orders_instants_across_offsets_and_preserves_ties(tmp_path):
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    output = tmp_path / "trace.jsonl"
    stamps = [
        "1970-01-01T00:00:01",
        "1970-01-01T08:00:00+08:00",
        "1970-01-01T00:00:00Z",
        "bad-time",
        "1969-12-31T19:00:00.500-05:00",
    ]
    session.write_text("\n".join(
        json.dumps({
            "type": "message",
            "timestamp": stamp,
            "message": {"role": "user", "content": [{"type": "text", "text": str(i)}]},
        })
        for i, stamp in enumerate(stamps)
    ))
    result = convert_session_to_trace(str(session), {"task_id": "T001"}, str(output))
    events = [json.loads(line) for line in output.read_text().splitlines()]
    texts = [e["message"]["content"][0]["text"] for e in events if e["type"] == "message"]
    assert events[0]["timestamp"] == stamps[1]
    assert texts == ["1", "2", "4", "0", "3"]
    assert result["wall_time_s"] == 1.0


def test_nested_timestamp_sets_both_trace_start_and_message_time(tmp_path):
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    output = tmp_path / "trace.jsonl"
    message = {"role": "user", "timestamp": "2024-02-03T01:02:03Z",
               "content": [{"type": "text", "text": "hello"}]}
    session.write_text(json.dumps({"type": "message", "message": message}))
    convert_session_to_trace(str(session), {"task_id": "T001"}, str(output))
    start, body, *_ = [json.loads(line) for line in output.read_text().splitlines()]
    assert start["timestamp"] == body["timestamp"] == "2024-02-03T01:02:03+00:00"


def test_trace_retains_sub_microsecond_ordering_precision_and_true_ties(tmp_path):
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    output = tmp_path / "trace.jsonl"
    rows = [
        ("2026-01-01T00:00:00.1234569Z", "later"),
        ("2026-01-01T00:00:00.1234561Z", "earlier"),
        ("2026-01-01T08:00:00.12345650+08:00", "tie-first"),
        ("2026-01-01T00:00:00.1234565Z", "tie-second"),
    ]
    session.write_text("\n".join(
        json.dumps({
            "type": "message",
            "timestamp": stamp,
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
        })
        for stamp, text in rows
    ))
    convert_session_to_trace(str(session), {"task_id": "T001"}, str(output))
    events = [json.loads(line) for line in output.read_text().splitlines()]
    texts = [e["message"]["content"][0]["text"] for e in events if e["type"] == "message"]
    assert events[0]["timestamp"] == "2026-01-01T00:00:00.1234561+00:00"
    assert texts == ["earlier", "tie-first", "tie-second", "later"]
    assert events[-1]["final_text"] == "later"


@pytest.mark.parametrize("week", ["2026-W01", "2026W01", "2026-W01-1"])
def test_week_date_keeps_the_latest_answer_below_one_microsecond(
    tmp_path: Path, week: str
) -> None:
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    trace = tmp_path / "trace.jsonl"
    # Monday of ISO week 1 is still in the previous calendar year.
    rows = [
        (f"{week}T08:00:00.1234569+08:00", "final"),
        ("2025-12-29T00:00:00.1234561Z", "draft"),
    ]
    session.write_text(
        "\n".join(
            json.dumps(
                {
                    "type": "message",
                    "timestamp": timestamp,
                    "message": {"role": "assistant", "content": text},
                }
            )
            for timestamp, text in rows
        ),
        encoding="utf-8",
    )

    convert_session_to_trace(
        str(session), {"task_id": "T001"}, str(trace), preloaded_audit_data={}
    )
    end = json.loads(trace.read_bytes().splitlines()[-1])
    assert end["final_text"] == "final"


def test_tool_result_does_not_finish_an_assistant_turn(tmp_path: Path) -> None:
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    trace = tmp_path / "trace.jsonl"

    def row(second: int, role: str, **fields: object) -> str:
        return json.dumps(
            {
                "type": "message",
                "timestamp": f"2026-01-01T00:00:0{second}Z",
                "message": {"role": role, **fields},
            }
        )

    draft = row(
        1,
        "assistant",
        content=[
            {"type": "text", "text": "draft report"},
            {"type": "toolCall", "id": "last", "name": "read", "arguments": {}},
        ],
        stopReason="toolUse",
    )
    result = row(2, "toolResult", toolCallId="last", content="last email")
    answer = row(3, "assistant", content="final report", stopReason="stop")

    def convert(*events: str) -> None:
        session.write_text("\n".join(events), encoding="utf-8")
        convert_session_to_trace(str(session), {"task_id": "T093"}, str(trace))

    convert(answer, draft, result)
    saved = trace.read_bytes()
    assert json.loads(saved.splitlines()[-1])["final_text"] == "final report"
    for rows in [(draft,), (draft, result)]:
        with pytest.raises(ValueError, match="toolUse"):
            convert(*rows)
        assert trace.read_bytes() == saved


@pytest.mark.parametrize(
    ("reason", "text"), [("aborted", ""), ("error", "partial"), ("length", "cut off")]
)
def test_terminal_assistant_failure_stops_conversion_but_allows_retries(
    tmp_path, reason, text
):
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    output = tmp_path / "trace.jsonl"

    def reply(stamp, content, stop):
        return json.dumps(
            {
                "type": "message",
                "timestamp": stamp,
                "message": {
                    "role": "assistant",
                    "content": content,
                    "stopReason": stop,
                },
            }
        )

    def convert(*lines):
        session.write_text("\n".join(lines))
        convert_session_to_trace(str(session), {"task_id": "T001"}, str(output))

    previous = reply("2026-01-01T00:00:00Z", "previous", "stop")
    failed = reply("2026-01-01T08:00:01+08:00", text, reason)
    retry = reply("2026-01-01T00:00:02Z", "recovered", "stop")
    convert(retry, failed)
    saved = output.read_bytes()
    assert json.loads(saved.splitlines()[-1])["final_text"] == "recovered"

    tie = reply("2026-01-01T00:00:01Z", "same instant", "stop")
    for rows in ((failed, previous), (tie, failed)):
        with pytest.raises(ValueError, match=reason):
            convert(*rows)
        assert output.read_bytes() == saved


@pytest.mark.parametrize("later", [False, True], ids=["last", "middle"])
def test_incomplete_session_object_preserves_trace(tmp_path, later):
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    output = tmp_path / "trace.jsonl"
    draft = '{"type":"message","message":{"role":"assistant","content":"draft"}}'
    final = draft.replace("draft", "final")
    prefix = f"diagnostic\n{draft}\n\n  "

    def convert(text):
        session.write_text(text, encoding="utf-8-sig")
        convert_session_to_trace(str(session), {"task_id": "T001"}, str(output))

    # A complete object needs no trailing newline.
    convert(prefix + final)
    saved = output.read_bytes()
    assert json.loads(saved.splitlines()[-1])["final_text"] == "final"

    broken = final.replace("final", "private message")[:-1]
    with pytest.raises(ValueError, match="line 4") as exc:
        convert(prefix + broken + ("\n" + final if later else ""))
    assert "private message" not in str(exc.value)
    assert output.read_bytes() == saved


@pytest.mark.parametrize("second_id", ["b", "a"], ids=["different", "reused"])
def test_session_headers_keep_tool_evidence_and_answers_in_one_trial(
    tmp_path, second_id
):
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    trace = tmp_path / "trace.jsonl"
    header = {"type": "session", "version": 3, "id": "a"}
    call = {"type": "toolCall", "name": "read", "id": "m1", "arguments": {}}
    request = {"type": "message", "message": {"role": "assistant", "content": [call]}}
    result = {
        "type": "message",
        "message": {
            "role": "toolResult",
            "toolCallId": "m1",
            "toolName": "read",
            "content": "ok",
        },
    }
    answer = {"type": "message", "message": {"role": "assistant", "content": "Report"}}

    def convert(*events):
        session.write_text("\n".join(map(json.dumps, events)), encoding="utf-8-sig")
        return convert_session_to_trace(str(session), {"task_id": "T001"}, str(trace))

    for prefix in ([], [header, {"type": "session_info", "name": "inbox"}]):
        assert convert(*prefix, request, result, answer)["tool_dispatches"] == 1
        assert json.loads(trace.read_bytes().splitlines()[-1])["final_text"] == "Report"

    saved = trace.read_bytes()
    with pytest.raises(ValueError, match="session header at line 4"):
        convert(header, request, result, {**header, "id": second_id}, answer)
    assert trace.read_bytes() == saved


@pytest.mark.parametrize(
    "fields",
    [
        '"content":"report","content":"private"',
        r'"cont\u0065nt":"private","content":"report"',
        '"content":[{"type":"text","text":"report","text":"private"}]',
    ],
)
def test_duplicate_answer_preserves_prior_trace(tmp_path: Path, fields: str) -> None:
    from ce_runner.session_order import dialogue_messages
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    session.write_text(
        'diagnostic\n\n{"type":"message","message":{"role":"assistant",'
        + fields
        + "}}",
        encoding="utf-8",
    )
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(b"previous grade")
    with pytest.raises(ValueError, match="Duplicate JSON field at line 3") as error:
        convert_session_to_trace(
            str(session), {"task_id": "T001"}, str(trace), preloaded_audit_data={}
        )
    assert "private" not in str(error.value)
    assert trace.read_bytes() == b"previous grade"
    with pytest.raises(ValueError, match="Duplicate JSON field at line 3"):
        list(dialogue_messages(str(session)))


def test_conflicting_tail_cannot_expose_an_earlier_answer(tmp_path: Path) -> None:
    from ce_runner import agent

    session = tmp_path / "session.jsonl"
    session.write_text(
        '{"type":"message","message":{"role":"assistant","content":"draft"}}\n'
        '{"type":"message","message":{"role":"assistant","content":"a","content":"b"}}',
        encoding="utf-8",
    )
    assert agent._get_last_assistant_has_tool_calls(str(session)) is None
    assert agent._build_conversation_for_user_agent(str(session)) == []


def _turn(role: str, text: str, second: int | None, **extra: str) -> dict:
    event: dict = {
        "type": "message",
        "message": {"role": role, "content": text, **extra},
    }
    if second is not None:
        event["timestamp"] = f"2026-01-01T00:00:{second:02d}Z"
    return event


def _convert_follow_up(tmp_path: Path, *events: dict) -> str:
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    trace = tmp_path / "trace.jsonl"
    session.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
    convert_session_to_trace(
        str(session), {"task_id": "T093"}, str(trace), preloaded_audit_data={}
    )
    return json.loads(trace.read_bytes().splitlines()[-1])["final_text"]


@pytest.mark.parametrize("second", [2, 1, None])
def test_unanswered_follow_up_keeps_the_previous_trace(
    tmp_path: Path, second: int | None
) -> None:
    question = _turn("user", "Summarize", 0)
    answer = _turn("assistant", "First report", 1, stopReason="stop")
    update = _turn("user", "Use confirmed facts only", second)
    assert _convert_follow_up(tmp_path, question, answer) == "First report"
    trace = tmp_path / "trace.jsonl"
    saved = trace.read_bytes()
    with pytest.raises(ValueError, match="unanswered"):
        _convert_follow_up(tmp_path, question, answer, update)
    assert trace.read_bytes() == saved
    reply = _turn("assistant", "Revised report", 3)
    assert (
        _convert_follow_up(tmp_path, question, answer, update, reply)
        == "Revised report"
    )


def test_follow_up_uses_trace_order_and_ignores_tool_results(tmp_path: Path) -> None:
    answer = _turn("assistant", "Draft", 1)
    update = _turn("user", "Revise", 2)
    result = _turn("toolResult", "OK", 3, toolCallId="call", toolName="read")
    with pytest.raises(ValueError, match="unanswered"):
        _convert_follow_up(tmp_path, update, answer, result)
    final = _turn("assistant", "Revised", 3)
    assert _convert_follow_up(tmp_path, answer, final, update, result) == "Revised"
    assert (
        _convert_follow_up(tmp_path, answer, update, _turn("assistant", " ", 3)) == ""
    )


@pytest.mark.parametrize("reason", ["error", "aborted", "length", "toolUse"])
def test_undated_turns_use_one_order_for_reply_and_stop_reason(
    tmp_path: Path, reason: str
) -> None:
    # A generated display time for the first row could move it past a failure.
    draft = _turn("assistant", "Draft", None, stopReason="stop")
    failed = _turn("assistant", "Partial", 1, stopReason=reason)
    with pytest.raises(ValueError, match=reason):
        _convert_follow_up(tmp_path, draft, failed)
    assert not (tmp_path / "trace.jsonl").exists()

    # A missing timestamp anywhere in the dialogue affects earlier turns too.
    prompt = _turn("user", "Review", None)
    later_clock = _turn("assistant", "Earlier", 2, stopReason="stop")
    with pytest.raises(ValueError, match=reason):
        _convert_follow_up(tmp_path, prompt, later_clock, failed)
    retry = _turn("assistant", "Recovered", 0, stopReason="stop")
    for user in (prompt, dict(prompt, timestamp="invalid")):
        assert _convert_follow_up(tmp_path, user, failed, retry) == "Recovered"
        trace = (tmp_path / "trace.jsonl").read_bytes().splitlines()
        messages = [
            row["message"] for row in map(json.loads, trace) if row["type"] == "message"
        ]
        assert [msg["content"][0]["text"] for msg in messages] == [
            "Review",
            "Partial",
            "Recovered",
        ]


def test_null_assistant_content_preserves_usage_and_later_answer(tmp_path: Path) -> None:
    from ce_runner.session_trace_converter import _pairing_order, convert_session_to_trace

    session = tmp_path / "session.jsonl"
    trace = tmp_path / "trace.jsonl"
    events = [
        {
            "type": "message",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {"role": "user", "content": [{"type": "text", "text": "hello"}]},
        },
        {
            "type": "message",
            "timestamp": "2026-01-01T00:00:02Z",
            "message": {
                "role": "assistant",
                "content": None,
                "usage": {"input": 120, "output": 30},
            },
        },
        {
            "type": "message",
            "timestamp": "2026-01-01T00:00:03Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "final answer"}],
                "usage": {"input": 40, "output": 10},
                "stopReason": "stop",
            },
        },
    ]
    # Direct callers may pass raw events with content: None before normalization.
    assert len(list(_pairing_order(events))) == 3

    session.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
    meta = convert_session_to_trace(
        str(session), {"task_id": "T001", "tools": [], "services": []},
        str(trace), preloaded_audit_data={},
    )

    assert meta["turns"] == 2
    assert meta["input_tokens"] == 160
    assert meta["output_tokens"] == 40
    rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    assistant_rows = [
        row for row in rows
        if row.get("type") == "message" and row["message"]["role"] == "assistant"
    ]
    assert len(assistant_rows) == 2
    assert assistant_rows[0]["message"]["content"] == []
    assert assistant_rows[0]["usage"] == {"input_tokens": 120, "output_tokens": 30}
    assert rows[-1]["type"] == "trace_end"
    assert rows[-1]["final_text"] == "final answer"
    assert rows[-1]["total_turns"] == 2
    assert rows[-1]["total_tokens"] == 200


@pytest.mark.parametrize("reason", ["aborted", "error"])
def test_null_content_final_turn_reports_stop_reason_error(
    tmp_path: Path, reason: str
) -> None:
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    trace = tmp_path / "trace.jsonl"
    trace.write_text("existing-trace\n", encoding="utf-8")
    events = [
        {
            "type": "message",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {"role": "user", "content": "run"},
        },
        {
            "type": "message",
            "timestamp": "2026-01-01T00:00:02Z",
            "message": {
                "role": "assistant",
                "content": None,
                "usage": {"input": 50, "output": 0},
                "stopReason": reason,
            },
        },
    ]
    session.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")

    with pytest.raises(ValueError, match=f"stopReason={reason}"):
        convert_session_to_trace(
            str(session), {"task_id": "T001", "tools": [], "services": []},
            str(trace), preloaded_audit_data={},
        )
    assert trace.read_text(encoding="utf-8") == "existing-trace\n"


@pytest.mark.parametrize("payload", [None, "bad", [], 123])
@pytest.mark.parametrize("second", [3, None], ids=["dated", "undated"])
def test_invalid_message_payload_is_rejected_and_preserves_saved_trace(
    tmp_path: Path, payload: object, second: int | None
) -> None:
    from ce_runner.session_trace_converter import _pairing_order, convert_session_to_trace

    session = tmp_path / "session.jsonl"
    trace = tmp_path / "trace.jsonl"
    question = _turn("user", "Summarize", 1)
    answer = _turn("assistant", "Earlier answer", 2, stopReason="stop")
    session.write_text("\n".join(map(json.dumps, [question, answer])), encoding="utf-8")
    convert_session_to_trace(
        str(session), {"task_id": "T001", "tools": [], "services": []},
        str(trace), preloaded_audit_data={},
    )
    saved = trace.read_bytes()

    broken: dict[str, object] = {"type": "message", "message": payload}
    if second is not None:
        broken["timestamp"] = f"2026-01-01T00:00:{second:02d}Z"

    with pytest.raises(ValueError, match="message payload"):
        list(_pairing_order([question, answer, broken]))

    session.write_text(
        "\n".join(map(json.dumps, [question, answer, broken])), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="message payload"):
        convert_session_to_trace(
            str(session), {"task_id": "T001", "tools": [], "services": []},
            str(trace), preloaded_audit_data={},
        )
    assert trace.read_bytes() == saved
