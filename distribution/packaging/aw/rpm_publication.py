"""Publish prepared AW RPM outputs together with failure recovery."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import ExitStack
import errno
import fcntl
import os
from pathlib import Path
import shutil
import sys
import tempfile

from common import Cancellation


def _copy_for_publication(source: Path, destination: Path) -> None:
    # Large archives can share storage with the prepared or previous copy.
    try:
        os.link(source, destination, follow_symlinks=False)
    except OSError as error:
        if error.errno not in {errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS}:
            raise
        shutil.copy2(source, destination, follow_symlinks=False)


def publish_outputs(
    outputs: Sequence[tuple[Path, Path, bool]], cancel: Cancellation
) -> None:
    """Stage each file beside its target and restore earlier files on failure."""
    targets = [target for _, target, _ in outputs]
    if len(set(targets)) != len(targets):
        raise ValueError("RPM output paths must be distinct")

    workspaces: dict[Path, Path] = {}
    recovery: set[Path] = set()
    try:
        for parent in sorted({target.parent for target in targets}):
            parent.mkdir(parents=True, exist_ok=True)
            workspaces[parent] = Path(tempfile.mkdtemp(prefix=".aw-rpm-stage-", dir=parent))

        prepared = []
        for index, (source, target, overwrite) in enumerate(outputs):
            cancel.check()
            incoming = workspaces[target.parent] / f"{index}.new"
            _copy_for_publication(source, incoming)
            prepared.append((incoming, target, overwrite))

        with ExitStack() as locks:
            # Use the same directory order for writers with overlapping outputs.
            for parent in workspaces:
                cancel.check()
                fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
                locks.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX)

            backups = {}
            for incoming, target, overwrite in prepared:
                cancel.check()
                if not target.exists() and not target.is_symlink():
                    continue
                if not overwrite:
                    raise ValueError(f"refusing to overwrite existing artifact: {target}")
                if not target.is_file() and not target.is_symlink():
                    raise ValueError(f"RPM output is not a file: {target}")
                saved = incoming.with_suffix(".previous")
                _copy_for_publication(target, saved)
                backups[target] = saved

            try:
                for incoming, target, _ in prepared:
                    cancel.check()
                    os.replace(incoming, target)
                cancel.check()
            except BaseException:
                errors = []
                for incoming, target, _ in reversed(prepared):
                    # A successful rename consumes the prepared name.
                    if incoming.exists():
                        continue
                    try:
                        if saved := backups.get(target):
                            os.replace(saved, target)
                        else:
                            target.unlink(missing_ok=True)
                    except OSError as error:
                        recovery.add(incoming.parent)
                        errors.append(f"{target}: {error}")
                if errors:
                    retained = ", ".join(str(path) for path in sorted(recovery))
                    raise RuntimeError(
                        f"could not restore RPM outputs ({'; '.join(errors)}); "
                        f"recovery files remain in {retained}"
                    )
                raise
    finally:
        for workspace in workspaces.values():
            if workspace not in recovery:
                try:
                    shutil.rmtree(workspace)
                except OSError as error:
                    print(f"could not remove AW RPM staging directory {workspace}: {error}", file=sys.stderr)
