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
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TASKS_DIR = REPO_ROOT / "claw-eval" / "tasks"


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
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.rstrip()
            if not line or line.startswith("#"):
                continue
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
                result[key] = value
            elif not line.startswith(" ") and not line.startswith("\t"):
                # Top-level key with nested value (e.g. "prompt:")
                key = line.rstrip(":")
                if key not in result:
                    result[key] = ""
    return result


def _tag_value(value: str) -> str:
    tag = value.strip()
    if not tag:
        raise argparse.ArgumentTypeError("tag must not be empty")
    return tag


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


def _matches_tag(path: Path, tag: str) -> bool:
    try:
        import yaml
    except ImportError:
        raise RuntimeError("Tag filtering requires PyYAML; install the ce-runner dependencies") from None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as error:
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
    if not root.is_dir():
        print(f"ERROR: tasks directory not found: {root}", file=sys.stderr)
        sys.exit(1)

    tasks = []
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        task_yaml = d / "task.yaml"
        if not task_yaml.is_file():
            continue

        meta = _load_yaml_simple(task_yaml)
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


def _validate_machine_output_names(tasks: list[dict]) -> None:
    """Reject directory names that cannot be emitted as a UTF-8 task list."""
    for task in tasks:
        name = task["directory_name"]
        try:
            name.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ValueError(
                f"cannot represent directory {name!r} as UTF-8: {error.reason}"
            ) from None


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
    if args.format in ("json", "names") and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if args.format == "json":
        try:
            _validate_machine_output_names(tasks)
        except ValueError as error:
            parser.error(str(error))
        print(json.dumps(tasks, ensure_ascii=False, indent=2))
        return
    if args.format == "names":
        # Batch reads one stripped name per line. Validate the entire selection
        # before emitting anything that could select a different set of tasks.
        try:
            _validate_machine_output_names(tasks)
        except ValueError as error:
            parser.error(str(error))
        for index, task in enumerate(tasks):
            name = task["directory_name"]
            # Batch opens --tasks-file with utf-8-sig, consuming a leading BOM.
            if (name != name.strip() or "\r" in name or "\n" in name
                    or (index == 0 and name.startswith("\ufeff"))):
                parser.error(f"cannot represent directory {name!r} in --tasks-file")
        for task in tasks:
            print(task["directory_name"])
        return
    if not tasks:
        print("No tasks found matching the filters.")
        return

    print_grouped(tasks)


if __name__ == "__main__":
    main()
