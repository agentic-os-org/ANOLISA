# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Logging configuration for swe-runner."""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import stat
from pathlib import Path

from swe_runner.common.link_ancestors import reject_linked_ancestors
from swe_runner.common.path_validation import has_control_chars, resolve_directory_path, resolve_file_path


class _RunFileHandler(logging.FileHandler):
    """Identify logs owned by the runner when a host reconfigures logging."""

    def _open(self):
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(self.baseFilename, flags, 0o666)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"log_file must not be a symlink: {self.baseFilename!r}") from exc
            if exc.errno == errno.ENXIO:
                raise ValueError(f"log_file must be a regular file: {self.baseFilename!r}") from exc
            raise
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f"log_file must be a regular file: {self.baseFilename!r}")
            return os.fdopen(fd, self.mode, encoding=self.encoding)
        except BaseException:
            os.close(fd)
            raise


def _validate_log_suffix(suffix: str) -> str:
    if not isinstance(suffix, str) or not suffix.strip():
        raise ValueError("log suffix must be a non-empty string")
    if has_control_chars(suffix):
        raise ValueError(f"log suffix must not contain control characters: {suffix!r}")
    seps = tuple(sep for sep in (os.sep, os.altsep) if sep)
    if any(sep in suffix for sep in seps):
        raise ValueError(f"log suffix must not contain path separators: {suffix!r}")
    return suffix


def log_filename(suffix: str | None) -> str:
    """Return the filename shared by log preflight and setup."""
    return "swe-runner.log" if suffix is None else f"swe-runner.{_validate_log_suffix(suffix)}.log"


def _validate_log_destination(log_file: Path) -> None:
    """Reject log destinations that would write through a link or non-regular file."""
    try:
        entry = os.lstat(log_file)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(entry.st_mode):
        raise ValueError(f"log_file must not be a symlink: {str(log_file)!r}")
    if not stat.S_ISREG(entry.st_mode):
        raise ValueError(f"log_file must be a regular file: {str(log_file)!r}")
    if entry.st_nlink != 1:
        raise ValueError(f"log_file must not be a hard link to another file: {str(log_file)!r}")


def _install_handler(log_file: Path, verbose: bool) -> None:
    root = logging.getLogger()
    file_handler = _RunFileHandler(str(log_file), mode="w", encoding="utf-8")

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler.setFormatter(formatter)

    for handler in root.handlers[:]:
        root.removeHandler(handler)
        if isinstance(handler, _RunFileHandler):
            with contextlib.suppress(OSError, ValueError):
                handler.close()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.addHandler(file_handler)


def setup_logging(output_dir: Path | str, verbose: bool = False, suffix: str | None = None) -> None:
    """Configure file-only logging for the application.

    Args:
        output_dir: Directory where the log file will be written.
        verbose: If True, set log level to DEBUG; otherwise INFO.
        suffix: Optional command suffix for the log filename.
    """
    resolved_dir = resolve_directory_path(output_dir, label="output_dir")
    log_file = resolve_file_path(resolved_dir / log_filename(suffix), label="log_file")
    reject_linked_ancestors(log_file, label="log_file")
    _validate_log_destination(log_file)
    resolved_dir.mkdir(parents=True, exist_ok=True)
    _install_handler(log_file, verbose)
