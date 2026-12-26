"""Exercise interrupted single-fork deletion in a fresh disposable Btrfs VM."""

import os
import tempfile
from pathlib import Path

from fork_lifecycle import cli, fork, receipt, status
from prune_recovery import STATE, daemon


def main() -> None:
    if os.environ.get("WS_CKPT_DISPOSABLE_VM") != "1" or not __debug__:
        raise RuntimeError("requires an isolated VM with Python assertions enabled")
    if STATE.exists() and any(p.name != "lost+found" for p in STATE.iterdir()):
        raise RuntimeError("refusing to use existing daemon state")
    directory = Path(tempfile.mkdtemp(prefix="ws-ckpt-delete-"))
    print(f"Fixture at {directory}", flush=True)
    root, old, child, healthy = (directory / n for n in ("a", "b", "c", "other"))
    with daemon(directory) as proc:
        for path in (root, healthy):
            path.mkdir()
            (path / "value").write_text(path.name)
            cli("init", "-w", path)
            cli("checkpoint", "-w", path, "-s", "start")
        original = status(root)["ws_id"]
        removed = fork(root, "start", old)
        survivor = fork(old, "fork-initial", child)
        (child / "value").write_text("keep")
        delete = ("workspace", "delete", "-w", removed)
        plan = receipt(*delete, "--dry-run")["plan"]
        assert [node["ws_id"] for node in plan["remove"]] == [removed]
        blocker = STATE / "retired" / removed
        blocker.parent.mkdir(exist_ok=True)
        blocker.touch(exist_ok=False)
        assert "pending" in cli(*delete, "--confirm", plan["digest"], reject=True)
        proc.kill()
        proc.wait(timeout=30)

    blocker.unlink()
    live = old.readlink()
    old.rename(directory / "old-link")
    old.write_text("user data")
    inode = old.stat().st_ino
    journal = STATE / f"workspace-delete-{removed}.json"
    pending = journal.read_bytes()
    independent = directory / "independent"
    for attempt in range(2):
        if attempt == 1:
            # The legacy journal can also outlive the target registration.
            journal = journal.rename(STATE / "workspace-operation.json")
            other_blocker.unlink()
            # Only the unrelated tree may repair its missing link during replay.
            child_target = child.readlink()
            healthy_target = healthy.readlink()
            child.rename(directory / "child-link")
            healthy.rename(directory / "healthy-link")
            index = STATE / "indexes" / survivor / "index.json"
            before = index.stat()
            # An unindexed directory would normally trigger reconciliation.
            orphan = child_target.parent / "snapshots" / survivor / "unindexed"
            orphan.mkdir()
        with daemon(directory):
            assert old.stat().st_ino == inode and old.read_text() == "user data"
            assert live.is_dir()
            entries = receipt("workspace", "list")["workspaces"]
            registered = {n["ws_id"] for n in entries}
            assert removed not in registered
            assert {n["ws_id"] for n in entries if n["recovery_pending"]} == {
                original, survivor
            }
            if attempt == 1:
                assert not child.exists() and not child.is_symlink()
                assert healthy.readlink() == healthy_target
                assert os.path.samestat(before, index.stat())
            edge = status(child)
            assert edge["recovery_pending"] and status(root)["recovery_pending"]
            assert not status(healthy)["recovery_pending"]
            assert edge["source_ws_id"] == original
            assert edge["reconnected_from"]["ws_id"] == removed
            cli("checkpoint", "-w", child, "-s", "blocked", reject=True)
            cli("recover", "-w", root, "--force", reject=True)
            cli("checkpoint", "-w", healthy, "-s", f"ok-{attempt}")
            assert f"ok-{attempt}" in cli("list", "-w", healthy)
            if attempt == 0:
                # Leave two journals for one restart. Only the second can finish.
                other = fork(healthy, "start", independent)
                drop = ("workspace", "delete", "-w", other)
                preview = receipt(*drop, "--dry-run")["plan"]
                other_blocker = STATE / "retired" / other
                other_blocker.touch(exist_ok=False)
                assert "pending" in cli(*drop, "--confirm", preview["digest"], reject=True)
                other_journal = STATE / f"workspace-delete-{other}.json"
                assert other_journal.is_file()
            else:
                assert other not in registered and not other_journal.exists()
                assert not independent.is_symlink() and not independent.exists()
                old.rename(directory / "saved")
                assert "recovery pending" in cli(
                    "fork", "-w", healthy, "-s", "start", "--destination", old,
                    reject=True,
                )
        assert journal.read_bytes() == pending
        if attempt == 1:
            # A normal shutdown must not flush the reserved index either.
            assert os.path.samestat(before, index.stat())
            assert index.stat().st_mtime_ns == before.st_mtime_ns
            orphan.rmdir()

    with daemon(directory):
        assert child.readlink() == child_target
        assert not journal.exists() and not live.exists()
        assert not old.exists() and not old.is_symlink()
        assert (directory / "saved").read_text() == "user data"
        assert (child / "value").read_text() == "keep"
        assert status(root)["ws_id"] == original and not status(root)["recovery_pending"]
        assert status(child)["ws_id"] == survivor and not status(child)["recovery_pending"]
        assert status(child)["source_ws_id"] == original
        assert "ok-1" in cli("list", "-w", healthy)
        cli("checkpoint", "-w", survivor, "-s", "after-repair")
    print("Delete isolation and restart recovery passed", flush=True)


if __name__ == "__main__":
    main()
