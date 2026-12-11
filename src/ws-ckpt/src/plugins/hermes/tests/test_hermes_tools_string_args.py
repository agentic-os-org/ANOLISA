import json

from hermes.tools import (
    handle_ws_ckpt_checkpoint,
    handle_ws_ckpt_config,
    handle_ws_ckpt_delete,
    handle_ws_ckpt_diff,
    handle_ws_ckpt_rollback,
)


def test_tool_handlers_reject_non_string_args_cleanly():
    cases = [
        (handle_ws_ckpt_config, {"action": "update", "key": 123}),
        (handle_ws_ckpt_checkpoint, {"id": 123}),
        (handle_ws_ckpt_checkpoint, {"id": "s1", "workspace": 123}),
        (handle_ws_ckpt_rollback, {"target": 123}),
        (handle_ws_ckpt_diff, {"from": 123}),
        (handle_ws_ckpt_diff, {"from": "s1", "to": 456}),
        (handle_ws_ckpt_delete, {"snapshot": 123}),
    ]
    for handler, args in cases:
        payload = json.loads(handler(args))
        assert payload["success"] is False
        assert "must be a string" in payload["error"]
