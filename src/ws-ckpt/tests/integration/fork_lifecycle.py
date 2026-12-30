"""Exercise one fresh fork family against a running disposable Btrfs daemon.

Run with the matching ws-ckpt CLI on PATH. This test confirms destructive
operations only on the new family. A failure leaves the fixture for inspection.
"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any


def cli(*args: str | Path, reject: bool = False) -> str:
    process = subprocess.run(
        ["ws-ckpt", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if (process.returncode != 0) != reject:
        raise AssertionError((args, process.stdout, process.stderr))
    return process.stderr if reject else process.stdout


def receipt(*args: str | Path) -> dict[str, Any]:
    return json.loads(cli(*args, "--format", "json"))


def fork(parent: Path, snapshot: str, path: Path) -> str:
    return receipt("fork", "-w", parent, "-s", snapshot, "--destination", path)["ws_id"]


def status(path: str | Path) -> dict[str, Any]:
    return receipt("status", "-w", path)["workspaces"][0]["provenance"]


def fork_checkpoint(path: Path) -> dict[str, Any]:
    nodes = receipt("tree", "-w", path, "-s", "fork-initial", "--all")["nodes"]
    return next(node for node in nodes if node["target"])


def main() -> None:
    directory = Path(tempfile.mkdtemp(prefix="ws-ckpt-forks-"))
    print(f"Fixture at {directory}", flush=True)
    root, a, b, c = (directory / name for name in ("root", "a", "b", "c"))
    root.mkdir()
    (root / "data").write_text("initial")
    cli("init", "-w", root)
    root_id = status(root)["ws_id"]
    cli("checkpoint", "-w", root, "-s", "before-edit")
    (root / "data").write_text("new head")
    cli("checkpoint", "-w", root, "-s", "after-edit")
    first = fork(root, "before", a)
    cli("promote", "-w", root, "--prune-root", "--dry-run", reject=True)
    sibling = fork(root, "before-edit", b)
    survivor = fork(a, "fork-initial", c)
    assert len({root_id, first, sibling, survivor}) == 4
    assert (c / "data").read_text() == "initial"
    (b / "data").write_text("sibling")
    (c / "data").write_text("candidate")
    assert (a / "data").read_text() == "initial"
    assert (root / "data").read_text() == "new head"
    assert len(receipt("tree", "-w", c)["nodes"]) == 2
    assert len(receipt("tree", "-w", c, "--all")["nodes"]) == 4
    local = receipt("tree", "-w", c, "-s", "fork")["nodes"]
    assert len(local) == 1 and local[0]["initial"] and local[0]["head"]

    cli("promote", "-w", b)
    marked = status(b)["retained_at"]
    cli("promote", "-w", b)
    assert marked and status(b)["retained_at"] == marked
    cli("workspace", "delete", "-w", root, "--dry-run", reject=True)
    delete = ("workspace", "delete", "-w", a)
    plan = receipt(*delete, "--dry-run")["plan"]
    assert [n["ws_id"] for n in plan["remove"]] == [first]
    assert "no confirmation" in cli(*delete, reject=True)
    cli(*delete, "--confirm", plan["digest"])
    assert not a.is_symlink()
    assert status(c)["source_ws_id"] == root_id
    assert status(c)["source_available"]
    assert status(c)["reconnected_from"]["ws_id"] == first
    assert fork_checkpoint(c)["initial"]
    assert first in cli("tree", "-w", c)
    replacement = fork(root, "before", a)
    assert replacement != first

    cli("delete", "-w", root, "-s", "before-edit", "--force")
    assert not status(c)["source_available"]
    cli("checkpoint", "-w", root, "-s", "before-edit")
    assert not status(c)["source_available"]
    assert not status(b)["source_available"]
    cli("rollback", "-w", c, "-s", "fork-initial")
    assert (c / "data").read_text() == "initial"
    assert (b / "data").read_text() == "sibling"
    prune = ("promote", "-w", c, "--prune-root")
    old = receipt(*prune, "--dry-run")["plan"]
    assert "no confirmation" in cli(*prune, reject=True)
    assert status(b)["retained_at"] == marked
    (c / "data").write_text("chosen")
    cli("checkpoint", "-w", c, "-s", "chosen")
    assert "plan changed" in cli(*prune, "--confirm", old["digest"], reject=True)
    plan = receipt(*prune, "--dry-run")["plan"]
    assert plan["previous"] == sibling
    assert plan["target"]["ws_id"] == survivor
    assert plan["remove"][-1]["ws_id"] == root_id
    assert {n["ws_id"] for n in plan["remove"]} == {root_id, replacement, sibling}
    cli(*prune, "--confirm", plan["digest"])
    assert not any(p.is_symlink() for p in (a, b, c))
    assert (root / "data").read_text() == "chosen"
    assert status(root)["ws_id"] == survivor and status(root)["retained_at"]
    assert fork_checkpoint(root)["initial"]
    assert "chosen" in cli("list", "-w", survivor)
    assert not receipt("promote", "-w", root, "--prune-root")["plan"]["remove"]
    # Keep the already promoted root across another round of exploration.
    link_inode = root.lstat().st_ino
    candidate = fork(root, "chosen", a)
    repeat = ("promote", "-w", survivor, "--prune-root")
    stale = receipt(*repeat, "--dry-run")["plan"]
    other = fork(root, "chosen", b)
    assert "plan changed" in cli(*repeat, "--confirm", stale["digest"], reject=True)
    cli("promote", "-w", a)
    plan = receipt(*repeat, "--dry-run")["plan"]
    assert plan == receipt("promote", "-w", root, "--prune-root", "--dry-run")["plan"]
    assert {n["ws_id"] for n in plan["remove"]} == {candidate, other}
    assert "no confirmation" in cli(*repeat, reject=True)
    cli("promote", "-w", root, "--prune-root", "--confirm", plan["digest"])
    assert root.lstat().st_ino == link_inode
    assert status(root)["ws_id"] == survivor and status(root)["retained_at"]
    assert not status(root)["recovery_pending"]
    assert (root / "data").read_text() == "chosen" and fork_checkpoint(root)["initial"]
    assert not any(p.is_symlink() or p.exists() for p in (a, b))
    assert not receipt(*repeat)["plan"]["remove"]
    cli("recover", "-w", survivor, "--force")
    assert (root / "data").read_text() == "chosen"
    cli("init", "-w", root)
    cli("checkpoint", "-w", root, "-s", "saved")
    detached = fork(root, "saved", a)
    independent = fork(root, "saved", b)
    (b / "data").write_text("keep sibling")
    leaf = fork(b, "fork-initial", c)
    delete_leaf = ("workspace", "delete", "-w", c)
    before = receipt(*delete_leaf, "--dry-run")["plan"]
    assert [n["ws_id"] for n in before["remove"]] == [leaf]
    cli("recover", "-w", root, "--force")
    assert "plan changed" in cli(*delete_leaf, "--confirm", before["digest"], reject=True)
    for created_after_recovery in (False, True):
        if created_after_recovery:
            leaf = fork(b, "fork-initial", c)
        cli("workspace", "delete", "-w", b, "--dry-run", reject=True)
        cli("promote", "-w", c, "--prune-root", "--dry-run", reject=True)
        plan = receipt(*delete_leaf, "--dry-run")["plan"]
        assert [n["ws_id"] for n in plan["remove"]] == [leaf]
        cli(*delete_leaf, "--confirm", plan["digest"])
        assert not c.is_symlink() and not c.exists()
        assert status(b)["ws_id"] == independent
        assert (b / "data").read_text() == "keep sibling"
        assert not root.is_symlink() and (root / "data").read_text() == "chosen"

    assert fork_checkpoint(b)["initial"]
    cli("checkpoint", "-w", b, "-s", "mark")
    cli("delete", "-w", b, "-s", "fork-initial", "--force")
    (b / "data").write_text("replacement")
    cli("checkpoint", "-w", b, "-s", "fork-initial")
    rebuilt = fork_checkpoint(b)
    assert rebuilt["parent_id"] == "mark" and not rebuilt["initial"]
    (b / "data").write_text("keep sibling")
    cli("promote", "-w", a, "--prune-root", "--dry-run", reject=True)
    plan = receipt(*delete, "--dry-run")["plan"]
    assert [n["ws_id"] for n in plan["remove"]] == [detached]
    cli(*delete, "--confirm", plan["digest"])
    assert not a.is_symlink() and not a.exists()
    assert not root.is_symlink() and (root / "data").read_text() == "chosen"
    assert status(b)["ws_id"] == independent
    assert (b / "data").read_text() == "keep sibling"
    cli("recover", "-w", b, "--force")
    (b / "data").unlink()
    b.rmdir()
    (root / "data").unlink()
    root.rmdir()
    directory.rmdir()


if __name__ == "__main__":
    main()
