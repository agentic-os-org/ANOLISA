"""Native input and tool-before adoption checks for the configured plugin."""

import argparse
import concurrent.futures
import json
import time
import shlex
from urllib.parse import quote
from zipfile import ZipFile
from pathlib import Path

from native_app_config import ready, request


def verify_replacement_failure(root: Path, port: int, payload: dict) -> None:
    """An executed tool gets a safe error, then the same turn can continue."""
    marker = root / "work/count"
    source = root / "work/raw.txt"
    (root / "tool-call-id.txt").write_text("failed-replacement")
    (root / "tool-call.json").write_text(json.dumps({
        "name": "execute_shell_command",
        "arguments": {"command": f"echo once >> {marker} && cat {source}", "timeout": 5},
    }))
    followup = root / "followup-tool.json"
    followup.write_text(json.dumps({"name": "read_file", "arguments": {"file_path": str(marker)}}))
    history = root / "model-requests.jsonl"
    offset = history.stat().st_size
    failure = root / "fail"
    failure.touch()
    try:
        events = request(port, "console/chat", {**payload, "session_id": "failed-replacement"})
    finally:
        failure.unlink()
        followup.unlink()
    assert marker.read_text().splitlines() == ["once"]
    context = history.read_bytes()[offset:]
    assert b"SYNTHETIC_RAW_SECRET" not in events + context
    _, retry, last = [json.loads(line)["tool_results"] for line in context.splitlines()]
    assert "AW withheld the tool result" in str(retry[0]["content"])
    assert "once" in str(last[-1]["content"])
    frames = [json.loads(line[6:]) for line in events.splitlines() if line.startswith(b"data: {")]
    final, = [f for f in frames if f.get("object") == "response" and f.get("status") == "completed"]
    assert final["output"][-1]["content"][0]["text"] == "AW acceptance complete."
    states = [m["content"][0]["data"]["state"] for m in final["output"] if m["type"] == "plugin_call_output"]
    assert states == ["error", "success"]


def verify_service_loss(root: Path, port: int, payload: dict) -> None:
    """Remove only the fixture socket during dispatch and recover in the same App."""
    # The configured SDK sends Hook RPCs over the semantic endpoint.
    socket = root / "state/io.sock"
    offline = socket.with_suffix(".offline")
    marker = root / "work/disconnected"
    source = root / "work/raw.txt"
    history = root / "model-requests.jsonl"
    followup = root / "followup-tool.json"
    tool = root / "tool-call.json"

    def shell(command):
        tool.write_text(json.dumps({
            "name": "execute_shell_command", "arguments": {"command": command, "timeout": 5},
        }))

    def run(name):
        (root / "tool-call-id.txt").write_text(name)
        offset = history.stat().st_size
        events = request(port, "console/chat", {**payload, "session_id": name})
        context = history.read_bytes()[offset:]
        assert b"SYNTHETIC_RAW_SECRET" not in events + context
        assert b"AW acceptance complete." in events
        return context

    followup.write_text(json.dumps({"name": "read_file", "arguments": {"file_path": str(marker)}}))
    read = shlex.join(["cat", str(source)])
    shell(f"echo once >> {shlex.quote(str(marker))} && sleep 2 && {read}")
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            reply = pool.submit(run, "disconnect")
            deadline = time.monotonic() + 10
            while not marker.exists():
                assert time.monotonic() < deadline, "tool did not start"
                time.sleep(0.02)
            socket.rename(offline)
            context = reply.result(timeout=45)
        assert marker.read_text().splitlines() == ["once"]
        _, failed, final = [json.loads(line)["tool_results"] for line in context.splitlines()]
        assert "AW withheld" in str(failed[0]["content"])
        assert "once" in str(final[-1]["content"])
        followup.unlink()
        shell(read)
        for index in range(2):
            assert b"The tool was not executed" in run(f"offline-{index}")
    finally:
        if offline.exists():
            offline.rename(socket)
    deadline = time.monotonic() + 15
    attempt = 0
    while b"REVIEWED_SAFE_BODY" not in run(f"recovered-{attempt}"):
        assert time.monotonic() < deadline, "attachment did not recover"
        attempt += 1
        time.sleep(0.2)


def verify_native_attachment(root: Path, port: int, payload: dict) -> None:
    source = root / "report.zip"
    with ZipFile(source, "w") as archive:
        archive.writestr("report.txt", "attachment content")
    staged = root / "home" / "session" / ".attachment-test" / source.name
    staged.parent.mkdir(parents=True)
    staged.write_bytes(source.read_bytes())
    (root / "home/plugins/native-observer/attachment-path").write_text(str(staged))
    (root / "tool-call.json").write_text(json.dumps({
        "name": "send_file_to_user", "arguments": {"file_path": str(source)},
    }))
    for case in ("attachment-copy", "attachment-in-place"):
        (root / "tool-call-id.txt").write_text(case)
        if case == "attachment-in-place":
            (root / "home/plugins/native-observer/stage-in-place").touch()
        events = request(port, "console/chat", {**payload, "session_id": case})
        frames = [json.loads(line[6:]) for line in events.splitlines() if line.startswith(b"data: {")]
        final, = [f for f in frames if f.get("object") == "response" and f.get("status") == "completed"]
        result, = [m["content"][0]["data"] for m in final["output"] if m["type"] == "plugin_call_output"]
        assert result["name"] == "send_file_to_user" and result["state"] == "success", result
        assert staged.as_uri() in json.dumps(result), result
        assert request(port, "files/preview/" + quote(str(staged).lstrip("/"))) == source.read_bytes()
        assert final["output"][-1]["content"][0]["text"] == "AW acceptance complete."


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
