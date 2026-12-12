"""Observe selected native command Hooks during exactly one CLI -p prompt."""

import json
import os
import socket
import struct
import sys

ADDRESS = "AW_PROMPT_OBSERVER"
LIMIT = 1024 * 1024
FIELDS = {
    "gemini": ("hook_event_name", "session_id", "reason"),
    "kimi": (
        "hook_event_name",
        "client_type",
        "session_id",
        "tool_call_id",
        "tool_name",
        "tool_input",
    ),
    "agy": ("hookEventName", "conversationId", "toolCall"),
}


def peer(sock: socket.socket) -> int:
    pid, uid, _ = struct.unpack(
        "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    )
    if uid != os.geteuid():
        raise ValueError("unexpected peer")
    return pid


def descendant(pid: int, ancestor: int) -> bool:
    for _ in range(64):
        if pid == ancestor:
            return True
        if pid <= 1:
            return False
        with open(f"/proc/{pid}/stat", "rb") as stat:
            pid = int(stat.read().rsplit(b") ", 1)[1].split()[1])
    return False


def capture() -> None:
    """The short-lived CLI child needs only the standard library."""
    owner, host, path = os.environ[ADDRESS].split(":", 2)
    raw = sys.stdin.buffer.read(LIMIT + 1)
    if not 0 < len(raw) <= LIMIT:
        raise ValueError("invalid callback size")
    callback = json.loads(raw)
    if not isinstance(callback, dict):
        raise TypeError("expected a callback object")
    selected = {key: callback[key] for key in FIELDS[host] if key in callback}
    if host == "agy":
        selected["toolCall"] = {
            key: callback["toolCall"][key] for key in ("id", "name", "args")
        }
    data = json.dumps(
        selected, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(8)
        client.connect(path)
        pid = peer(client)
        if pid != int(owner) or not descendant(os.getpid(), pid):
            raise ValueError("unexpected prompt owner")
        # Never retry after sending, even if the acknowledgement is lost.
        client.sendall(struct.pack("!I", len(data)) + data)
        client.shutdown(socket.SHUT_WR)
        if client.recv(1) != b"1":
            raise ValueError("observation failed")


def identity(value: str) -> str:
    import unicodedata

    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value.encode()) > 512
        or any(unicodedata.category(char) == "Cc" for char in value)
    ):
        raise ValueError("invalid native identity")
    return value


def project(host: str, data: dict) -> tuple[str, dict]:
    """Only the owner selects the semantic event and the permitted tool."""
    if not isinstance(data, dict):
        raise TypeError("invalid callback")
    if host == "gemini":
        sid = identity(data["session_id"])
        if data["hook_event_name"] == "SessionStart":
            return "session.start", {"session_id": sid}
        if data["hook_event_name"] == "SessionEnd":
            return "session.end", {
                "session_id": sid,
                "reason": identity(data["reason"]),
            }
        raise ValueError("unexpected session callback")
    if host == "kimi":
        if (
            data["client_type"] != "kimi_code_cli"
            or data["hook_event_name"] != "PreToolUse"
            or data["tool_name"] != "Read"
        ):
            raise ValueError("unexpected Kimi callback")
        sid, call, name, args = (
            data["session_id"],
            data["tool_call_id"],
            "Read",
            data["tool_input"],
        )
    else:
        tool = data["toolCall"]
        if (
            data["hookEventName"] != "PreToolUse"
            or not isinstance(tool, dict)
            or tool["name"] != "read_file"
        ):
            raise ValueError("unexpected Antigravity callback")
        sid, call, name, args = (
            data["conversationId"],
            tool["id"],
            "read_file",
            tool["args"],
        )
    if not isinstance(args, dict):
        raise TypeError("expected a tool argument object")
    return "tool.before", {
        "session_id": identity(sid),
        "call_id": identity(call),
        "name": name,
        "input": args,
    }


async def observe(
    endpoint: str, host: str, pid: int, exited, listener: socket.socket
) -> None:
    # Import the SDK only in the owner, while the CLI starts.
    import asyncio

    from aw_sdk import AwError, Instance
    from aw_sdk.sources import confirm_source_routes, source_capabilities

    events = ["session.start", "session.end"] if host == "gemini" else ["tool.before"]
    caps = source_capabilities(events)
    caps["events"] = {event: ["observe"] for event in events}
    # Each registration owns just one task, so there is no between-task reload.
    instance = Instance(
        endpoint=endpoint,
        target="app",
        availability="required",
        environment={},
        capabilities=caps,
        install=lambda routes: confirm_source_routes(caps, routes),
    )
    session = None
    seen = set()
    acknowledged = 0
    accepting = True

    async def receive(reader, writer) -> None:
        nonlocal session, acknowledged
        try:
            async with asyncio.timeout(8):
                if not descendant(peer(writer.get_extra_info("socket")), pid):
                    raise ValueError("unexpected caller")
                (length,) = struct.unpack("!I", await reader.readexactly(4))
                if not 0 < length <= LIMIT:
                    raise ValueError("invalid frame size")
                event, payload = project(
                    host, json.loads(await reader.readexactly(length))
                )
                if await reader.read(1):
                    raise ValueError("trailing callback data")
                key = event, payload.get("call_id")
                if (
                    session is not None and session != payload["session_id"]
                ) or key in seen:
                    raise ValueError("unrelated or duplicate callback")
                # Reserve before awaiting the Service. An ambiguous failure stays reserved.
                session = payload["session_id"]
                seen.add(key)
                result = await task.emit(event, payload)
                if (
                    result.get("coverage") != "checked"
                    or result.get("decision") != "continue"
                ):
                    raise ValueError("SDK did not confirm continuation")
                # A reported Provider error or skipped step can still allow continuation.
                acknowledged += 1
                writer.write(b"1")
                await writer.drain()
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            RecursionError,
            AwError,
            asyncio.IncompleteReadError,
        ):
            print("AW could not acknowledge a prompt callback.", file=sys.stderr)
        finally:
            writer.close()

    def start(reader, writer) -> None:
        if not accepting:
            writer.close()
            return
        pending.create_task(receive(reader, writer))

    try:
        await instance.connect()
        async with await instance.task() as task:
            server = None
            try:
                # On cancellation, finish draining callbacks before closing the Scope.
                async with asyncio.TaskGroup() as pending:
                    server = await asyncio.start_unix_server(start, sock=listener)
                    try:
                        await asyncio.shield(exited)
                    finally:
                        accepting = False
                        server.close()
            finally:
                if server is not None:
                    await server.wait_closed()
            if not acknowledged or (host == "gemini" and acknowledged != 2):
                print(
                    "AW did not acknowledge a matching callback or a complete session.",
                    file=sys.stderr,
                )
    finally:
        await instance.close()


def run(endpoint: str, host: str, prompt: str) -> int:
    import asyncio
    import subprocess
    import tempfile
    from contextlib import ExitStack

    with ExitStack() as stack:
        env = os.environ.copy()
        try:
            directory = stack.enter_context(
                tempfile.TemporaryDirectory(prefix="aw-prompt-")
            )
            listener = stack.enter_context(socket.socket(socket.AF_UNIX))
            path = directory + "/hook"
            listener.bind(path)
            os.chmod(path, 0o600)
            listener.listen(16)
            listener.setblocking(False)
            env[ADDRESS] = f"{os.getpid()}:{host}:{path}"
        except OSError:
            # Fall back before launching. An existing prompt must never be replayed.
            print("AW prompt channel unavailable.", file=sys.stderr)
            env.pop(ADDRESS, None)
            listener = None

        child = stack.enter_context(
            subprocess.Popen(
                [host, "-p", prompt],
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                env=env,
            )
        )
        return asyncio.run(supervise(endpoint, host, child, listener))


async def supervise(
    endpoint: str, host: str, child, listener: socket.socket | None
) -> int:
    import asyncio
    import signal
    from contextlib import suppress

    # Keep the leader unreaped until the last group signal, even if it exits
    # while its helpers are still running. asyncio subprocesses reap on exit.
    exited = asyncio.create_task(
        asyncio.to_thread(os.waitid, os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
    )
    loop = asyncio.get_running_loop()
    owner = asyncio.current_task()
    interrupted = None

    def interrupt(signum: int) -> None:
        nonlocal interrupted
        if interrupted is None:
            interrupted = signum
            owner.cancel()

    signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    for signum in signals:
        loop.add_signal_handler(signum, interrupt, signum)
    try:
        if listener is not None:
            try:
                await observe(endpoint, host, child.pid, exited, listener)
            except (OSError, ValueError, TypeError, RuntimeError, ImportError):
                print("AW prompt observation unavailable.", file=sys.stderr)
                listener.close()
        # Scope cleanup can replace cancellation with an SDK error.
        if interrupted is None:
            await asyncio.shield(exited)
            status = child.wait()
            return status if status >= 0 else 128 - status
    except asyncio.CancelledError:
        if interrupted is None:
            raise
    finally:
        if interrupted is not None or not exited.done():
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGTERM)
                await asyncio.sleep(2)
                os.killpg(child.pid, signal.SIGKILL)
            await exited
        for signum in signals:
            loop.remove_signal_handler(signum)
    return 128 + interrupted


if __name__ == "__main__":
    if sys.argv[1:] == ["capture"]:
        try:
            capture()
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            sys.exit("AW could not deliver the prompt callback.")
    else:
        if (
            len(sys.argv) != 4
            or sys.argv[2] not in FIELDS
            or not sys.argv[3].strip()
            or sys.argv[3].startswith("-")
        ):
            sys.exit("Usage: observe_prompt.py SOCKET {gemini,agy,kimi} PROMPT")
        sys.exit(run(*sys.argv[1:]))
