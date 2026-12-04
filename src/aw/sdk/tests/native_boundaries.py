"""Native input and tool-before adoption checks for the configured plugin."""

import argparse
import json
from pathlib import Path

from native_app_config import ready, request


def verify_rejected_attachment(root: Path, port: int, payload: dict) -> None:
    staged = root / "work/staged.zip"
    staged.write_bytes(b"fixture attachment")
    (root / "home/plugins/native-observer/attachment-path").write_text(str(staged))
    (root / "tool-call-id.txt").write_text("attachment")
    (root / "tool-call.json").write_text(json.dumps({
        "name": "send_file_to_user", "arguments": {"file_path": "report.zip"},
    }))
    marker = root / "work/followup.txt"
    marker.write_text("FOLLOWUP_TOOL_RESULT")
    (root / "followup-tool.json").write_text(json.dumps({
        "name": "read_file", "arguments": {"file_path": str(marker)},
    }))
    history = root / "model-requests.jsonl"
    offset = len(history.read_bytes())
    events = request(port, "console/chat", {**payload, "session_id": "attachment"})
    frames = [json.loads(line[6:]) for line in events.splitlines() if line.startswith(b"data: {")]
    final, = [f for f in frames if f.get("object") == "response" and f.get("status") == "completed"]
    outputs = [m["content"][0]["data"] for m in final["output"] if m["type"] == "plugin_call_output"]
    assert [(r["name"], r["state"]) for r in outputs] == [
        ("send_file_to_user", "error"), ("read_file", "success"),
    ]
    assert final["output"][-1]["content"][0]["text"] == "AW acceptance complete."
    first, retry, last = [json.loads(line)["tool_results"] for line in history.read_bytes()[offset:].splitlines()]
    assert first == []
    assert [m["tool_call_id"] for m in retry] == ["attachment"]
    assert "Tool arguments changed after authorization" in str(retry[0]["content"])
    assert str(staged) not in str(retry[0]["content"]) and str(staged).encode() not in events
    assert [m["tool_call_id"] for m in last] == ["attachment", "attachment-next"]
    assert "FOLLOWUP_TOOL_RESULT" in str(last[-1]["content"])


def verify(
    args: argparse.Namespace,
    root: Path,
    ports: list[int],
    payload: dict,
    data: bytes,
    preserved: dict,
    first_reply_seconds: float,
) -> None:
    """Verify admission ordering and denial against actual model/tool side effects."""
    assert b"SYNTHETIC_RAW_SECRET" in data, data.decode()
    if args.long:
        assert first_reply_seconds >= 34
        (root / "model-delay-seconds").unlink()
    requests = root / "model-requests.jsonl"
    models_before = requests.read_text().splitlines()
    marker = root / "work/must-not-exist"
    (root / "tool-call.json").write_text(
        json.dumps(
            {
                "name": "execute_shell_command",
                "arguments": {"command": f"touch {marker}", "timeout": 5},
            }
        )
    )
    (root / "tool-call-id.txt").write_text("denied")
    (root / "deny").touch()
    payload["session_id"] = "denied"
    denied = request(ports[0], "console/chat", payload)
    (args.output / "denied.sse").write_bytes(denied)
    assert not marker.exists() and ready(ports[0])
    if args.boundary == "input":
        assert requests.read_text().splitlines() == models_before
    else:
        assert len(requests.read_text().splitlines()) > len(models_before)
    (root / "deny").unlink()
    payload["session_id"] = "allowed"
    (root / "tool-call-id.txt").write_text("allowed")
    allowed = request(ports[0], "console/chat", payload)
    (args.output / "allowed.sse").write_bytes(allowed)
    assert marker.exists()
    if args.boundary == "before":
        verify_rejected_attachment(root, ports[0], payload)
    assert all(path.read_bytes() == contents for path, contents in preserved.items())
    (args.output / "model-requests.jsonl").write_bytes(requests.read_bytes())
    names = ["configured-boundary", "denied-no-side-effect", "allowed-native-tool"]
    if args.boundary == "before":
        names.append("argument-rejection-continues-turn")
    if args.long:
        names.append("long-model")
    (args.output / "results.json").write_text(
        json.dumps(
            {
                "passed": True,
                "boundary": args.boundary,
                "cases": [{"name": name, "passed": True} for name in names],
                "input_before_model": args.boundary == "input",
                "model_before_aw": args.boundary == "before",
            },
            indent=2,
        )
    )
