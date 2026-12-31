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

"""Lone surrogate escapes must not reach UTF-8 writers or MCP serialization."""

import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from mcp.types import CallToolResult

from ce_runner import _common, json_validation, mcp_sandbox_tools as bridge, sandbox


def _call(raw: str) -> dict:
    with patch.object(bridge.httpx, "Client") as client:
        post = client.return_value.__enter__.return_value.post
        post.return_value = httpx.Response(200, content=raw)
        result = bridge._call_container("http://localhost", "Read", {"file_path": "/x"})
        post.assert_called_once()
    return json.loads(result)


def _has_surrogate(value: object) -> bool:
    if isinstance(value, str):
        return any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)
    if isinstance(value, dict):
        return any(_has_surrogate(key) or _has_surrogate(child) for key, child in value.items())
    if isinstance(value, list):
        return any(_has_surrogate(child) for child in value)
    return False


@pytest.mark.parametrize(
    "raw",
    [
        '"\\ud800"',
        '{"\\ud800": 1}',
        '{"outer": [{"text": "\\udc00"}]}',
        '{"a": "ok", "b": "\\ud83d"}',
    ],
)
def test_loads_for_rewrite_rejects_lone_surrogates(raw: str) -> None:
    with pytest.raises(ValueError, match="cannot be encoded as UTF-8"):
        json_validation.loads_for_rewrite(raw)


def test_loads_for_rewrite_keeps_valid_unicode_and_surrogate_pairs() -> None:
    raw = '{"emoji": "\\ud83d\\ude00", "text": "中文", "n": 1.10}'
    parsed = json_validation.loads_for_rewrite(raw)
    assert parsed == {"emoji": "\U0001F600", "text": "中文", "n": 1.1}
    with pytest.raises(ValueError, match="cannot be encoded as UTF-8"):
        json_validation.loads_for_rewrite(b'{"text": "\\ud800"}')


def test_config_load_and_write_reject_surrogates_without_side_effects(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    original = b'{"note": "\\ud800"}\n'
    config_path.write_bytes(original)

    with pytest.raises(ValueError, match=r"cannot update OpenClaw config.*cannot be encoded as UTF-8"):
        _common.load_config_for_update(config_path)
    with pytest.raises(ValueError, match="invalid UTF-8 surrogates"):
        _common.atomic_write_config(config_path, {"note": chr(0xD800)})

    assert config_path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [config_path]


def test_container_reply_with_lone_surrogate_becomes_error_not_pydantic_crash() -> None:
    raw = '{"title": "\\ud800", "frames": [{"image_b64": "YQ==", "timestamp_s": 1.0}]}'
    result = _call(raw)
    assert set(result) == {"error"}
    assert "cannot be encoded as UTF-8" in result["error"]
    assert not _has_surrogate(result)
    assert bridge._build_media_result(raw) is None

    fallback = bridge._format_browser_screenshot_result(raw)
    assert fallback and not _has_surrogate(fallback[0].text)
    CallToolResult(content=fallback).model_dump_json()


def test_sandbox_decode_rejects_lone_surrogate_reply() -> None:
    raw = '{"content": "\\ud800"}'
    payload, error = sandbox._decode_json_object(
        httpx.Response(200, content=raw), "/read"
    )
    assert payload is None
    assert error is not None and "cannot be encoded as UTF-8" in error
    assert set(_call(raw)) == {"error"}


def test_save_env_snapshot_rejects_surrogate_before_creating_snapshot_dir(tmp_path: Path) -> None:
    trace = str(tmp_path / "trial.jsonl")
    with pytest.raises(ValueError, match="invalid UTF-8 surrogates"):
        sandbox.save_env_snapshot({"files": [{"x": chr(0xD800)}]}, trace, "T001")
    assert list(tmp_path.iterdir()) == []

    saved = Path(sandbox.save_env_snapshot({"cmd": "ok", "emoji": "\U0001F600"}, trace, "T001"))
    before = saved.read_bytes()
    with pytest.raises(ValueError, match="invalid UTF-8 surrogates"):
        sandbox.save_env_snapshot({"cmd": chr(0xD800)}, trace, "T001")
    assert saved.read_bytes() == before
    assert list(saved.parent.iterdir()) == [saved]


def test_atomic_write_json_rejects_surrogate_before_creating_target(tmp_path: Path) -> None:
    target = tmp_path / "out.json"
    with pytest.raises(ValueError, match="invalid UTF-8 surrogates"):
        sandbox._atomic_write_json(target, {"nested": [{"text": chr(0xD800)}]})
    assert list(tmp_path.iterdir()) == []


def test_batch_audit_snapshot_rejects_surrogate_without_truncating_output(tmp_path: Path) -> None:
    from ce_runner import batch_runner

    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()
    with pytest.raises(ValueError, match="invalid UTF-8 surrogates"):
        batch_runner._save_audit_snapshot(
            str(trace_dir), "T001_t1_abcd", {"gmail": {"sent": [chr(0xD800)]}}
        )
    assert list(trace_dir.iterdir()) == []

    saved = Path(
        batch_runner._save_audit_snapshot(
            str(trace_dir), "T001_t1_abcd", {"gmail": {"sent": ["ok"]}}
        )
    )
    assert saved.parent == trace_dir / "audit_snapshots"
    assert json.loads(saved.read_text(encoding="utf-8")) == {"gmail": {"sent": ["ok"]}}
    original = saved.read_bytes()
    with pytest.raises(ValueError, match="invalid UTF-8 surrogates"):
        batch_runner._save_audit_snapshot(
            str(trace_dir), "T001_t1_abcd", {"gmail": {"sent": [chr(0xDC00)]}}
        )
    assert saved.read_bytes() == original
    assert sorted(path.name for path in saved.parent.iterdir()) == [saved.name]
