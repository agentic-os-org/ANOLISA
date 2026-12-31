"""Run as root in a disposable Linux VM with an unused ws-ckpt state directory.

Set WS_CKPT_DISPOSABLE_VM=1 and put the matching CLI on PATH. This test owns
the daemon and leaves the fixture in the VM for inspection. Run once per backend.
"""

import json
import os
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from fork_lifecycle import cli, fork, receipt, status

STATE = Path("/var/lib/ws-ckpt")


@contextmanager
def daemon(directory: Path) -> Iterator[subprocess.Popen[bytes]]:
    socket = directory / "daemon.sock"
    os.environ["WS_CKPT_SOCKET"] = str(socket)
    with (directory / "daemon.log").open("ab") as log:
        process = subprocess.Popen(
            ["ws-ckpt", "daemon", "--socket", socket], stdout=log, stderr=log
        )
        try:
            deadline = time.monotonic() + 60
            while not socket.is_socket():
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError(f"daemon startup failed, inspect {log.name}")
                time.sleep(0.1)
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                assert process.wait(timeout=60) == 0
            socket.unlink(missing_ok=True)


def main() -> None:
    if os.environ.get("WS_CKPT_DISPOSABLE_VM") != "1" or not __debug__:
        raise RuntimeError("requires an isolated VM with Python assertions enabled")
    if STATE.exists() and any(p.name != "lost+found" for p in STATE.iterdir()):
        raise RuntimeError("refusing to use existing daemon state")
    directory = Path(tempfile.mkdtemp(prefix="ws-ckpt-prune-"))
    print(f"Fixture at {directory}", flush=True)
    root, old, healthy, extra = (directory / n for n in ("a", "b", "other", "more"))
    root.mkdir()
    healthy.mkdir()
    (root / "value").write_text("original")
    (healthy / "value").write_text("unrelated")
    with daemon(directory) as proc:
        cli("init", "-w", healthy)
        cli("init", "-w", root)
        original = status(root)["ws_id"]
        cli("checkpoint", "-w", root, "-s", "start")
        kept = fork(root, "start", old)
        (old / "value").write_text("survivor")
        prune = ("promote", "-w", kept, "--prune-root")
        plan = receipt(*prune, "--dry-run")["plan"]
        # Fail retirement after exchanging the entries but before unregistering A.
        blocker = STATE / "retired" / original
        blocker.parent.mkdir(exist_ok=True)
        blocker.touch(exist_ok=False)
        assert "pending" in cli(*prune, "--confirm", plan["digest"], reject=True)
        assert (root / "value").read_text() == "survivor"
        assert not old.exists() and not old.is_symlink()
        proc.kill()
        proc.wait(timeout=30)
    blocker.unlink()
    old.write_text("user data")
    inode = old.stat().st_ino
    journal = STATE / f"workspace-prune-{kept}.json"
    for attempt in range(2):
        if attempt == 1:
            # Recreate the single journal written before per-tree recovery.
            legacy = json.loads(journal.read_bytes())
            plan = legacy["plan"]
            for member in [plan["target"], plan["root"], *plan["remove"]]:
                member.pop("recovery_pending")
            journal = journal.rename(STATE / "workspace-operation.json")
            journal.write_text(json.dumps(legacy))
        pending = journal.read_bytes()
        with daemon(directory):
            assert old.stat().st_ino == inode and old.read_text() == "user data"
            assert (root / "value").read_text() == "survivor"
            entries = receipt("workspace", "list")["workspaces"]
            assert {n["ws_id"] for n in entries if n["recovery_pending"]} == {
                kept, original
            }
            assert status(kept)["recovery_pending"] and status(root)["recovery_pending"]
            report = receipt("status")["workspaces"]
            assert {w["ws_id"] for w in report if w["provenance"]["recovery_pending"]} == {
                kept, original
            }
            assert "recovery pending" in cli("status", "-w", kept)
            assert "recovery pending" in cli("workspace", "list")
            assert not status(healthy)["recovery_pending"]
            cli("checkpoint", "-w", kept, "-s", "blocked", reject=True)
            cli("recover", "-w", original, "--force", reject=True)
            cli("checkpoint", "-w", healthy, "-s", f"ok-{attempt}")
            assert f"ok-{attempt}" in cli("list", "-w", healthy)
            if attempt == 0:
                other = fork(healthy, "ok-0", extra)
                cli("promote", "-w", other)
                preference = status(extra)["retained_at"]
                assert preference
                # An independent prune must have its own durable record.
                variant = fork(extra, "fork-initial", directory / "variant")
                select = ("promote", "-w", other, "--prune-root")
                preview = receipt(*select, "--dry-run")["plan"]
                assert variant in {node["ws_id"] for node in preview["remove"]}
                cli(*select, "--confirm", preview["digest"])
                assert status(healthy)["ws_id"] == other
        assert journal.read_bytes() == pending
    old.rename(directory / "saved")
    with daemon(directory):
        assert not journal.exists()
        assert status(root)["ws_id"] == kept
        assert not status(root)["recovery_pending"]
        assert status(healthy)["retained_at"] == preference
        assert (directory / "saved").read_text() == "user data"
        assert (root / "value").read_text() == "survivor"
        assert (healthy / "value").read_text() == "unrelated"
        cli("checkpoint", "-w", kept, "-s", "after-repair")
        assert not receipt(*prune)["plan"]["remove"]
    print("Prune isolation and restart recovery passed", flush=True)


if __name__ == "__main__":
    main()
