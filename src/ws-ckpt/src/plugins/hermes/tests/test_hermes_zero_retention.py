"""Check duration acknowledgments against the effective workspace policy."""

import json
from unittest.mock import patch

import pytest
from hermes.tools import handle_ws_ckpt_config

ZERO_DURATIONS = ["0d", "00H", "+0m", "0s", "0m", "0h", "0w", "0.0d"]
DISABLED = json.dumps({"schema": "ws-ckpt-policy/v1", "effective": {"is_disabled": True}})
UNPARSEABLE = [
    "",
    "not JSON",
    json.dumps({"schema": "ws-ckpt-policy/v1"}),
    json.dumps({"schema": "ws-ckpt-policy/v2", "effective": {"is_disabled": True}}),
]


def update(value: str, stdout: str, key: str = "maxSnapshotsDuration") -> str:
    args = {"action": "update", "key": key, "value": value}
    with patch("hermes.tools._require_workspace", return_value=("/ws", None)), patch(
        "hermes.tools._run_ws_ckpt_cmd", return_value=(True, stdout)
    ) as cmd:
        result = json.loads(handle_ws_ckpt_config(args))
    cmd.assert_called_once()
    assert result["success"] is True
    assert "auto-cleanup enabled" not in result["output"]
    return result["output"]


@pytest.mark.parametrize("value", [*ZERO_DURATIONS, "7d"])
def test_effective_policy_disabled(value: str) -> None:
    assert f"(auto-cleanup disabled, keep {value})" in update(value, DISABLED)


@pytest.mark.parametrize("value", ZERO_DURATIONS)
def test_zero_without_json(value: str) -> None:
    assert "auto-cleanup status unknown" in update(value, "not JSON")


def test_age_policy_missing_is_disabled() -> None:
    effective = {"auto_cleanup_keep": {"mode": "age", "raw": "0d", "secs": 0}}
    update("0d", json.dumps({"schema": "ws-ckpt-policy/v1", "effective": effective}))


@pytest.mark.parametrize(("key", "value"), [("maxSnapshotsNum", "7"), ("maxSnapshotsDuration", "7d")])
def test_unparseable_update_output_is_unknown(key: str, value: str) -> None:
    for stdout in UNPARSEABLE:
        assert "auto-cleanup status unknown" in update(value, stdout, key)
