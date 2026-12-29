#!/usr/bin/env python3
"""Seed a private source from an immutable flat skill bundle, then run Ledger."""

import argparse
import hashlib
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import cast

_JUNCTION_REPARSE_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if is_junction is not None:
        try:
            if is_junction():
                return True
        except OSError:
            return False
        return False
    if os.name == "nt":
        try:
            return os.lstat(path).st_reparse_tag == _JUNCTION_REPARSE_TAG
        except OSError:
            return False
    return False


def _sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _existing_source_matches(
    source: Path, inventory: dict[str, list[object]]
) -> bool:
    seen = set()
    try:
        paths = sorted(source.rglob("*"))
    except OSError:
        return False
    for path in paths:
        relative = path.relative_to(source)
        if relative == Path(".skillfs-seed.json") or ".skill-meta" in relative.parts:
            continue
        key = relative.as_posix()
        expected = inventory.get(key)
        if expected is None:
            return False
        try:
            mode = path.lstat().st_mode
            if _is_link(path) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                return False
            digest, executable = expected
            if digest is None:
                if not stat.S_ISDIR(mode):
                    return False
            else:
                if not stat.S_ISREG(mode) or (mode & 0o111) != executable:
                    return False
                if _sha256_file(path) != digest:
                    return False
        except (OSError, TypeError, ValueError):
            return False
        seen.add(key)
    return seen == set(inventory)


def seed(package: Path, source: Path) -> list[Path]:
    """Publish the complete seed once; never overwrite an existing Ledger tree."""
    package = package.resolve(strict=True)
    if not package.is_dir():
        raise ValueError(f"package must be a directory: {package}")
    if _is_link(source) or _is_link(source.parent):
        raise ValueError("source must not be a symlink")
    source = source.resolve()
    if (
        source == package
        or source.is_relative_to(package)
        or package.is_relative_to(source)
    ):
        raise ValueError("package and source must be separate trees")
    if source.exists() and not source.is_dir():
        raise ValueError(f"source must be a directory: {source}")
    skills = sorted(p for p in package.iterdir() if not p.name.startswith("."))
    skills = [p for p in skills if p.is_dir() and (p / "SKILL.md").is_file()]
    if not skills:
        raise ValueError(f"no flat skills with SKILL.md found in {package}")
    inventory = {}
    for skill in skills:
        for path in [skill, *sorted(skill.rglob("*"))]:
            mode = path.lstat().st_mode
            if _is_link(path) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise ValueError(f"bundle contains a link or special file: {path}")
            if ".skill-meta" in path.relative_to(package).parts:
                raise ValueError(f"bundle must not supply Ledger state: {path}")
            digest = None
            if path.is_file():
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
            inventory[path.relative_to(package).as_posix()] = [digest, mode & 0o111]

    marker = source / ".skillfs-seed.json"
    if source.exists() and any(source.iterdir()):
        # ponytail: upgrades use a new volume; add migration only with a version policy.
        try:
            marker_mode = marker.lstat().st_mode
            if _is_link(marker) or not stat.S_ISREG(marker_mode):
                raise ValueError("marker is not a regular file")
            recorded = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            raise ValueError(
                "seed differs or is unrecognized; use a new source volume and rescan"
            ) from exc
        if recorded != inventory:
            raise ValueError(
                "seed differs or is unrecognized; use a new source volume and rescan"
            )
        if source.stat().st_uid != os.geteuid() or source.stat().st_mode & 0o077:
            raise ValueError("existing source must be owned by this UID with mode 0700")
        if not _existing_source_matches(source, inventory):
            raise ValueError(
                "seed differs or is unrecognized; use a new source volume and rescan"
            )
    else:
        source.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=".skillfs-seed-", dir=source.parent
        ) as tmp:
            staged = Path(tmp) / "source"
            staged.mkdir(mode=0o700)
            for relative, (checksum, executable) in inventory.items():
                target = staged / relative
                if checksum is None:
                    target.mkdir(mode=0o755)
                    target.chmod(0o755)
                else:
                    # Omit package xattrs, including stale activation on directories.
                    shutil.copyfile(package / relative, target)
                    target.chmod(0o644 | cast(int, executable))
            (staged / marker.name).write_text(
                json.dumps(inventory, sort_keys=True) + "\n", encoding="utf-8"
            )
            # POSIX rename replaces an empty directory atomically and leaves
            # it intact on failure. A nonempty destination still wins.
            staged.rename(source)
    return [source / p.name for p in skills]


def activate(skills: list[Path]) -> None:
    """Use the daemon's real scanner and activation policy without auto-approval."""
    from agent_sec_cli.daemon.jobs.skill_ledger.processor import (
        process_skill_change,
    )
    from agent_sec_cli.daemon.jobs.skill_ledger.protocol import SkillFsChange
    from agent_sec_cli.skill_ledger.config import load_config, save_config

    config = load_config()
    config["enableDefaultSkillDirs"] = False
    config["managedSkillDirs"] = [str(skill) for skill in skills]
    save_config(config)
    for skill in skills:
        result = process_skill_change(
            SkillFsChange(canonical_skill_dir=skill, event_kinds={"reconcile"})
        )
        print(json.dumps(result), flush=True)
        if result["status"] != "processed":
            raise RuntimeError(f"Ledger initialization failed for {skill}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    activate(seed(args.package, args.source))


if __name__ == "__main__":
    main()
