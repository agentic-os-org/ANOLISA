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


"""HTTP success alone cannot establish a completed OpenClaw image turn."""

import json

import httpx
import pytest

from ce_runner import agent


@pytest.fixture
def image_turn(tmp_path, monkeypatch):
    config = tmp_path / "openclaw.json"
    config.write_text(
        json.dumps({"gateway": {"port": 18789, "auth": {"token": "test"}}})
    )
    monkeypatch.setattr(agent, "OPENCLAW_CONFIG", str(config))
    monkeypatch.setattr(agent, "SESSIONS_DIR", str(tmp_path))
    monkeypatch.setattr(agent, "_agent_sessions_dir", lambda _: str(tmp_path))
    (tmp_path / "chart.png").write_bytes(b"fixture")
    task = tmp_path / "task.yaml"
    task.write_text(
        "task_id: M001\nprompt:\n  text: Read\n  attachments: [chart.png]\n"
    )
    transcript = tmp_path / "fresh.jsonl"
    client = httpx.Client

    def run(body, *, agent_id=None, media_type="text/event-stream"):
        calls = []

        def gateway(request):
            calls.append(request)
            assert json.loads(request.content)["stream"] is True
            # This attempt did create a new file. It is still an incomplete trial
            # if the gateway subsequently reports a stream error.
            transcript.write_text(
                '{"type":"message","message":{"role":"assistant","content":"Partial"}}\n'
            )
            key = f"agent:{agent_id or 'main'}:openai:request"
            (tmp_path / "sessions.json").write_text(
                json.dumps({key: {"updatedAt": len(calls), "sessionId": "fresh"}})
            )
            return httpx.Response(
                200, headers={"content-type": media_type}, content=body
            )

        monkeypatch.setattr(
            agent.httpx,
            "Client",
            lambda **kw: client(transport=httpx.MockTransport(gateway), **kw),
        )
        result = agent.run_agent("M001-t1", str(task), 30, agent_id=agent_id)
        assert len(calls) == 1
        assert transcript.is_file()
        return result, agent.last_agent_error()

    return run, str(transcript)


@pytest.mark.parametrize("agent_id", [None, "worker"])
@pytest.mark.parametrize(
    "body",
    [
        b'data: {"error":{"message":"private details","type":"api_error"}}\n\ndata: [DONE]\n\n',
        b'data: {"choices":[{"delta":{"content":"partial"}}]}\r\n\r\n'
        b'event: error\r\ndata: {"error":\r\ndata: {"type":"api_error"}}\r\n\r\ndata: [DONE]\r\n\r\n',
    ],
)
def test_gateway_error_before_done_cannot_supply_a_gradable_session(
    image_turn, agent_id, body
):
    run, _ = image_turn
    session, error = run(body, agent_id=agent_id)
    assert session == ""
    assert error.startswith("http_stream_error")
    assert "private details" not in error


@pytest.mark.parametrize(
    "body",
    [
        b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n',
        b"data: {invalid}\n\ndata: [DONE]\n\n",
        b"data: \xff\n\ndata: [DONE]\n\n",
    ],
)
def test_truncated_stream_cannot_complete_a_trial(image_turn, body):
    run, _ = image_turn
    session, error = run(body)
    assert session == ""
    assert error == "http_stream_incomplete"


@pytest.mark.parametrize("reason", ["length", "content_filter"])
def test_done_cannot_complete_a_truncated_reply(image_turn, reason):
    run, _ = image_turn
    final = json.dumps({"choices": [{"delta": {}, "finish_reason": reason}]})
    body = (
        'data: {"choices":[{"delta":{"content":"Partial"},"finish_reason":null}]}\n\n'
        f"data: {final}\n\n"
        'data: {"choices":[],"usage":{"completion_tokens":1}}\n\n'
        "data: [DONE]\n\n"
    )
    assert run(body) == ("", "http_stream_incomplete")


@pytest.mark.parametrize("reason", ["length", "content_filter"])
def test_truncated_json_reply_cannot_supply_a_session(image_turn, reason):
    run, _ = image_turn
    choice = {"message": {"content": "Partial"}, "finish_reason": reason}
    body = json.dumps({"choices": [choice]})
    assert run(body, media_type="application/json") == ("", "http_stream_incomplete")


def test_success_keeps_model_text_that_mentions_errors(image_turn):
    run, transcript = image_turn
    body = (
        b": heartbeat\n\n"
        b'data: {"choices":[{"delta":{"content":"error: length [DONE]"},"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"finish_reason":"stop"}]}\n\n'
        b'data: {"choices":[],"usage":{"completion_tokens":1}}\n\n'
        b"data: [DONE]\n\n"
    )
    assert run(body) == (transcript, "")


def test_json_error_envelope_is_also_a_failed_trial(image_turn):
    run, _ = image_turn
    session, error = run(
        b'{"error":{"message":"unavailable"}}', media_type="application/json"
    )
    assert session == ""
    assert error.startswith("http_stream_error")


def test_complete_json_response_is_still_accepted(image_turn):
    run, transcript = image_turn
    payload = b'{"choices":[{"message":{"content":"ok"}}]}'
    assert run(payload, media_type="application/json; charset=utf-8") == (
        transcript,
        "",
    )
