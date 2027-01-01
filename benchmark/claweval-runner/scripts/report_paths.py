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

"""Select batch artifacts and validate report script path arguments."""

from __future__ import annotations

import os
import stat
import sys
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


_ASCII_FS = os.name == "posix" and sys.getfilesystemencoding() == "ascii"


def report_fs_path(path: str) -> str:
    """Match UTF-8 configuration text to paths received from the filesystem."""
    if _ASCII_FS:
        # An expanded home or config parent can already contain escaped bytes.
        return os.fsdecode(path.encode("utf-8", "surrogateescape"))
    return path


def report_path_text(path: str | Path) -> str:
    """Recover UTF-8 bytes for display only. Keep the original path for I/O."""
    if _ASCII_FS:
        return os.fsencode(path).decode("utf-8", "backslashreplace")
    return str(path)


def has_control_chars(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def _platform_separators() -> tuple[str, ...]:
    return tuple(s for s in (os.sep, os.altsep) if s)


_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }
)


def _unsafe_windows_name(name: str) -> bool:
    """Reject a final component Windows would retarget or rewrite."""
    if not name or name in (".", ".."):
        return False
    return name.endswith(".") or name.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES


def _valid_home(value: str) -> bool:
    path = Path(value)
    # Path.is_absolute() can accept a UNC prefix without a server or share.
    if path.drive.startswith("\\\\") and (not path.root or "" in path.drive[2:].split("\\")):
        return False
    return not has_control_chars(value) and path.is_absolute()


def has_available_home(raw: str = "~") -> bool:
    """Return True when the home directory referenced by *raw* is usable."""
    if not raw.startswith("~") or has_control_chars(raw):
        return False
    is_current = raw == "~" or any(raw.startswith(f"~{s}") for s in _platform_separators())
    if not is_current:
        if os.name == "nt" or sys.platform == "win32" or raw.startswith("~\\"):
            return False
        sep_idx = raw.find("/")
        user = raw[1:] if sep_idx < 0 else raw[1:sep_idx]
        try:
            import pwd

            pw_dir = pwd.getpwnam(user).pw_dir
        except (ImportError, KeyError, AttributeError, OSError):
            return False
        return _valid_home(pw_dir)

    for key in (("USERPROFILE", "HOMEPATH", "HOME") if os.name == "nt" else ("HOME",)):
        if key in os.environ:
            val = os.environ[key]
            if key == "HOMEPATH":
                drive = os.environ.get("HOMEDRIVE", "")
                if has_control_chars(drive):
                    return False
                val = os.path.join(drive, val)
            return _valid_home(val)
    try:
        home_str = str(Path.home())
    except RuntimeError:
        return False
    return _valid_home(home_str)


def expand_report_path(
    path: str | os.PathLike[str], *, flag: str, anchor_relative_tilde: bool = True
) -> Path:
    """Validate and expand *path* without misdirecting ``~`` or trimming spaces."""
    raw = os.fsdecode(os.fspath(path))
    if "\x00" in raw:
        raise ValueError(f"{flag} must not contain NUL bytes")
    if has_control_chars(raw):
        raise ValueError(f"{flag} must not contain control characters")
    if not raw.strip():
        raise ValueError(f"{flag} must not be empty")
    if _unsafe_windows_name(Path(raw).name):
        raise ValueError(f"{flag} must not name a Windows device or end with a dot: {raw}")
    if raw.startswith("~"):
        tilde_prefixes = tuple(f"~{sep}" for sep in _platform_separators())
        is_current = raw == "~" or raw.startswith(tilde_prefixes)
        if is_current or (os.name != "nt" and not raw.startswith("~\\")):
            if not has_available_home(raw):
                raise ValueError(f"Cannot resolve {flag}: home directory is unavailable or blank")
            if os.name == "nt" and os.path.splitdrive(raw[1:].lstrip("/\\"))[0]:
                raise ValueError(f"{flag} cannot specify a drive after '~': {raw!r}")
            try:
                expanded = os.path.expanduser(raw)
            except (RuntimeError, OSError) as exc:
                raise ValueError(
                    f"Cannot resolve {flag}: home directory is unavailable or blank"
                ) from exc
            if expanded.startswith("~") and os.name == "nt" and is_current:
                home_env = os.environ.get("HOME", "")
                if _valid_home(home_env):
                    expanded = str(Path(home_env) / raw[1:].lstrip("/\\"))
            if not _valid_home(expanded):
                raise ValueError(f"Cannot resolve {flag}: home directory is unavailable or blank")
            if _unsafe_windows_name(Path(expanded).name):
                raise ValueError(f"{flag} must not name a Windows device or end with a dot: {raw}")
            return Path(expanded)
    resolved = Path(raw)
    if anchor_relative_tilde and not resolved.is_absolute() and resolved.parts and resolved.parts[0].startswith("~"):
        return Path.cwd() / resolved
    return resolved


def _check_ancestors(path: Path, *, flag: str) -> None:
    for ancestor in path.parents:
        try:
            anc_st = os.lstat(ancestor)
        except FileNotFoundError:
            continue
        except NotADirectoryError as exc:
            raise NotADirectoryError(f"{flag} has a non-directory ancestor: {ancestor}") from exc
        if stat.S_ISLNK(anc_st.st_mode):
            try:
                anc_st = os.stat(ancestor)
            except FileNotFoundError as exc:
                raise NotADirectoryError(f"{flag} has a non-directory ancestor: {ancestor}") from exc
        if not stat.S_ISDIR(anc_st.st_mode):
            raise NotADirectoryError(f"{flag} has a non-directory ancestor: {ancestor}")
        break


def validate_file_target(path: Path, *, flag: str, raw: str | os.PathLike[str] | None = None) -> None:
    """Reject directory targets, broken symlinks, non-regular files, and bad ancestors."""
    seps = _platform_separators()
    raw_text = os.fsdecode(os.fspath(raw)) if raw is not None else str(path)
    if _unsafe_windows_name(Path(raw_text).name):
        raise ValueError(f"{flag} must not name a Windows device or end with a dot: {raw_text}")
    bare_home = raw_text == "~" or (
        os.name != "nt" and raw_text.startswith("~") and not raw_text.startswith("~\\") and "/" not in raw_text
    )
    if (
        raw_text.endswith(seps)
        or bare_home
        or raw_text in (".", "..")
        or any(raw_text.endswith((f"{s}.", f"{s}..")) for s in seps)
    ):
        raise IsADirectoryError(f"{flag} is a directory: {raw_text}")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        _check_ancestors(path, flag=flag)
        return
    except NotADirectoryError as exc:
        raise NotADirectoryError(f"{flag} has a non-directory ancestor: {path}") from exc
    target_st = st
    if stat.S_ISLNK(st.st_mode):
        try:
            target_st = os.stat(path)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"{flag} is a broken symlink: {path}") from exc
    if stat.S_ISDIR(target_st.st_mode):
        raise IsADirectoryError(f"{flag} is a directory: {path}")
    if not stat.S_ISREG(target_st.st_mode):
        raise ValueError(f"{flag} must be a regular file: {path}")


def validate_dir_target(path: Path, *, flag: str) -> None:
    """Reject existing non-directory targets, broken symlinks, and non-directory ancestors."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        _check_ancestors(path, flag=flag)
        return
    except NotADirectoryError as exc:
        raise NotADirectoryError(f"{flag} has a non-directory ancestor: {path}") from exc
    target_st = st
    if stat.S_ISLNK(st.st_mode):
        try:
            target_st = os.stat(path)
        except FileNotFoundError as exc:
            raise NotADirectoryError(f"{flag} is a broken symlink: {path}") from exc
    if not stat.S_ISDIR(target_st.st_mode):
        raise NotADirectoryError(f"{flag} is not a directory: {path}")


def iter_trial_traces(directory: Path) -> Iterator[Path]:
    """Skip hidden entries and directories, but propagate scan failures."""
    # Path.glob can hide a read error and make a live run look like an archive.
    with os.scandir(directory) as entries:
        for entry in entries:
            path = Path(entry.path)
            if not entry.name.startswith(".") and path.match("*.jsonl") and entry.is_file():
                yield path


def iter_trial_reports(directory: Path) -> Iterator[Path]:
    """Include hidden JSON reports and propagate errors listing the directory."""
    # Missing a report here can also omit it from the summary's input protection.
    with os.scandir(directory) as entries:
        for entry in entries:
            path = Path(entry.path)
            if path.match("*.json"):
                yield path


def trial_report_path(directory: Path, trace: Path) -> Path:
    return directory / trace.with_suffix(".json").name


def batch_artifacts(directory: Path) -> Iterator[Path]:
    """Files read by batch analysis or resume, including optional inputs."""
    for name in ("batch_results.json", "batch_summary.json", "batch_checkpoint.json", "session_map.json"):
        yield directory / name


def check_batch_output(output: Path, *batches: Path) -> None:
    """Keep a single-file export separate from each selected batch."""
    target = output.resolve()
    for batch in batches:
        # A link can select a batch outside the directory holding the link.
        for directory in {batch.parent, batch.resolve().parent}:
            for artifact in batch_artifacts(directory):
                slot = artifact.resolve()
                # Creating a missing checkpoint disables legacy resume.
                if target == slot or slot in target.parents:
                    raise ValueError(f"would overwrite input file {artifact}")


def check_report_inputs(sources: list[Path], targets: list[Path]) -> None:
    """Reject a collision before the first report can replace an input."""
    # Index file identities once. An input can point at a regular output
    # even when the output itself has no links and a different name.
    inputs = {}
    for source in sources:
        info = source.stat()
        inputs[info.st_dev, info.st_ino] = source

    for target in targets:
        try:
            info = target.stat()
        except FileNotFoundError:
            continue
        source = inputs.get((info.st_dev, info.st_ino))
        if source is not None:
            raise ValueError(f"{target} would overwrite input {source}")


def find_latest_batch_dir(trace_root: Path) -> Path | None:
    """Accept a batch directory or find the child with the newest batch results."""
    try:
        if (trace_root / "batch_results.json").is_file():
            return trace_root
        if not trace_root.is_dir():
            return None
        entries = list(trace_root.iterdir())
    except OSError:
        return None

    candidates: list[tuple[int, int, str, Path]] = []
    for child in entries:
        try:
            results = child / "batch_results.json"
            if child.is_dir() and results.is_file():
                candidates.append(
                    (results.stat().st_mtime_ns, child.stat().st_mtime_ns, child.name, child)
                )
        except OSError:
            continue
    newest = max(candidates, key=lambda item: item[:3], default=None)
    return newest[3] if newest is not None else None

class ExportBusyError(RuntimeError):
    """Raised when another export already reserves the output directory."""


@contextmanager
def reserve_export_directory(output_dir: Path):
    """Hold an exclusive, cross-platform writer reservation for one export."""
    output_dir.mkdir(parents=True, exist_ok=True)
    reservation = output_dir / ".export.lock"
    try:
        reservation.mkdir()
    except FileExistsError as exc:
        raise ExportBusyError(
            f"another export is already in progress for {output_dir}; "
            "retry after it finishes"
        ) from exc
    try:
        yield reservation
    finally:
        try:
            reservation.rmdir()
        except OSError:
            pass
