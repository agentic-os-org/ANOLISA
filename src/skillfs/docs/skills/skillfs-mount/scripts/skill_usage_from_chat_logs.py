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
import json
import os
import sys
from codecs import BOM_UTF8
from collections import Counter
from pathlib import Path


def iter_chat_files(logs_dir: Path):
    pattern = os.path.join(glob.escape(str(logs_dir)), "projects", "*", "chats", "*.jsonl")
    return [path for path in glob.glob(pattern) if Path(path).is_file()]


def parse_function_calls(file_path):
    """Yield (tool_name, skill_name_or_None, timestamp) from a chat log."""
    # Decode each physical line separately so corrupt bytes cannot abort the file.
    with open(file_path, "rb") as f:
        for index, line in enumerate(f):
            if index == 0 and line.startswith(BOM_UTF8):
                line = line[len(BOM_UTF8) :]
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line.decode("utf-8").strip())
            except (UnicodeDecodeError, json.JSONDecodeError):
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
                skill_name = args.get("skill") if isinstance(args, dict) else None
                if not isinstance(skill_name, str) or not skill_name:
                    skill_name = None
                yield tool_name, skill_name, ts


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
        help="Print every tool call, not only skill invocations",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=50,
        help="Show only the top N entries (default: 50)",
    )
    args = parser.parse_args()

    files = iter_chat_files(args.logs_dir)
    if not files:
        print(f"No chat logs found under {args.logs_dir}")
        sys.exit(1)

    skill_counter = Counter()
    tool_counter = Counter()
    total_calls = 0
    file_count = 0

    for fp in files:
        file_count += 1
        for tool_name, skill_name, _ in parse_function_calls(fp):
            total_calls += 1
            tool_counter[tool_name] += 1
            if tool_name == "skill" and skill_name:
                skill_counter[skill_name] += 1

    print(f"Analyzed {file_count} chat sessions under {args.logs_dir}, "
          f"{total_calls} tool calls total\n")

    if args.all_tools:
        print("=== All Tool Call Statistics ===")
        for name, count in tool_counter.most_common(args.top):
            print(f"  {name}: {count}")
        print()

    print("=== Skill Invocation Statistics ===")
    if not skill_counter:
        print("  (no skill invocations found)")
    else:
        for name, count in skill_counter.most_common(args.top):
            print(f"  {name}: {count}")

    print(f"\nTotal skill invocations: {sum(skill_counter.values())}")


if __name__ == "__main__":
    main()
