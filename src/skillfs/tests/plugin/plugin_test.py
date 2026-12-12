"""Test a mounted plugin with Hermes and optionally compare it with the shell."""

import argparse
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
QUERY = {"query": "quarterly report"}


class Model(BaseHTTPRequestHandler):
    """Ask for one discovered tool and acknowledge only the expected answer."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"object":"list","data":[{"id":"local","object":"model"}]}')

    def do_POST(self):
        if not self.path.endswith("/chat/completions"):
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        message = {"role": "assistant", "content": "No matching tool or result"}
        finish = "stop"
        tools = [t["function"]["name"] for t in request.get("tools", [])]
        matches = [
            name
            for name in tools
            if name.startswith("mcp") and name.endswith("_lookup")
        ]
        last = request["messages"][-1]
        if last["role"] == "tool":
            if "Found quarterly report" in str(last["content"]):
                message["content"] = "REPORT_OK"
        elif len(matches) == 1:
            call = {"name": matches[0], "arguments": json.dumps(QUERY)}
            message["content"] = None
            message["tool_calls"] = [
                {"id": "report", "type": "function", "function": call}
            ]
            finish = "tool_calls"

        base = {"id": "chatcmpl-reports", "model": "local", "created": 1}
        self.send_response(200)
        if request.get("stream"):
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for tool in message.get("tool_calls", []):
                tool["index"] = 0
            for delta, reason in [(message, None), ({}, finish)]:
                choice = {"index": 0, "delta": delta, "finish_reason": reason}
                chunk = dict(base, object="chat.completion.chunk", choices=[choice])
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
        else:
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            choice = {"index": 0, "message": message, "finish_reason": finish}
            self.wfile.write(
                json.dumps(
                    dict(base, object="chat.completion", choices=[choice])
                ).encode()
            )


@contextmanager
def mounted(command, mountpoint):
    with subprocess.Popen(command) as process:
        try:
            deadline = time.monotonic() + 15
            while not mountpoint.is_mount():
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError(f"Mount failed: {command}")
                time.sleep(0.05)
            yield
            subprocess.run(
                ["fusermount3", "-u", "--", mountpoint], check=True, timeout=5
            )
            if process.wait(timeout=10):
                raise RuntimeError(f"Mount exited with {process.returncode}: {command}")
            assert not mountpoint.is_mount(), f"Still mounted: {mountpoint}"
        except BaseException:
            process.kill()
            process.wait(timeout=5)
            detach(mountpoint)
            raise


def detach(path):
    # A disconnected FUSE mount can appear absent to Path.is_mount().
    subprocess.run(
        ["fusermount3", "-uz", "--", path],
        check=False,
        stderr=subprocess.DEVNULL,
        timeout=5,
    )


def verify(data, package):
    messages = [
        json.loads(line) for line in (data / "wire.jsonl").read_text().splitlines()
    ]
    methods = [m["method"] for m in messages]
    assert (
        methods.index("initialize")
        < methods.index("tools/list")
        < methods.index("tools/call")
    )
    (call,) = [m["params"] for m in messages if m["method"] == "tools/call"]
    assert call["name"] == "lookup" and call["arguments"] == QUERY, call
    result = json.loads((data / "result.json").read_text())
    assert result["root"] == result["cwd"] == str(package), result
    assert result["data"] == str(data), result
    assert result["skill"] == (package / "skills/summarize/SKILL.md").read_text()
    assert result["result"] == "Found quarterly report"
    return result


def hermes(home, package):
    profile = home / "hermes"
    (profile / "plugins").mkdir(parents=True)
    (profile / "plugins/reports").symlink_to(package)
    env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "HERMES_HOME": str(profile),
        "HERMES_DISABLE_LAZY_INSTALLS": "1",
        "HTTP_PROXY": "http://127.0.0.1:1",
        "HTTPS_PROXY": "http://127.0.0.1:1",
        "NO_PROXY": "127.0.0.1,localhost",
    }
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        (profile / "config.yaml").write_text(
            "plugins:\n  enabled: [reports]\n"
            "tools:\n  tool_search:\n    enabled: 'off'\n"
            "model:\n  provider: custom\n  default: local\n"
            f"  base_url: http://127.0.0.1:{server.server_port}/v1\n"
        )
        # Use the same interpreter and isolated profile for native Skill discovery.
        python = Path(shutil.which("hermes")).with_name("python")
        discovery = subprocess.run(
            [python, HERE / "discover.py"],
            cwd=home,
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert discovery.returncode == 0 and "mcp:invalid" in discovery.stderr, (
            discovery.stderr
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            chat = subprocess.run(
                [
                    "hermes",
                    "chat",
                    "--oneshot",
                    "--quiet",
                    "--max-turns",
                    "3",
                    "-q",
                    "Find the quarterly report with lookup.",
                ],
                env=env,
                cwd=home,
                text=True,
                stdout=subprocess.PIPE,
                timeout=75,
                check=True,
            )
            assert "REPORT_OK" in chat.stdout, chat.stdout
        finally:
            server.shutdown()
            thread.join()
    (wire,) = (profile / "plugin-data").glob("*/wire.jsonl")
    assert (wire.parent / "offline").exists(), "unavailable server was not attempted"
    return verify(wire.parent, package)


def shell(skillfs, home, package, native):
    data = home / "shell-data"
    tools = home / "docs"
    failed = home / "offline"
    tools.mkdir()
    failed.mkdir()
    launch = [skillfs, "tools", package, "--data-dir", data]
    with mounted([*launch, "docs", tools], tools):
        lookup = tools / "tools/lookup"
        help_text = subprocess.check_output([lookup, "--help"], text=True, timeout=10)
        assert "query" in help_text, help_text
        assert "tools/call" not in (data / "wire.jsonl").read_text(), "help ran a tool"
        assert not (data / "offline").exists(), "unselected server started"

        try:
            sibling = subprocess.run(
                [*launch, "offline", failed],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert sibling.returncode != 0, "offline server unexpectedly succeeded"
            assert (data / "offline").exists(), sibling.stderr
            assert not failed.is_mount(), f"Still mounted: {failed}"
        except BaseException:
            detach(failed)
            raise

        assert (package / "skills/summarize/SKILL.md").read_text() == native["skill"]
        output = subprocess.check_output(
            [lookup], input=json.dumps(QUERY), text=True, timeout=10
        )
        assert native["result"] in output, output
        # Both clients must use the same mount, with separate persistent data.
        result = verify(data, package)
        assert result == dict(native, data=str(data)), result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--with-tools",
        action="store_true",
        help="also check the shell consumer with mcpfs-fusefs",
    )
    args = parser.parse_args()
    if args.with_tools and not shutil.which("mcpfs-fusefs"):
        parser.error("put mcpfs-fusefs on PATH to run the shell check")
    if not __debug__:
        raise SystemExit("Run without -O to enable assertions.")
    if not shutil.which("hermes"):
        raise SystemExit(
            "Put the pinned Hermes virtual environment's bin directory on PATH."
        )
    skillfs = Path(
        os.environ.get("SKILLFS_BIN", HERE.parents[1] / "target/debug/skillfs")
    ).resolve()
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        mount = home / "view"
        config = home / "mount.toml"
        config.write_text(
            f"mountpoint = {json.dumps(str(mount))}\n"
            f"[[packages]]\nroot = {json.dumps(str(HERE / 'reports'))}\n"
        )
        with mounted([skillfs, "mount", "--config", config, "--foreground"], mount):
            package = mount / "plugins/reports"
            native = hermes(home, package)
            if args.with_tools:
                shell(skillfs, home, package, native)
    print("Hermes read the mounted report and called lookup.")
    if args.with_tools:
        print("Shell and Hermes results match.")


if __name__ == "__main__":
    main()
