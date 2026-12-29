# SPDX-License-Identifier: Apache-2.0
"""Nonblocking ownership of a shared output until the lock handle closes."""

import errno
import os
from typing import BinaryIO


def lock_output(lock: BinaryIO) -> None:
    """Use the same persistent file for each writer and release on close."""
    try:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
            raise BlockingIOError("Output already in use") from exc
        raise
