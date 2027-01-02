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

"""Run a given task in both native (claw-eval) and ce-runner modes, producing trace files.

Supports single-task mode and batch parallel mode.

Usage:
    # Single-task mode (default)
    python scripts/run_task_compare.py T009zh_contact_lookup
    python scripts/run_task_compare.py T009zh_contact_lookup --mode native
    python scripts/run_task_compare.py M019_doc_extraction_radar_chart --sandbox

    # Batch parallel mode
    python scripts/run_task_compare.py --batch --tasks T001zh_email_triage T002zh_invoice
    python scripts/run_task_compare.py --batch --range 1-10 --prefix T
    python scripts/run_task_compare.py --batch --tag general --parallel 8
    python scripts/run_task_compare.py --mode ce-runner --batch --tasks-file tests/input_tasks.txt

    # Specify config file
    python scripts/run_task_compare.py T009zh_contact_lookup --config config_general.yaml
"""

import errno
import argparse
import os
import re
import stat
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

# Repo root
REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from task_paths import is_batch_task_dir  # noqa: E402

CLAW_EVAL_DIR = REPO_ROOT / "claw-eval"
TASKS_DIR = CLAW_EVAL_DIR / "tasks"


def _configure_stdio_safe() -> None:
    """Keep non-UTF-8 consoles from aborting on emoji or model output."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")


def _status_marker(ok: bool) -> str:
    marker = "✅" if ok else "❌"
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        marker.encode(encoding)
    except (LookupError, UnicodeEncodeError):
        return "OK" if ok else "FAIL"
    return marker


def _platform_separators() -> tuple[str, ...]:
    return tuple(sep for sep in (os.sep, os.altsep) if sep)


def _has_control_chars(value: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _valid_home(value: str) -> bool:
    path = Path(value)
    # Path.is_absolute() can accept a UNC prefix without a server or share.
    if path.drive.startswith("\\\\") and (not path.root or "" in path.drive[2:].split("\\")):
        return False
    return bool(value.strip()) and not _has_control_chars(value) and path.is_absolute()


def _is_current_user_tilde(raw: str) -> bool:
    return raw == "~" or any(raw.startswith(f"~{sep}") for sep in _platform_separators())


def _is_bare_home_target(raw: str) -> bool:
    return raw == "~" or (os.name != "nt" and raw.startswith("~") and "/" not in raw and not raw.startswith("~\\"))


def _has_available_home(raw: str) -> bool:
    """Return True if the home directory referenced by a leading '~' is available."""
    is_current = _is_current_user_tilde(raw)
    if os.name == "nt":
        if not is_current:
            return False
        if "USERPROFILE" in os.environ:
            return _valid_home(os.environ["USERPROFILE"])
        if "HOMEPATH" in os.environ:
            drive = os.environ.get("HOMEDRIVE", "")
            if _has_control_chars(drive):
                return False
            return _valid_home(os.path.join(drive, os.environ["HOMEPATH"]))
        return _valid_home(os.environ.get("HOME", ""))
    if not is_current and raw.startswith("~\\"):
        return False
    if is_current and "HOME" in os.environ:
        return _valid_home(os.environ["HOME"])
    try:
        import pwd

        if is_current:
            getuid, getpwuid = getattr(os, "getuid", None), getattr(pwd, "getpwuid", None)
            return callable(getuid) and callable(getpwuid) and _valid_home(getpwuid(getuid()).pw_dir)
        getpwnam = getattr(pwd, "getpwnam", None)
        return callable(getpwnam) and _valid_home(getpwnam(raw[1:].split("/", 1)[0]).pw_dir)
    except (ImportError, KeyError, AttributeError):
        return False


def _require_nonblank(value: str | None, *, label: str) -> str | None:
    if value is None:
        return None
    if _has_control_chars(value):
        raise ValueError(f"{label} must not contain control characters")
    if not value.strip():
        raise ValueError(f"{label} must not be empty")
    return value


def _expand_path(path: str | Path, *, label: str = "path", allow_dir: bool = False) -> Path:
    """Expand leading '~' on the raw string without trimming or re-expanding './~/...'."""
    raw = os.fsdecode(os.fspath(path))
    _require_nonblank(raw, label=label)
    if raw.startswith("~"):
        is_current = _is_current_user_tilde(raw)
        if is_current or (os.name != "nt" and not raw.startswith("~\\")):
            if not _has_available_home(raw):
                raise ValueError(f"cannot expand home directory in {label}: {raw!r}")
            if not allow_dir and _is_bare_home_target(raw):
                raise ValueError(f"{label} must be a file, not a directory: {raw}")
            try:
                expanded = os.path.expanduser(raw)
            except RuntimeError as exc:
                raise ValueError(f"cannot expand home directory in {label}: {raw!r}") from exc
            if expanded.startswith("~"):
                home_env = os.environ.get("HOME", "")
                if os.name == "nt" and is_current and _valid_home(home_env):
                    suffix = raw[2:].lstrip("/\\") if len(raw) > 1 else ""
                    expanded = str(Path(home_env) / suffix if suffix else Path(home_env))
                else:
                    raise ValueError(f"cannot expand home directory in {label}: {raw!r}")
            if not _valid_home(expanded):
                raise ValueError(f"cannot expand home directory in {label}: {raw!r}")
            return Path(expanded)
    candidate = Path(raw)
    if not candidate.is_absolute() and candidate.parts and candidate.parts[0].startswith("~"):
        return Path.cwd() / candidate
    return candidate


def _validate_file_path(value: str | Path, *, label: str, resolve: bool = False) -> str:
    """Validate and normalize a file path option before reading, writing, or running."""
    raw = os.fsdecode(os.fspath(value))
    expanded = _expand_path(raw, label=label)
    seps = _platform_separators()
    if (
        raw.endswith(seps)
        or raw in (".", "..")
        or _is_bare_home_target(raw)
        or any(raw.endswith((f"{s}.", f"{s}..")) for s in seps)
        or expanded.name in (".", "..")
    ):
        raise ValueError(f"{label} must be a file, not a directory: {expanded}")
    try:
        for ancestor in reversed(expanded.parents):
            if not str(ancestor):
                continue
            try:
                anc_st = os.lstat(ancestor)
            except FileNotFoundError:
                continue
            except NotADirectoryError as exc:
                raise ValueError(f"{label} has a non-directory parent: {ancestor}") from exc
            if stat.S_ISLNK(anc_st.st_mode):
                try:
                    anc_st = os.stat(ancestor)
                except FileNotFoundError:
                    raise ValueError(f"{label} has a non-directory parent: {ancestor}") from None
            if not stat.S_ISDIR(anc_st.st_mode):
                raise ValueError(f"{label} has a non-directory parent: {ancestor}")
        try:
            st = os.lstat(expanded)
        except FileNotFoundError:
            st = None
        except NotADirectoryError as exc:
            raise ValueError(f"{label} has a non-directory parent: {expanded.parent}") from exc
        if st is not None:
            if stat.S_ISLNK(st.st_mode):
                try:
                    st = os.stat(expanded)
                except FileNotFoundError:
                    raise ValueError(f"{label} is a broken symlink: {expanded}") from None
            if stat.S_ISDIR(st.st_mode):
                raise ValueError(f"{label} must be a file, not a directory: {expanded}")
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"{label} must be a regular file: {expanded}")
        return str(expanded.resolve()) if resolve else str(expanded)
    except OSError as exc:
        raise ValueError(f"invalid {label} {expanded}: {exc}") from exc


def _validate_task_id(task_id: str, *, label: str = "task") -> str:
    _require_nonblank(task_id, label=label)
    if task_id in (".", "..") or "/" in task_id or "\\" in task_id or ":" in task_id:
        raise ValueError(f"invalid {label} name {task_id!r}: must be a single task directory name")
    return task_id


_RANGE_SELECTOR_RE = re.compile(r"([1-9]\d*)-([1-9]\d*)(?::([1-9]\d*))?")


def _validate_range_selector(range_str: str) -> str:
    """Validate the documented ``L-R`` / ``L-R:STEP`` range syntax."""
    match = _RANGE_SELECTOR_RE.fullmatch(range_str)
    if not match:
        raise ValueError(
            f"invalid --range {range_str!r}: expected L-R or L-R:STEP using positive integers"
        )
    low, high = int(match.group(1)), int(match.group(2))
    if low > high:
        raise ValueError(f"invalid --range {range_str!r}: lower bound exceeds upper bound")
    return range_str


def _validate_batch_selectors(
    task_ids: list[str], filter_str: str | None = None, tag: str | None = None,
    prefix: str | None = None, range_str: str | None = None, sandbox_image: str | None = None,
) -> None:
    for tid in task_ids:
        _validate_task_id(tid, label="--tasks")
    for label, val in (("--filter", filter_str), ("--tag", tag), ("--prefix", prefix),
                       ("--range", range_str), ("--sandbox-image", sandbox_image)):
        _require_nonblank(val, label=label)
    if range_str is not None:
        _validate_range_selector(range_str)


def find_task_dir(task_id: str) -> Path | None:
    """Find task directory by task ID."""
    _validate_task_id(task_id, label="task")
    # Try exact match
    task_dir = TASKS_DIR / task_id
    if is_batch_task_dir(task_dir):
        return task_dir

    # Only use a case-insensitive fallback when it identifies one task.
    if not TASKS_DIR.is_dir():
        return None
    match = None
    for d in TASKS_DIR.iterdir():
        if d.name.lower() == task_id.lower() and is_batch_task_dir(d):
            if match is not None:
                raise ValueError(f"ambiguous task {task_id!r}: use the exact directory name")
            match = d

    return match


def _resolve_config(config: str | None) -> str | None:
    """Resolve config path to absolute, falling back to config_general.yaml."""
    if config is not None:
        return _validate_file_path(config, label="--config", resolve=True)
    default = CLAW_EVAL_DIR / "config_general.yaml"
    return str(default) if default.exists() else None


def run_native(task_dir: Path, config: str | None = None,
               sandbox: bool = False, sandbox_image: str | None = None) -> Path | None:
    """Run task using native claw-eval CLI.

    Returns trace file path or None on failure.
    """
    cmd = [
        "claw-eval", "run",
        "--task", str(task_dir),
    ]

    resolved_config = _resolve_config(config)
    sandbox_image = _require_nonblank(sandbox_image, label="--sandbox-image")
    if resolved_config:
        cmd.extend(["--config", resolved_config])

    if sandbox:
        cmd.append("--sandbox")
        if sandbox_image:
            cmd.extend(["--sandbox-image", sandbox_image])

    print(f"\n{'='*60}")
    print(f"  [native] Running: {' '.join(cmd)}")
    print(f"{'='*60}")

    before = _trace_snapshot([task_dir.name])
    result = subprocess.run(cmd, cwd=str(CLAW_EVAL_DIR))

    if result.returncode != 0:
        print(f"\n[native] {_status_marker(False)} Failed with exit code {result.returncode}")
        return None

    return _find_latest_trace(task_dir.name, dir_pattern=None, before=before)


def run_ce_runner(task_dir: Path, config: str | None = None,
                  sandbox: bool = False, sandbox_image: str | None = None,
                  timeout: int = 600) -> Path | None:
    """Run task using ce-runner.

    Returns trace file path or None on failure.
    """
    cmd = [
        "ce-runner", "run",
        str(task_dir),
        "--timeout", str(timeout),
    ]

    resolved_config = _resolve_config(config)
    sandbox_image = _require_nonblank(sandbox_image, label="--sandbox-image")
    if resolved_config:
        cmd.extend(["--config", resolved_config])

    # ce-runner is always-sandbox; pass only --sandbox-image when caller customizes it
    if sandbox_image:
        cmd.extend(["--sandbox-image", sandbox_image])

    print(f"\n{'='*60}")
    print(f"  [ce-runner] Running: {' '.join(cmd)}")
    print(f"{'='*60}")

    before = _trace_snapshot([task_dir.name])
    result = subprocess.run(cmd, cwd=str(REPO_ROOT))

    if result.returncode != 0:
        print(f"\n[ce-runner] {_status_marker(False)} Failed with exit code {result.returncode}")
        return None

    return _find_latest_trace(task_dir.name, dir_pattern=None, before=before)


_TraceSnapshot = dict[Path, tuple[int, int, int]]


def _trace_snapshot(
    task_ids: list[str], dir_pattern: str | None = None
) -> _TraceSnapshot:
    """Record matching files in one scan, without loading transcript contents."""
    traces_dir = CLAW_EVAL_DIR / "traces"
    if not task_ids or not traces_dir.is_dir():
        return {}

    wanted = set(task_ids)
    snapshot = {}
    for d in traces_dir.iterdir():
        if not d.is_dir():
            continue
        if dir_pattern and not d.name.startswith(dir_pattern):
            continue

        for f in d.glob("*.jsonl"):
            trace_task_id, _, run_id = f.stem.rpartition("_")
            if trace_task_id not in wanted or not run_id:
                continue
            try:
                info = f.stat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                snapshot[f] = (info.st_mtime_ns, info.st_size, info.st_ino)
    return snapshot


def _changed_traces(
    task_ids: list[str], before: _TraceSnapshot | None, dir_pattern: str | None = None
) -> dict[str, Path | None]:
    """Select the latest changed trace per task, even with newer archived files."""
    after = _trace_snapshot(task_ids, dir_pattern)
    latest: dict[str, Path | None] = dict.fromkeys(task_ids)
    for path, stamp in after.items():
        # A successful process can leave an empty placeholder or truncate an
        # old trace. Only require content when comparing against a run snapshot.
        if before is not None and (before.get(path) == stamp or stamp[1] == 0):
            continue
        task_id = path.stem.rpartition("_")[0]
        prior = latest[task_id]
        if prior is None or (stamp[0], str(path)) > (after[prior][0], str(prior)):
            latest[task_id] = path
    return latest


def _find_latest_trace(
    task_id: str, dir_pattern: str | None, before: _TraceSnapshot | None = None
) -> Path | None:
    return _changed_traces([task_id], before, dir_pattern)[task_id]


def _discover_task_dirs(task_ids: list[str]) -> list[Path]:
    """Resolve a list of task IDs to existing task directories."""
    dirs = []
    for tid in task_ids:
        td = find_task_dir(tid)
        if td:
            dirs.append(td)
    return dirs


def _native_prefix_range(prefix: str, range_str: str | None) -> str:
    """Translate the prefix slice into the pinned native CLI's 1-based range."""
    # All matching names form a contiguous block in native discovery order.
    names = sorted(
        d.name for d in TASKS_DIR.iterdir()
        if is_batch_task_dir(d)
    )
    positions = [i for i, name in enumerate(names, 1) if name.startswith(prefix)]
    if range_str:
        match = re.fullmatch(r"(\d+)-(\d+)", range_str)
        if not match:
            raise ValueError("native --prefix requires a range of the form L-R")
        lo, hi = map(int, match.groups())
        if lo < 1 or hi < lo:
            raise ValueError("native --range requires 1 <= L <= R")
        positions = positions[lo - 1:hi]
    if not positions:
        raise ValueError(f"No tasks selected for prefix {prefix!r} and range {range_str!r}")
    return f"{positions[0]}-{positions[-1]}"


def run_native_batch(task_ids: list[str], config: str | None = None,
                     sandbox: bool = False, sandbox_image: str | None = None,
                     timeout: int = 600, parallel: int = 4,
                     trials: int = 1,
                     tag: str = None, range_str: str = None,
                     prefix: str = None, filter_str: str = None,
                     tasks_file: str = None,
                     tasks_dir: str = None) -> dict[str, Path | None]:
    """Run native claw-eval batch mode.

    Uses only parameters supported by both claw-eval and ce-runner:
    --filter, --tag, --range, --trials

    Returns dict mapping task_id -> trace_path. A failed command with no
    explicit task IDs raises CalledProcessError because no row can carry it.
    """
    if parallel <= 0:
        raise ValueError(f"--parallel must be a positive integer, got {parallel}")
    if trials <= 0:
        raise ValueError(f"--trials must be a positive integer, got {trials}")
    if tasks_file is not None:
        raise ValueError(
            "native batch does not support --tasks-file; use --mode ce-runner"
        )
    _validate_batch_selectors(task_ids, filter_str, tag, prefix, range_str, sandbox_image)
    if tasks_dir is not None:
        tasks_dir = str(_expand_path(tasks_dir, label="--tasks-dir", allow_dir=True))

    cmd = [
        "claw-eval", "batch",
        "--parallel", str(parallel),
        "--trials", str(trials),
    ]
    if sandbox:
        cmd.append("--sandbox")
        if sandbox_image:
            cmd.extend(["--sandbox-image", sandbox_image])

    resolved_config = _resolve_config(config)
    if resolved_config:
        cmd.extend(["--config", resolved_config])

    # Task selection - use only mutually supported parameters
    if tasks_dir:
        cmd.extend(["--tasks-dir", tasks_dir])
    elif filter_str:
        cmd.extend(["--filter", filter_str])
    elif tag:
        cmd.extend(["--tag", tag])
    elif prefix:
        cmd.extend(["--range", _native_prefix_range(prefix, range_str)])
    elif range_str:
        cmd.extend(["--range", range_str])
    elif task_ids:
        # Derive --filter from task IDs (substring match, may match MORE
        # tasks than listed; acceptable for integration testing where exact
        # task selection is not required).
        common = os.path.commonprefix(task_ids)
        if len(common) >= 2:
            cmd.extend(["--filter", common])
            print(f"[native-batch] ℹ️  --filter={common!r} (substring match; may include more tasks than {len(task_ids)} listed)")
        else:
            print(f"\n[native-batch] ⚠️  Cannot derive filter from task IDs (no common prefix)")
            return {tid: None for tid in task_ids}

    print(f"\n{'='*60}")
    print(f"  [native-batch] Running: {' '.join(cmd)}")
    print(f"{'='*60}")

    before = _trace_snapshot(task_ids)
    result = subprocess.run(cmd, cwd=str(CLAW_EVAL_DIR))
    if result.returncode != 0:
        print(f"\n[native-batch] {_status_marker(False)} Failed with exit code {result.returncode}")
        if not task_ids:
            raise subprocess.CalledProcessError(result.returncode, cmd)
        return {tid: None for tid in task_ids}

    return _changed_traces(task_ids, before)


def run_ce_runner_batch(task_ids: list[str], config: str | None = None,
                        sandbox: bool = False, sandbox_image: str | None = None,
                        timeout: int = 600, parallel: int = 4,
                        trials: int = 1,
                        tag: str = None, range_str: str = None,
                        prefix: str = None, filter_str: str = None,
                        tasks_file: str = None) -> dict[str, Path | None]:
    """Run ce-runner batch mode.

    Returns dict mapping task_id -> trace_path. A failed command with no
    explicit task IDs raises CalledProcessError because no row can carry it.
    """
    if parallel <= 0:
        raise ValueError(f"--parallel must be a positive integer, got {parallel}")
    if timeout <= 0:
        raise ValueError(f"--timeout must be a positive integer, got {timeout}")
    if trials <= 0:
        raise ValueError(f"--trials must be a positive integer, got {trials}")
    _validate_batch_selectors(task_ids, filter_str, tag, prefix, range_str, sandbox_image)
    if tasks_file is not None:
        tasks_file = _validate_file_path(tasks_file, label="--tasks-file")

    cmd = [
        "ce-runner", "batch",
        "--parallel", str(parallel),
        "--timeout", str(timeout),
        "--trials", str(trials),
    ]
    # ce-runner is always-sandbox; only forward --sandbox-image when caller customizes it
    if sandbox_image:
        cmd.extend(["--sandbox-image", sandbox_image])

    resolved_config = _resolve_config(config)
    if resolved_config:
        cmd.extend(["--config", resolved_config])

    # Task selection - align with run_native_batch: both sides use --filter
    # (substring) derived from task_ids commonprefix so that the two CLIs
    # execute the SAME task set. claw-eval batch only supports --filter/
    # --tag/--range and we explicitly do not pursue exact task selection
    # for integration testing.
    if tasks_file:
        # The child changes to REPO_ROOT. Keep the caller's path and symlinks.
        cmd.extend(["--tasks-file", str(Path(tasks_file).absolute())])
    elif range_str:
        cmd.extend(["--range", range_str])
        if prefix:
            cmd.extend(["--prefix", prefix])
    elif tag:
        cmd.extend(["--tag", tag])
    elif prefix:
        cmd.extend(["--prefix", prefix])
    elif filter_str:
        cmd.extend(["--filter", filter_str])
    elif task_ids:
        # Derive --filter from task IDs (substring match, may match MORE
        # tasks than listed — acceptable for integration testing).
        common = os.path.commonprefix(task_ids)
        if len(common) >= 2:
            cmd.extend(["--filter", common])
            print(f"[ce-runner-batch] ℹ️  --filter={common!r} (substring match; may include more tasks than {len(task_ids)} listed)")
        else:
            print(f"\n[ce-runner-batch] ⚠️  Cannot derive filter from task IDs (no common prefix)")
            return {tid: None for tid in task_ids}

    print(f"\n{'='*60}")
    print(f"  [ce-runner-batch] Running: {' '.join(cmd)}")
    print(f"{'='*60}")

    before = _trace_snapshot(task_ids)
    result = subprocess.run(cmd, cwd=str(REPO_ROOT))
    if result.returncode != 0:
        print(f"\n[ce-runner-batch] {_status_marker(False)} Failed with exit code {result.returncode}")
        if not task_ids:
            raise subprocess.CalledProcessError(result.returncode, cmd)
        return {tid: None for tid in task_ids}

    return _changed_traces(task_ids, before)


def main():
    _configure_stdio_safe()
    parser = argparse.ArgumentParser(
        description="Run tasks in both native and ce-runner modes for comparison",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Single-task mode (default):
  %(prog)s T009zh_contact_lookup
  %(prog)s T009zh_contact_lookup --mode native

Batch mode:
  %(prog)s --batch --tasks T001zh_email_triage T002zh_invoice --parallel 4
  %(prog)s --batch --range 1-10 --prefix T
  %(prog)s --batch --tag general
  %(prog)s --mode ce-runner --batch --tasks-file tests/input_tasks.txt
""",
    )
    parser.add_argument("task", nargs="?", default=None,
                        help="Task ID for single mode (e.g. T009zh_contact_lookup)")
    parser.add_argument("--mode", choices=["native", "ce-runner", "both"],
                        default="both",
                        help="Which mode to run (default: both)")
    parser.add_argument("--batch", action="store_true",
                        help="Run in batch mode (parallel)")
    parser.add_argument("--tasks", nargs="+", default=None,
                        help="List of task IDs for batch mode")
    parser.add_argument("--range", dest="range_str", default=None,
                        help="Numeric ID range for batch (e.g. '1-10')")
    parser.add_argument("--prefix", default=None,
                        help="Task prefix for batch (e.g. 'T', 'C', 'M')")
    parser.add_argument("--tag", default=None,
                        help="Task tag filter for batch (e.g. 'general')")
    parser.add_argument("--filter", dest="filter_str", default=None,
                        help="Substring filter for batch")
    parser.add_argument("--tasks-file", default=None,
                        help="File with task IDs (one per line) for batch")
    parser.add_argument("--parallel", type=int, default=4,
                        help="Parallel workers for batch (default: 4)")
    parser.add_argument("--sandbox", action="store_true",
                        help="Use Docker sandbox mode")
    parser.add_argument("--sandbox-image", default=None,
                        help="Docker image for sandbox")
    parser.add_argument("--timeout", type=int, default=600,
                        help="Agent timeout in seconds")
    parser.add_argument("--config", default=None,
                        help="Path to config.yaml")

    args = parser.parse_args()

    if args.batch and args.task is not None:
        parser.error("use --tasks instead of a positional task with --batch")
    selectors = (
        args.tasks, args.tasks_file, args.range_str, args.prefix, args.tag, args.filter_str
    )
    if not args.batch and any(value is not None for value in selectors):
        parser.error("batch task selectors require --batch")

    if args.parallel <= 0:
        print(f"--parallel must be a positive integer, got {args.parallel}", file=sys.stderr)
        sys.exit(1)
    if args.timeout <= 0:
        print(f"--timeout must be a positive integer, got {args.timeout}", file=sys.stderr)
        sys.exit(1)
    try:
        args.config = _resolve_config(args.config)
        args.sandbox_image = _require_nonblank(args.sandbox_image, label="--sandbox-image")
    except ValueError as error:
        print(error, file=sys.stderr)
        sys.exit(1)

    # ── Batch mode ────────────────────────────────────────────────────────
    if args.batch:
        return _run_batch_mode(args)

    # ── Single-task mode ──────────────────────────────────────────────────
    if args.task is None:
        parser.error("task is required in single mode (use --batch for batch mode)")

    try:
        task_dir = find_task_dir(args.task)
    except ValueError as error:
        parser.error(str(error))
    if not task_dir:
        print(f"{_status_marker(False)} Task not found: {args.task}", file=sys.stderr)
        if TASKS_DIR.is_dir():
            print("\nAvailable tasks (first 20):")
            shown = 0
            for d in sorted(TASKS_DIR.iterdir()):
                if is_batch_task_dir(d):
                    if shown >= 20:
                        print("  ...")
                        break
                    print(f"  {d.name}")
                    shown += 1
        sys.exit(1)

    print(f"\nTask: {task_dir.name}")
    print(f"Path: {task_dir}")
    native_sandbox = "sandbox" if args.sandbox else "gateway"
    print(f"Mode: native={native_sandbox}, ce-runner=sandbox (always)")
    print(f"Run:  {args.mode}")

    results = {}
    start_time = time.time()

    try:
        if args.mode in ("native", "both"):
            results["native"] = run_native(
                task_dir, config=args.config, sandbox=args.sandbox, sandbox_image=args.sandbox_image
            )
        if args.mode in ("ce-runner", "both"):
            results["ce-runner"] = run_ce_runner(
                task_dir, config=args.config, sandbox=args.sandbox,
                sandbox_image=args.sandbox_image, timeout=args.timeout,
            )
    except (OSError, ValueError) as error:
        print(f"Cannot run task comparison: {error}", file=sys.stderr)
        sys.exit(1)

    elapsed = time.time() - start_time

    # Summary
    print(f"\n{'='*60}")
    print(f"  Summary")
    print(f"{'='*60}")
    print(f"  Total time: {elapsed:.1f}s")

    for mode, trace_path in results.items():
        if trace_path:
            print(f"  [{mode:10s}] {_status_marker(True)} {trace_path}")
        else:
            print(f"  [{mode:10s}] {_status_marker(False)} No trace generated")

    if results.get("native") and results.get("ce-runner"):
        print(f"\n  You can now compare traces:")
        print(f"    python scripts/check_trace_timestamps.py {results['native']}")
        print(f"    python scripts/check_trace_timestamps.py {results['ce-runner']}")
        print(f"\n  Or run tests:")
        print(f"    pytest tests/test_trace_timestamps.py -v")

    if any(trace is None for trace in results.values()):
        sys.exit(1)


def _run_batch_mode(args) -> None:
    """Run batch comparison for multiple tasks."""
    task_ids = args.tasks or []
    try:
        _validate_batch_selectors(task_ids, args.filter_str, args.tag, args.prefix, args.range_str)
        if args.tasks_file is not None:
            if args.mode != "ce-runner":
                raise ValueError("native batch does not support --tasks-file; use --mode ce-runner")
            args.tasks_file = _validate_file_path(args.tasks_file, label="--tasks-file")
    except ValueError as error:
        print(error, file=sys.stderr)
        sys.exit(1)

    has_filter = any([
        args.tasks_file, args.range_str, args.tag,
        args.prefix, args.filter_str,
    ])

    # The native claw-eval invocation has no --tasks-file support, so a
    # tasks file left task_ids empty here: the native lane ran the ENTIRE
    # corpus while the ce-runner lane ran the file's tasks, and the batch
    # summary was keyed off the empty list. Load the file so both lanes
    # cover the same task set.
    if not task_ids and args.tasks_file:
        with open(args.tasks_file, encoding="utf-8") as f:
            task_ids = [line.strip() for line in f if line.strip()]
        print(f"  Tasks (from --tasks-file):  {len(task_ids)} tasks")

    if not task_ids and not has_filter:
        print(f"{_status_marker(False)} Batch mode requires --tasks, --range, --tag, --prefix, --filter, or --tasks-file",
              file=sys.stderr)
        sys.exit(1)

    selector_groups: list[str] = []
    if task_ids:
        selector_groups.append("--tasks")
    if args.tasks_file:
        selector_groups.append("--tasks-file")
    if args.filter_str:
        selector_groups.append("--filter")
    if args.tag:
        selector_groups.append("--tag")
    if args.prefix or args.range_str:
        selector_groups.append("--prefix/--range")
    if len(selector_groups) > 1:
        if args.mode != "ce-runner" and args.prefix:
            print("Combine native --prefix only with --range for task selection", file=sys.stderr)
        else:
            joined = ", ".join(selector_groups)
            print(
                f"Cannot combine multiple batch task selectors ({joined}); "
                "only --prefix with --range may be combined",
                file=sys.stderr,
            )
        sys.exit(1)

    print(f"\n{'='*60}")
    print(f"  Batch Comparison")
    print(f"{'='*60}")
    native_sandbox = "sandbox" if args.sandbox else "gateway"
    print(f"  Mode:  native={native_sandbox}, ce-runner=sandbox (always)")
    print(f"  Parallel: {args.parallel}")
    print(f"  Timeout: {args.timeout}s")
    if task_ids:
        print(f"  Tasks:  {' '.join(task_ids)}")

    start_time = time.time()
    results: dict[str, dict[str, Path | None]] = {}

    failed = False
    for mode, runner in (
        ("native", run_native_batch),
        ("ce-runner", run_ce_runner_batch),
    ):
        if args.mode not in (mode, "both"):
            continue
        try:
            traces = runner(
                task_ids=task_ids,
                config=args.config,
                sandbox=args.sandbox,
                sandbox_image=args.sandbox_image,
                timeout=args.timeout,
                parallel=args.parallel,
                tag=args.tag,
                range_str=args.range_str,
                prefix=args.prefix,
                filter_str=args.filter_str,
                tasks_file=args.tasks_file,
            )
        except (OSError, ValueError) as error:
            print(f"Cannot run {mode} batch: {error}", file=sys.stderr)
            sys.exit(1)
        except subprocess.CalledProcessError:
            # The other backend should still run in comparison mode.
            failed = True
            continue
        if not task_ids:
            print(f"\n  [{mode}-batch] Command completed without explicit task IDs")
            continue
        for tid, path in traces.items():
            results.setdefault(tid, {})[mode] = path
        succeeded = sum(path is not None for path in traces.values())
        print(f"\n  [{mode}-batch] {succeeded}/{len(traces)} succeeded")

    if not task_ids:
        if failed:
            sys.exit(1)
        return

    elapsed = time.time() - start_time

    # Summary
    print(f"\n{'='*60}")
    print(f"  Batch Summary — {len(results)} tasks, {elapsed:.1f}s")
    print(f"{'='*60}")

    print(f"\n  {'Task':<40s} {'Native':>10s} {'ce-runner':>10s}")
    print(f"  {'─'*40} {'─'*10} {'─'*10}")

    for tid in sorted(results.keys()):
        native_ok = _status_marker(bool(results[tid].get("native")))
        ce_ok = _status_marker(bool(results[tid].get("ce-runner")))
        print(f"  {tid:<40s} {native_ok:>10s} {ce_ok:>10s}")

    if any(v.get("native") and v.get("ce-runner") for v in results.values()):
        print(f"\n  Compare traces:")
        print(f"    python scripts/check_trace_timestamps.py <trace_file>")
        print(f"    pytest tests/test_trace_timestamps.py -v")

    expected_modes = ["native", "ce-runner"] if args.mode == "both" else [args.mode]
    if failed or any(
        results.get(tid, {}).get(mode) is None
        for tid in task_ids
        for mode in expected_modes
    ):
        sys.exit(1)


def _report_stdout_failure(what: str, error: OSError) -> int:
    """Report a failed stdout write and keep shutdown from raising again."""
    try:
        sys.stderr.write("error: cannot write %s: %s\n" % (what, error))
        sys.stderr.flush()
    except (AttributeError, OSError, ValueError):
        pass
    # Python flushes stdout and stderr at shutdown; point both at devnull so
    # a closed pipe cannot raise again and change the exit status.
    for stream in (sys.stdout, sys.stderr):
        try:
            with open(os.devnull, "wb") as devnull:
                os.dup2(devnull.fileno(), stream.fileno())
        except (AttributeError, OSError, ValueError):
            pass
    return 1


def _run_cli() -> int:
    """Run main() and report closed or failed stdout writes with status 1."""
    pending = None
    try:
        main()
    except OSError as error:
        if error.errno == errno.EPIPE or (os.name == "nt" and error.errno == errno.EINVAL and error.filename is None):
            return _report_stdout_failure("task comparison output", error)
        raise
    except SystemExit as error:
        pending = error
    if sys.stdout is not None:
        try:
            sys.stdout.flush()
        except (OSError, ValueError) as error:
            return _report_stdout_failure("task comparison output", error)
    if pending is not None:
        raise pending
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_cli())
