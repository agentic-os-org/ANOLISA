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

"""Edge cases for tool-result image conversion and trace invariants."""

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

def test_text_only_sibling_keeps_original_result(tmp_path):
    rows = [_tool_call("call-1", "ReadFile"),
            _tool_result([{"type": "text", "text": "plain"}], call_id="call-1"),
            _tool_call("call-2", "BrowserScreenshot"),
            _tool_result([_image(mimeType="image/png")], call_id="call-2")]
    events = _convert(tmp_path, _events(*rows))
    results = [e["message"]["content"][0] for e in _user_events(events)
               if e["message"]["content"][0].get("type") == "tool_result"]
    assert results[0]["content"] == [{"type": "text", "text": "plain"}]
    assert len(_images(events)) == 1

def test_empty_sibling_adds_no_empty_image_message(tmp_path):
    rows = [_tool_call("call-1", "ReadFile"), _tool_result([], call_id="call-1"),
            _tool_call("call-2", "BrowserScreenshot"),
            _tool_result([_image(mimeType="image/png")], call_id="call-2")]
    events = _convert(tmp_path, _events(*rows))
    image_users = [e for e in _user_events(events)
                   if all(b.get("type") == "image" for b in e["message"]["content"])]
    assert (len(image_users), len(_images(events))) == (1, 1)

def test_empty_image_data_is_preserved(tmp_path):
    result = _tool_result([_image(data="", mimeType="image/png")])
    events = _convert(tmp_path, _events(_tool_call(), result))
    assert _images(events)[0]["data"] == ""

def test_empty_snake_mime_falls_back_to_camel_case(tmp_path):
    result = _tool_result([_image(mime_type="", mimeType="image/webp")])
    events = _convert(tmp_path, _events(_tool_call(), result))
    assert _images(events)[0]["mime_type"] == "image/webp"

def test_missing_mime_keys_default_to_jpeg(tmp_path):
    result = _tool_result([_image()])
    events = _convert(tmp_path, _events(_tool_call(), result))
    assert _images(events)[0]["mime_type"] == "image/jpeg"

def test_image_only_result_keeps_empty_text_fallback(tmp_path):
    result = _tool_result([_image(mimeType="image/png")])
    events = _convert(tmp_path, _events(_tool_call(), result))
    tool_result = [e["message"]["content"][0] for e in _user_events(events)
                   if e["message"]["content"][0].get("type") == "tool_result"][0]
    assert tool_result["content"] == [{"type": "text", "text": ""}]
    assert len(_images(events)) == 1

def test_unknown_blocks_are_ignored_before_images(tmp_path):
    blocks = [{"type": "audio", "data": "ignored"},
              {"type": "text", "text": "caption"}, _image(mimeType="image/png")]
    events = _convert(tmp_path, _events(_tool_call(), _tool_result(blocks)))
    tool_result = [e["message"]["content"][0] for e in _user_events(events)
                   if e["message"]["content"][0].get("type") == "tool_result"][0]
    assert tool_result["content"] == [{"type": "text", "text": "caption"}]
    assert len(_images(events)) == 1

def test_error_tool_result_still_preserves_image(tmp_path):
    result = _tool_result([_image(mimeType="image/png")], isError=True)
    events = _convert(tmp_path, _events(_tool_call(), result))
    tool_result = [e["message"]["content"][0] for e in _user_events(events)
                   if e["message"]["content"][0].get("type") == "tool_result"][0]
    assert tool_result["is_error"] is True
    assert len(_images(events)) == 1

def test_two_tool_results_produce_two_image_messages(tmp_path):
    rows = [_tool_call("call-1", "ReadMedia"),
            _tool_result([_image(data="one")], call_id="call-1", name="ReadMedia"),
            _tool_call("call-2", "ReadMedia"),
            _tool_result([_image(data="two")], call_id="call-2", name="ReadMedia")]
    events = _convert(tmp_path, _events(*rows))
    image_users = [e for e in _user_events(events)
                   if all(b.get("type") == "image" for b in e["message"]["content"])]
    assert (len(image_users), len(_images(events))) == (2, 2)

def test_prompt_and_tool_images_both_survive(tmp_path):
    prompt = {"role": "user", "content": [
        {"type": "text", "text": "Compare"},
        _image(data="cHJvbXB0", mimeType="image/png")]}
    result = _tool_result([_image(mimeType="image/png")])
    events = _convert(tmp_path, _events(prompt, _tool_call(), result))
    assert len(_images(events)) == 2
    assert len([e for e in events if e["type"] == "media_load"]) == 1

def test_linked_session_preserves_tool_image(tmp_path):
    call = {"type": "message", "id": "a", "parentId": None,
            "timestamp": "2026-10-08T10:00:01.000Z", "message": _tool_call()}
    result = {"type": "message", "id": "b", "parentId": "a",
              "timestamp": "2026-10-08T10:00:02.000Z",
              "message": _tool_result([_image(mimeType="image/png")])}
    events = _convert(tmp_path, [call, result])
    assert len(_images(events)) == 1

def test_dispatch_response_body_remains_text(tmp_path):
    result = _tool_result([
        {"type": "text", "text": "URL: fixture"},
        _image(mimeType="image/png"),
    ])
    events = _convert(tmp_path, _events(_tool_call(), result))
    dispatch = [e for e in events if e["type"] == "tool_dispatch"][0]
    assert dispatch["response_body"] == "URL: fixture"
    assert len(_images(events)) == 1

def test_dispatch_status_remains_success(tmp_path):
    result = _tool_result([_image(mimeType="image/png")])
    events = _convert(tmp_path, _events(_tool_call(), result))
    dispatch = [e for e in events if e["type"] == "tool_dispatch"][0]
    assert dispatch["response_status"] == 200
    assert len(_images(events)) == 1

def test_final_text_kept_after_image_tool_result(tmp_path):
    reply = {"role": "assistant", "content": [{"type": "text", "text": "Done"}],
             "usage": {"input": 1, "output": 1}}
    result = _tool_result([_image(mimeType="image/png")])
    events = _convert(tmp_path, _events(_tool_call(), result, reply))
    assert events[-1]["final_text"] == "Done"
    assert len(_images(events)) == 1

def test_session_ending_with_image_result_is_not_unanswered(tmp_path):
    result = _tool_result([_image(mimeType="image/png")])
    events = _convert(tmp_path, _events(_tool_call(), result))
    assert events[-1]["final_text"] == ""
    assert len(_images(events)) == 1

def test_session_file_is_not_modified(tmp_path):
    session, trace = tmp_path / "session.jsonl", tmp_path / "trace.jsonl"
    raw = "".join(json.dumps(e) + "\n" for e in _events(
        _tool_call(), _tool_result([_image(mimeType="image/png")]))).encode("utf-8")
    session.write_bytes(raw)
    convert_session_to_trace(str(session), {"task_id": "M_fixture", "services": []},
                             str(trace), preloaded_audit_data={})
    assert session.read_bytes() == raw
    assert len(_images([json.loads(line) for line in trace.read_text().splitlines()])) == 1

def test_unicode_source_path_is_preserved(tmp_path):
    result = _tool_result([_image(mimeType="image/png", source_path="截图/页面.png")])
    events = _convert(tmp_path, _events(_tool_call(), result))
    assert _images(events)[0]["source_path"] == "截图/页面.png"

def test_multiple_tool_images_keep_their_order(tmp_path):
    result = _tool_result([
        _image(data="first", mimeType="image/png"),
        _image(data="second", mimeType="image/png"),
    ])
    events = _convert(tmp_path, _events(_tool_call(), result))
    assert [block["data"] for block in _images(events)] == ["first", "second"]
