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

"""List and group tasks under claw-eval/tasks/ by prefix (T/M/C) and difficulty.

Usage:
    python scripts/list_tasks.py
    python scripts/list_tasks.py --prefix T
    python scripts/list_tasks.py --difficulty hard
"""

import argparse
import errno
import json
import os
import sys
from collections import defaultdict
from pathlib import Path, PureWindowsPath

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
TASKS_DIR = REPO_ROOT / "claw-eval" / "tasks"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from task_paths import expand_script_path, has_control_chars, validate_dir_target  # noqa: E402


def _strip_yaml_comment(value: str) -> str:
    """Remove scalar comments without interpreting hashes inside quoted values."""
    quote = value[0] if value[:1] in ('"', "'") else None
    position = 1 if quote else 0
    while position < len(value):
        character = value[position]
        if quote:
            if quote == '"' and character == "\\":
                position += 2
                continue
            if character == quote:
                if quote == "'" and value[position + 1 : position + 2] == "'":
                    position += 2
                    continue
                quote = None
        elif character == "#" and (position == 0 or value[position - 1] in " \t"):
            return value[:position].rstrip(" \t")
        position += 1
    return value


def _load_yaml_simple(path: Path) -> dict:
    """Minimal YAML parser for flat task.yaml files (no external deps)."""
    import re

    result = {}
    root_indent = None
    with open(path, encoding="utf-8-sig") as f:
        for line_no, line in enumerate(f, 1):
            line = line.rstrip()
            content = line.lstrip(" ")
            if not content or content.startswith("#"):
                continue
            if root_indent is None:
                # A document marker or directive does not set the mapping depth.
                if line.startswith("%") or re.match(r"^---(?:\s|$)", line):
                    continue
                root_indent = len(line) - len(content)
            if len(line) - len(content) != root_indent:
                continue
            line = content
            # Normalize quoted top-level keys without touching nested mappings.
            line = re.sub(r"""^(['"])(\w+)\1[ \t]*:""", r"\2:", line)
            # Stop at nested structures (prompt:, tools:, services:, etc.)
            if re.match(r"^\w", line) and ":" in line:
                key, _, value = line.partition(":")
                key = key.strip()
                if key in ("task_id", "task_name", "difficulty", "category"):
                    value = _strip_yaml_comment(value.strip(" \t"))
                else:
                    value = value.strip()
                # Remove only the matching outer quote delimiters.
                if len(value) >= 2 and value[0] in ('"', "'") and value[-1] == value[0]:
                    if value[0] == "'":
                        value = value[1:-1].replace("''", "'")
                    elif "\\" in value and key in ("task_id", "task_name", "difficulty", "category"):
                        # Decode JSON-compatible YAML escapes without requiring PyYAML.
                        try:
                            decoded = json.loads(value)
                            decoded.encode("utf-8")
                        except (json.JSONDecodeError, UnicodeEncodeError):
                            value = value[1:-1]
                        else:
                            value = decoded
                    else:
                        value = value[1:-1]
                if key in result:
                    raise ValueError(f"duplicate key {key!r} at line {line_no}")
                result[key] = value
            elif not line.startswith(" ") and not line.startswith("\t"):
                # Top-level key with nested value (e.g. "prompt:")
                key = line.rstrip(":")
                if key in result:
                    raise ValueError(f"duplicate key {key!r} at line {line_no}")
                result[key] = ""
    return result


def _tag_value(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("tag must not be empty")
    return value


def _resolve_tasks_dir(value: str | Path) -> Path:
    """Validate and expand a tasks directory path while preserving literal spaces."""
    return expand_script_path(value, label="--tasks-dir", anchor_relative_tilde=True)


def _tasks_dir_value(value: str) -> str:
    try:
        _resolve_tasks_dir(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None
    return value


def _matches_tag(path: Path, tag: str) -> bool:
    try:
        import yaml
    except ImportError:
        raise RuntimeError("Tag filtering requires PyYAML; install the ce-runner dependencies") from None
    try:
        from yaml_validation import load_yaml_unique

        data = load_yaml_unique(path.read_text(encoding="utf-8"))
    except RecursionError:
        print(
            f"WARNING: cannot read tags from {path}: YAML nesting exceeds the decoder limit",
            file=sys.stderr,
        )
        return False
    except (OSError, UnicodeError, ValueError, yaml.YAMLError) as error:
        print(f"WARNING: cannot read tags from {path}: {error}", file=sys.stderr)
        return False
    tags = data.get("tags", []) if isinstance(data, dict) else []
    return isinstance(tags, list) and tag in [
        value for value in tags if isinstance(value, str)
    ]


def scan_tasks(prefix_filter: str | None = None,
               difficulty_filter: str | None = None,
               tasks_dir: Path | str | None = None, *, tag_filter: str | None = None) -> list[dict]:
    """Scan task directories and return list of task info dicts."""
    root = _resolve_tasks_dir(tasks_dir) if tasks_dir is not None else TASKS_DIR
    try:
        validate_dir_target(root, label="tasks directory", must_exist=True)
    except OSError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)

    tasks = []
    for d in sorted(root.iterdir()):
        if d.is_symlink() or not d.is_dir():
            continue
        task_yaml = d / "task.yaml"
        if task_yaml.is_symlink() or not task_yaml.is_file():
            continue

        try:
            meta = _load_yaml_simple(task_yaml)
        except (OSError, UnicodeError, ValueError) as error:
            print(f"WARNING: cannot read task metadata from {task_yaml}: {error}", file=sys.stderr)
            continue
        task_id = meta.get("task_id", d.name)
        difficulty = meta.get("difficulty", "unknown")
        # Determine prefix from task_id
        prefix = (task_id[0] if task_id else "?").upper()

        if prefix_filter and prefix != prefix_filter.upper():
            continue
        if difficulty_filter and difficulty != difficulty_filter:
            continue
        if tag_filter is not None and not _matches_tag(task_yaml, tag_filter):
            continue

        tasks.append({
            "directory_name": d.name,
            "task_id": task_id,
            "task_name": meta.get("task_name", ""),
            "difficulty": difficulty,
            "prefix": prefix,
            "category": meta.get("category", ""),
            "tags": meta.get("tags", ""),
        })

    return tasks


def print_grouped(tasks: list[dict]):
    """Print tasks grouped by prefix and difficulty."""
    # Group by (prefix, difficulty)
    groups = defaultdict(list)
    for t in tasks:
        groups[(t["prefix"], t["difficulty"])].append(t)

    # Define display order
    prefix_order = ["T", "M", "C"]
    difficulty_order = ["simple", "easy", "medium", "hard", "expert"]

    # Collect all prefixes/difficulties present and sort
    prefixes = sorted({p for p, _ in groups},
                      key=lambda x: prefix_order.index(x) if x in prefix_order else 99)
    difficulties = sorted({d for _, d in groups},
                          key=lambda x: difficulty_order.index(x) if x in difficulty_order else 99)

    total = 0
    for prefix in prefixes:
        prefix_count = 0
        print(f"\n{'='*60}")
        print(f"  Prefix: {prefix}")
        print(f"{'='*60}")

        for difficulty in difficulties:
            items = groups.get((prefix, difficulty), [])
            if not items:
                continue
            count = len(items)
            prefix_count += count
            total += count
            print(f"\n  [{difficulty}] ({count})")
            for item in items:
                print(f"    {item['task_id']}")

        print(f"\n  --- Prefix {prefix} total: {prefix_count}")

    print(f"\n{'='*60}")
    print(f"  Grand total: {total} tasks")
    print(f"{'='*60}\n")


def _utf8_name_error(name: str) -> str | None:
    """Return the reason a directory name cannot be encoded as UTF-8."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError as error:
        return error.reason
    return None


def _machine_name_error(task: dict) -> str | None:
    """Return an actionable error for one machine-output directory name."""
    name = task["directory_name"]
    reason = _utf8_name_error(name)
    if reason is None:
        return None
    return (
        f"cannot represent task directory {name!r} as UTF-8 ({reason}); "
        "rename the directory or exclude it with --prefix, --difficulty, or --tag"
    )


def _validate_machine_output_names(tasks: list[dict], parser: argparse.ArgumentParser) -> None:
    """Reject unrepresentable directory names before writing machine output."""
    for task in tasks:
        message = _machine_name_error(task)
        if message is not None:
            parser.error(message)


def _names_selector_error(name: str, index: int) -> str | None:
    """Return the batch --tasks-file diagnostic for one selected name."""
    # Keep this standalone script in sync with validate_task_dir_name.
    # POSIX permits controls, backslashes and drive-like names that batch
    # rejects. UTF-8-SIG also consumes a BOM at the start of the file.
    if (
        name != name.strip()
        or has_control_chars(name)
        or "\\" in name
        or PureWindowsPath(name).drive
        or (index == 0 and name.startswith("\ufeff"))
    ):
        return f"cannot represent directory {name!r} in --tasks-file"
    return None


def _validate_names_selectors(tasks: list[dict], parser: argparse.ArgumentParser) -> None:
    """Validate every selected name against batch --tasks-file rules."""
    for index, task in enumerate(tasks):
        message = _names_selector_error(task["directory_name"], index)
        if message is not None:
            parser.error(message)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="List and group claw-eval tasks by prefix and difficulty",
    )
    parser.add_argument("--prefix", choices=["T", "M", "C"],
                        help="Filter by task prefix (T, M, or C)")
    parser.add_argument("--difficulty",
                        choices=["simple", "easy", "medium", "hard", "expert"],
                        help="Filter by difficulty")
    parser.add_argument("--tag", type=_tag_value,
                        help="Filter by exact case-sensitive YAML tag list membership")
    parser.add_argument("--tasks-dir", type=_tasks_dir_value, default=None,
                        help="Task root directory (default: claw-eval/tasks)")
    parser.add_argument("--format", choices=["grouped", "json", "names"], default="grouped",
                        help="Grouped text, JSON metadata, or exact directory names")

    args = parser.parse_args()

    try:
        tasks = scan_tasks(prefix_filter=args.prefix, difficulty_filter=args.difficulty,
                           tag_filter=args.tag, tasks_dir=args.tasks_dir)
    except (RuntimeError, ValueError) as error:
        parser.error(str(error))
    if hasattr(sys.stdout, "reconfigure"):
        # A grouped ID can fall back to a surrogate-escaped directory name.
        errors = "backslashreplace" if args.format == "grouped" else "strict"
        sys.stdout.reconfigure(encoding="utf-8", errors=errors)
    if args.format == "json":
        _validate_machine_output_names(tasks, parser)
        print(json.dumps(tasks, ensure_ascii=False, indent=2))
        return
    if args.format == "names":
        # Batch reads one stripped name per line. Validate the entire selection
        # before emitting anything that could select a different set of tasks.
        _validate_machine_output_names(tasks, parser)
        _validate_names_selectors(tasks, parser)
        for task in tasks:
            print(task["directory_name"])
        return
    if not tasks:
        print("No tasks found matching the filters.")
        return

    print_grouped(tasks)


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
            return _report_stdout_failure("task listing", error)
        raise
    except SystemExit as error:
        pending = error
    if sys.stdout is not None:
        try:
            sys.stdout.flush()
        except (OSError, ValueError) as error:
            return _report_stdout_failure("task listing", error)
    if pending is not None:
        raise pending
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_cli())
