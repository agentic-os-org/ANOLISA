#!/usr/bin/env python3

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

"""Scan claw-eval tasks and print a mapping of 1-based index -> task_id.

The index follows the same ordering as ce_runner's discover_tasks (and the
claw-eval --range slice): task directories that contain a task.yaml are sorted
by directory name, any --prefix filter is applied, and the resulting list is
enumerated starting at 1. discover_tasks filters by --prefix *before* slicing
with --range, so the index is only meaningful together with the same --prefix:
feeding a printed index back into `--range N-N` (under the same --prefix)
locates the same task.

Usage:
    python scripts/task_index_map.py
    python scripts/task_index_map.py --prefix T
    python scripts/task_index_map.py --tasks-dir /path/to/tasks
"""

import argparse
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TASKS_DIR = REPO_ROOT / "claw-eval" / "tasks"


def _has_available_home(raw: str) -> bool:
    """Return True if the home directory referenced by a leading '~' is available."""
    seps = ("/", "\\") if os.name == "nt" else ("/",)
    is_current_user = raw == "~" or any(raw.startswith(f"~{sep}") for sep in seps)
    if os.name == "nt":
        if "USERPROFILE" in os.environ:
            return bool(os.environ["USERPROFILE"].strip())
        if "HOMEPATH" in os.environ:
            return bool(os.environ["HOMEPATH"].strip())
        return is_current_user and bool(os.environ.get("HOME", "").strip())
    if is_current_user:
        if "HOME" in os.environ:
            return bool(os.environ["HOME"].strip())
        try:
            import pwd

            return bool(pwd.getpwuid(os.getuid()).pw_dir.strip())
        except (ImportError, KeyError, AttributeError):
            return False
    sep_index = raw.find("/")
    username = raw[1:] if sep_index < 0 else raw[1:sep_index]
    try:
        import pwd

        return bool(pwd.getpwnam(username).pw_dir.strip())
    except (ImportError, KeyError, AttributeError):
        return False


def _resolve_tasks_dir(value: str | Path) -> Path:
    """Validate and expand a tasks directory path while preserving literal spaces."""
    raw = os.fspath(value)
    if not raw.strip():
        raise ValueError("--tasks-dir must not be empty")
    if "\x00" in raw:
        raise ValueError("--tasks-dir must not contain NUL bytes")
    if not raw.startswith("~"):
        return Path(raw)
    if not _has_available_home(raw):
        raise ValueError(f"cannot expand home directory in --tasks-dir: {raw!r}")
    expanded = os.path.expanduser(raw)
    if expanded.startswith("~"):
        home_env = os.environ.get("HOME", "")
        seps = ("/", "\\") if os.name == "nt" else ("/",)
        if (
            os.name == "nt"
            and home_env.strip()
            and (raw == "~" or any(raw.startswith(f"~{sep}") for sep in seps))
        ):
            suffix = raw[2:].lstrip("/\\") if len(raw) > 1 else ""
            return Path(home_env) / suffix if suffix else Path(home_env)
        raise ValueError(f"cannot expand home directory in --tasks-dir: {raw!r}")
    return Path(expanded)


def _tasks_dir_value(value: str) -> str:
    try:
        _resolve_tasks_dir(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None
    return value


def _prefix_value(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("prefix must not be blank")
    return value


def scan_task_index(tasks_dir: Path | str, prefix: str | None = None) -> list[tuple[int, str]]:
    """Return a list of (index, task_id) pairs.

    task_id is the task directory name. The index is the 1-based position in the
    name-sorted, --prefix-filtered list of task directories. discover_tasks
    applies --prefix *before* slicing with --range, so the index here matches
    discover_tasks / --range semantics: an index printed under --prefix P can be
    fed back into `--range N-N` under the same --prefix P to select the same task.
    """
    if prefix is not None and (not isinstance(prefix, str) or not prefix.strip()):
        raise ValueError("--prefix must not be blank")
    root = _resolve_tasks_dir(tasks_dir)
    if not root.is_dir():
        print(f"ERROR: tasks directory not found: {root}", file=sys.stderr)
        sys.exit(1)

    task_ids = sorted(
        d.name
        for d in root.iterdir()
        # Exclude skipped tasks before assigning positions for --range.
        if _is_batch_task(d)
    )

    if prefix is not None:
        task_ids = [name for name in task_ids if name.startswith(prefix)]

    return list(enumerate(task_ids, start=1))


def _is_batch_task(directory: Path) -> bool:
    """Mirror batch discovery without importing the runner or loading YAML."""
    try:
        root = directory.parent.resolve(strict=True)
        task = directory.resolve(strict=True)
        if task == root or not task.is_relative_to(root) or not task.is_dir():
            return False
        manifest = (task / "task.yaml").resolve(strict=True)
        return manifest.is_relative_to(root) and manifest.is_file()
    except (OSError, RuntimeError):
        # Broken links and loops do not take a position in the batch.
        return False


def print_mapping(mapping: list[tuple[int, str]]) -> None:
    """Print the index -> task_id mapping as a tab-separated table."""
    for index, task_id in mapping:
        print(f"{index}\t{task_id}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Print a mapping of 1-based index -> task_id for claw-eval tasks",
        epilog="Index ordering matches ce_runner discover_tasks (name-sorted, 1-based).",
    )
    parser.add_argument(
        "--tasks-dir",
        type=_tasks_dir_value,
        default=None,
        help=f"Directory containing task subdirectories (default: {TASKS_DIR})",
    )
    parser.add_argument(
        "--prefix",
        type=_prefix_value,
        help="Only print tasks whose name starts with this prefix (e.g. T, M, C). "
             "Indices are assigned over the prefix-filtered list, matching "
             "discover_tasks --prefix + --range semantics.",
    )
    args = parser.parse_args()

    tasks_dir = args.tasks_dir if args.tasks_dir is not None else TASKS_DIR
    mapping = scan_task_index(tasks_dir, prefix=args.prefix)
    if not mapping:
        print("No tasks found matching the filters.", file=sys.stderr)
        return
    # Validate every row before emitting a partial two-column table.
    for _, task_id in mapping:
        if any(ch in task_id for ch in "\t\r\n"):
            parser.error(f"cannot represent directory {task_id!r} in TSV")
        try:
            task_id.encode("utf-8")
        except UnicodeEncodeError:
            parser.error(f"cannot encode directory {task_id!r} as UTF-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print_mapping(mapping)


if __name__ == "__main__":
    main()
