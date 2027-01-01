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

"""Tool-result images survive session trace conversion."""

import json

from ce_runner.session_trace_converter import convert_session_to_trace

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="

def _events(*messages):
    return [{"type": "message", "timestamp": f"2026-10-08T10:00:0{i}.000Z", "message": m}
            for i, m in enumerate(messages, 1)]

def _tool_call(call_id="call-1", name="BrowserScreenshot"):
    block = {"type": "toolCall", "id": call_id, "name": name,
             "arguments": {"url": "http://fixture.invalid"}}
    return {"role": "assistant", "content": [block],
            "usage": {"input": 100, "output": 10}}

def _tool_result(content, call_id="call-1", name="BrowserScreenshot", **extra):
    return {"role": "toolResult", "toolCallId": call_id, "toolName": name,
            "isError": False, "content": content, **extra}

def _image(data=PNG, **extra):
    return {"type": "image", "data": data, **extra}

def _convert(tmp_path, messages):
    session, trace = tmp_path / "session.jsonl", tmp_path / "trace.jsonl"
    session.write_text("".join(json.dumps(e) + "\n" for e in messages), encoding="utf-8")
    convert_session_to_trace(str(session), {"task_id": "M_fixture", "services": []},
                             str(trace), preloaded_audit_data={})
    return [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]

def _images(events):
    return [b for e in events if e["type"] == "message"
            for b in e["message"]["content"] if b.get("type") == "image"]

def _user_events(events):
    return [e for e in events if e["type"] == "message" and e["message"]["role"] == "user"]

def _screenshot_session(content=None):
    blocks = content or [
        {"type": "text", "text": "URL: fixture"},
        _image(mimeType="image/png"),
    ]
    return _events(_tool_call(), _tool_result(blocks))

def test_reproducer_converts_one_tool_image(tmp_path):
    events = _convert(tmp_path, _screenshot_session())
    assert len(_images(events)) == 1

def test_tool_image_data_is_preserved(tmp_path):
    events = _convert(tmp_path, _screenshot_session())
    assert _images(events)[0]["data"] == PNG

def test_camel_case_mime_type_becomes_mime_type(tmp_path):
    events = _convert(tmp_path, _screenshot_session())
    assert _images(events)[0]["mime_type"] == "image/png"

def test_snake_case_mime_type_is_preserved(tmp_path):
    result = _tool_result([_image(mime_type="image/webp")])
    events = _convert(tmp_path, _events(_tool_call(), result))
    assert _images(events)[0]["mime_type"] == "image/webp"

def test_source_path_is_preserved(tmp_path):
    result = _tool_result([_image(mime_type="image/png", source_path="shots/a.png")])
    events = _convert(tmp_path, _events(_tool_call(), result))
    assert _images(events)[0]["source_path"] == "shots/a.png"

def test_missing_source_path_is_none(tmp_path):
    events = _convert(tmp_path, _screenshot_session())
    assert _images(events)[0]["source_path"] is None

def test_image_only_tool_result_is_preserved(tmp_path):
    result = _tool_result([_image(mimeType="image/png")])
    events = _convert(tmp_path, _events(_tool_call(), result))
    assert len(_images(events)) == 1

def test_nested_tool_result_stays_text_only(tmp_path):
    events = _convert(tmp_path, _screenshot_session())
    result = [e for e in events if e["type"] == "message"
              and e["message"]["content"][0].get("type") == "tool_result"][0]
    assert result["message"]["content"][0]["content"] == [
        {"type": "text", "text": "URL: fixture"}
    ]
    assert len(_images(events)) == 1

def test_two_tool_images_share_one_user_message(tmp_path):
    result = _tool_result([_image(data="a"), _image(data="b")])
    events = _convert(tmp_path, _events(_tool_call(), result))
    image_users = [e for e in _user_events(events)
                   if all(b.get("type") == "image" for b in e["message"]["content"])]
    assert len(image_users) == 1
    assert len(_images(events)) == 2

def test_image_message_contains_no_tool_result(tmp_path):
    events = _convert(tmp_path, _screenshot_session())
    image_users = [e for e in _user_events(events)
                   if all(b.get("type") == "image" for b in e["message"]["content"])]
    assert [b["type"] for b in image_users[0]["message"]["content"]] == ["image"]

def test_image_message_role_is_user(tmp_path):
    events = _convert(tmp_path, _screenshot_session())
    image_users = [e for e in _user_events(events)
                   if all(b.get("type") == "image" for b in e["message"]["content"])]
    assert image_users[0]["message"]["role"] == "user"

def test_image_message_usage_and_reasoning_are_empty(tmp_path):
    events = _convert(tmp_path, _screenshot_session())
    image_users = [e for e in _user_events(events)
                   if all(b.get("type") == "image" for b in e["message"]["content"])]
    message = image_users[0]
    assert message["usage"] == {"input_tokens": 0, "output_tokens": 0}
    assert message["message"]["reasoning_content"] is None

def test_image_message_trace_id_matches_start(tmp_path):
    events = _convert(tmp_path, _screenshot_session())
    image_users = [e for e in _user_events(events)
                   if all(b.get("type") == "image" for b in e["message"]["content"])]
    assert image_users[0]["trace_id"] == events[0]["trace_id"]

def test_image_message_timestamp_matches_tool_result(tmp_path):
    events = _convert(tmp_path, _screenshot_session())
    users = _user_events(events)
    assert users[1]["timestamp"] == users[0]["timestamp"]

def test_image_message_follows_tool_result_message(tmp_path):
    events = _convert(tmp_path, _screenshot_session())
    messages = [e for e in events if e["type"] == "message"]
    assert [e["message"]["content"][0]["type"] for e in messages] == [
        "tool_use", "tool_result", "image"
    ]

def test_image_block_has_expected_keys(tmp_path):
    events = _convert(tmp_path, _screenshot_session())
    assert set(_images(events)[0]) == {
        "type", "data", "mime_type", "source_path"
    }

def test_missing_mime_types_default_to_jpeg(tmp_path):
    result = _tool_result([_image()])
    events = _convert(tmp_path, _events(_tool_call(), result))
    assert _images(events)[0]["mime_type"] == "image/jpeg"

def test_snake_mime_type_wins_over_camel_case(tmp_path):
    image = _image(mime_type="image/png", mimeType="image/webp")
    result = _tool_result([image])
    events = _convert(tmp_path, _events(_tool_call(), result))
    assert _images(events)[0]["mime_type"] == "image/png"
