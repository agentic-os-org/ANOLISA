# SPDX-License-Identifier: Apache-2.0
"""Offline checks at the ClawEval HTTP, MCP and artifact boundaries."""

import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from ce_runner import mcp_sandbox_tools as bridge
from ce_runner import sandbox


def _call(raw: str) -> dict:
    with patch.object(bridge.httpx, "Client") as client:
        post = client.return_value.__enter__.return_value.post
        post.return_value = httpx.Response(200, content=raw)
        result = bridge._call_container("http://localhost", "Read", {"file_path": "/x"})
        post.assert_called_once()
    return json.loads(result)


@pytest.mark.parametrize(
    "raw",
    [
        '{"exit_code":1,"exit_code":0}',
        '{"outer":[{"a":1,"\\u0061":2}]}',
        '{"value":NaN}',
        '{"value":Infinity}',
        '{"value":-Infinity}',
        '{"value":1e999}',
        '{"value":1e-999}',
        '{"value":0.10000000000000001}',
    ],
)
def test_bad_reply_cannot_become_a_success(raw: str) -> None:
    payload, error = sandbox._decode_json_object(httpx.Response(200, content=raw), "/read")
    assert payload is None and error
    assert set(_call(raw)) == {"error"}


def test_valid_numeric_values_survive_both_paths() -> None:
    raw = '{"a":1.10,"b":1e2,"count":9007199254740993,"status":"ok"}'
    expected = json.loads(raw)
    assert sandbox._decode_json_object(httpx.Response(200, content=raw), "/read") == (expected, None)
    assert _call(raw) == expected


def test_bad_media_metadata_cannot_become_an_image() -> None:
    raw = '{"frames":[{"image_b64":"YQ==","timestamp_s":NaN}]}'
    assert bridge._build_media_result(raw) is None
    assert "error" in _call(raw)


def test_invalid_snapshot_leaves_last_good_capture(tmp_path: Path) -> None:
    trace = str(tmp_path / "trial.jsonl")
    saved = Path(sandbox.save_env_snapshot({"files": []}, trace, "T001"))
    before = saved.read_bytes()
    with pytest.raises(ValueError):
        sandbox.save_env_snapshot({"nested": [float("nan")]}, trace, "T001")
    assert saved.read_bytes() == before
    assert list(saved.parent.iterdir()) == [saved]


@pytest.mark.parametrize("target", ["batch_results.json", "batch_summary.json"])
@pytest.mark.parametrize("token", ["NaN", "-Infinity", "1e999"])
def test_batch_checks_validate_unscored_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, token: str
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import run_integration_test as integration

    results = [{"task_id": "T001", "trials": [{"trial": 1, "passed": True}]}]
    summary = {"pass_hat_1": 1, "pass_at_1": 1}
    for name, value in (("batch_results.json", results), ("batch_summary.json", summary)):
        (tmp_path / name).write_text(json.dumps(value), encoding="utf-8")
    assert integration._check_batch_artifacts(tmp_path, ["T001"], 1)
    path = tmp_path / target
    raw = path.read_text(encoding="utf-8")
    path.write_text(raw.replace("{", '{"extra":' + token + ",", 1), encoding="utf-8")
    assert not integration._check_batch_artifacts(tmp_path, ["T001"], 1)
