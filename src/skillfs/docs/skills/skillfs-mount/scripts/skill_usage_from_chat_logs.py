#!/usr/bin/env python3
"""Skill-usage counter for copilot-shell-format chat logs.

Reads chat JSONL files (one event per line) and tallies how often each
skill is invoked. Output helps decide which skills belong in the default
SkillFS view.

Expected log layout (copilot-shell / cosh):
    <logs-dir>/projects/*/chats/*.jsonl

Pass --logs-dir to point at any directory that follows this layout. The
default is ~/.copilot-shell, matching cosh's out-of-the-box location.
"""

import argparse
import glob
import heapq
import json
import os
import sys
from collections import Counter
from pathlib import Path


def iter_chat_files(logs_dir: Path):
    pattern = os.path.join(glob.escape(str(logs_dir)), "projects", "*", "chats", "*.jsonl")
    return [path for path in glob.glob(pattern) if Path(path).is_file()]


def _clean_skill_name(value) -> str | None:
    """Return a trimmed non-blank skill name, or None for invalid values."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def parse_function_calls(file_path):
    """Yield (tool_name, skill_name_or_None, timestamp) from a chat log."""
    # Decode each physical line separately so corrupt bytes cannot abort the file.
    with open(file_path, "rb") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line.decode("utf-8").strip())
            except (ValueError, RecursionError):
                # ValueError covers invalid UTF-8, JSON syntax and oversized
                # integers. Excessive nesting can raise RecursionError.
                continue

            # A non-object line (array/scalar) has no message/parts; skip it
            # instead of aborting the whole run.
            if not isinstance(obj, dict):
                continue

            message = obj.get("message", {})
            if not isinstance(message, dict):
                continue
            parts = message.get("parts", [])
            if not isinstance(parts, list):
                continue
            ts = obj.get("timestamp", "")
            for part in parts:
                if not isinstance(part, dict):
                    continue
                fc = part.get("functionCall")
                if not isinstance(fc, dict):
                    continue
                # The tool name is used as a Counter key, so only non-empty
                # strings can be tallied; a list/None (or an empty
                # ``functionCall``) is skipped instead of aborting or being
                # reported as one unnamed tool call.
                tool_name = fc.get("name", "")
                if not isinstance(tool_name, str) or not tool_name:
                    continue

                args = fc.get("args", {})
                skill_name = None
                if (tool_name == "skill" and isinstance(args, dict)
                        and args.get("action", "invoke") == "invoke"):
                    # Cosh SkillTool uses name. Older chat exports use skill;
                    # fall back to the legacy field only when name is missing,
                    # null, or a blank string. A wrong-typed name (list, number,
                    # etc.) is unusable and must not be reattributed.
                    raw_name = args.get("name")
                    if (
                        "name" in args
                        and raw_name is not None
                        and not isinstance(raw_name, str)
                    ):
                        skill_name = None
                    else:
                        skill_name = _clean_skill_name(raw_name) or _clean_skill_name(
                            args.get("skill")
                        )
                yield tool_name, skill_name, ts


def top_counts(counts: Counter, limit: int) -> list:
    """Break ties before the cutoff so glob order cannot decide which names appear."""
    return heapq.nsmallest(max(0, limit), counts.items(), key=lambda x: (-x[1], x[0]))


def main():
    parser = argparse.ArgumentParser(
        description="Count skill invocations across copilot-shell-format chat logs."
    )
    parser.add_argument(
        "--logs-dir",
        type=Path,
        default=Path(os.path.expanduser("~/.copilot-shell")),
        help="Root directory containing projects/*/chats/*.jsonl "
             "(default: ~/.copilot-shell)",
    )
    parser.add_argument(
        "--all-tools",
        action="store_true",
        help="Also show a separate top N list of tool call counts",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=50,
        help="Show the top N entries per list, breaking ties by name (default: 50)",
    )
    args = parser.parse_args()

    files = iter_chat_files(args.logs_dir)
    if not files:
        print(f"No chat logs found under {args.logs_dir}")
        sys.exit(1)

    skill_counter = Counter()
    tool_counter = Counter()
    file_count = 0

    for fp in files:
        # A chat may disappear after discovery or fail partway through a read.
        # Publish its counts only when the entire file has been read.
        tools = Counter()
        skills = Counter()
        try:
            for tool_name, skill_name, _ in parse_function_calls(fp):
                tools[tool_name] += 1
                if tool_name == "skill" and skill_name:
                    skills[skill_name] += 1
        except OSError as exc:
            print(f"Skipping chat log {fp}: {exc}", file=sys.stderr)
            continue
        tool_counter.update(tools)
        skill_counter.update(skills)
        file_count += 1

    if not file_count:
        sys.exit(1)

    total_calls = sum(tool_counter.values())
    print(f"Analyzed {file_count} chat sessions under {args.logs_dir}, "
          f"{total_calls} tool calls total\n")

    if args.all_tools:
        print("=== All Tool Call Statistics ===")
        for name, count in top_counts(tool_counter, args.top):
            print(f"  {name}: {count}")
        print()

    print("=== Skill Invocation Statistics ===")
    if not skill_counter:
        print("  (no skill invocations found)")
    else:
        for name, count in top_counts(skill_counter, args.top):
            print(f"  {name}: {count}")

    print(f"\nTotal skill invocations: {sum(skill_counter.values())}")
    if file_count < len(files):
        sys.exit(1)


if __name__ == "__main__":
    main()
