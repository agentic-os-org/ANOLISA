#!/usr/bin/env python3
"""Batch trajectory analysis: find conversation JSONL files in ~/.claude and
~/.qoder, convert to ATIF v1.7, and run the `analyze` CLI on each.

Usage:
    python3 scripts/batch-analyze.py --dim perf [--limit 5] [--min-steps 3]
    python3 scripts/batch-analyze.py --dim cost --dir ~/.claude/projects
    python3 scripts/batch-analyze.py --dim accuracy --file path/to/session.jsonl

Environment variables (forwarded to analyze binary):
    OPENAI_API_KEY, OPENAI_BASE_URL, OPENAI_MODEL
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections import abc, deque
from io import StringIO
from pathlib import Path
from typing import Iterable, Iterator, List, Optional

# ─── Directories to scan ──────────────────────────────────────────────────────

DEFAULT_DIRS = [
    Path.home() / ".claude" / "projects",
    Path.home() / ".qoder" / "projects",
]

_ASCII_ID_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

# ─── JSONL → ATIF conversion ─────────────────────────────────────────────────


def extract_text(content, *, include_tool_results: bool = True) -> str:
    """Extract plain text from message content (string or list of blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") in ("text", "input_text"):
                    text = block.get("text", "")
                    if isinstance(text, str):
                        parts.append(text)
                elif block.get("type") == "tool_result" and include_tool_results:
                    parts.append(extract_text(block.get("content", "")))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return ""


def _user_image_types(content: object) -> list[str]:
    """Only top-level image blocks belong to the user, including in mixed replies."""
    if not isinstance(content, list):
        return []
    return [
        block["type"]
        for block in content
        if isinstance(block, dict) and block.get("type") in ("image", "image_url", "input_image")
    ]


def extract_tool_calls(content) -> list:
    """Extract tool_use blocks as ATIF tool_calls."""
    calls = []
    if not isinstance(content, list):
        return calls
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            calls.append(
                {
                    "tool_call_id": block.get("id", ""),
                    "function_name": block.get("name", ""),
                    "arguments": block.get("input", {}),
                }
            )
    return calls


def declared_tool_failure(envelope: object) -> Optional[bool]:
    """Match agentsight_atif's outcome precedence, including explicit success."""
    if not isinstance(envelope, dict):
        return None
    status = envelope.get("status")
    status_error = isinstance(status, str) and status.lower() == "error"
    flag = envelope.get("is_error", envelope.get("isError"))
    if isinstance(flag, bool):
        return flag or status_error
    success = envelope.get("success")
    if isinstance(success, bool):
        return not success or status_error
    return True if status_error else None


def extract_tool_results(content) -> list:
    """Extract tool_result blocks as ATIF observation results."""
    results = []
    if not isinstance(content, list):
        return results
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            result_content = block.get("content", "")
            if isinstance(result_content, list):
                result_content = " ".join(
                    b.get("text", "")
                    for b in result_content
                    if isinstance(b, dict) and isinstance(b.get("text", ""), str)
                )
            result = {
                "source_call_id": block.get("tool_use_id"),
                "content": str(result_content)[:2000],  # truncate
            }
            outcome = declared_tool_failure(block)
            if outcome is None and isinstance(result_content, str):
                try:
                    outcome = declared_tool_failure(json.loads(result_content))
                except (json.JSONDecodeError, RecursionError):
                    pass
            if outcome is not None:
                result["extra"] = {"is_error": outcome}
            results.append(result)
    return results


def extract_thinking(content) -> Optional[str]:
    """Extract thinking/reasoning content."""
    if not isinstance(content, list):
        return None
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "thinking":
            thinking = block.get("thinking", "")
            if isinstance(thinking, str):
                parts.append(thinking)
    return "\n".join(parts) if parts else None


def _call_id_keys(identifier: str) -> tuple[tuple[str, str], tuple[str, str]]:
    """Index the shared agentsight_atif::same_call_id echo contract."""
    case_key = ("case", identifier.translate(_ASCII_ID_LOWER))
    kind = "separated" if "_" in identifier or "-" in identifier else "plain"
    normalized = "".join(char.lower() for char in identifier if char not in "_-")
    return case_key, (kind, normalized)


def _usage_counters(usage: object) -> dict[str, int]:
    """Retain measured Anthropic counters, including explicit zeros."""
    if not isinstance(usage, dict):
        return {}
    return {
        key: value
        for key in (
            "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"
        )
        if type(value := usage.get(key)) is int and value >= 0
    }


def usage_to_metrics(usage) -> dict:
    """Map a provider usage object onto ATIF metric names."""
    counters = _usage_counters(usage)
    metrics = {}
    for source, target in (
        ("input_tokens", "prompt_tokens"),
        ("output_tokens", "completion_tokens"),
        ("cache_read_input_tokens", "cached_tokens"),
    ):
        if source in counters:
            metrics[target] = counters[source]
    if "prompt_tokens" in metrics:
        # Anthropic reports uncached, read, and created input separately.
        metrics["prompt_tokens"] += counters.get("cache_read_input_tokens", 0)
        metrics["prompt_tokens"] += counters.get("cache_creation_input_tokens", 0)
    elif "cache_creation_input_tokens" in counters:
        # ATIF has no cache-write field; keep the measurement without inventing a prompt total.
        metrics["extra"] = {"cache_creation_input_tokens": counters["cache_creation_input_tokens"]}
    return metrics


def _read_entries(filepath: Path) -> Iterator[dict]:
    """Decode one record at a time so ignored metadata is not retained."""
    with open(filepath, "r", encoding="utf-8-sig", errors="replace") as stream:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except (json.JSONDecodeError, RecursionError, ValueError):
                continue
            if isinstance(parsed, dict):
                yield parsed


def jsonl_to_atif(filepath: Path) -> Optional[dict]:
    """Convert a Claude/Qoder conversation JSONL to ATIF v1.7 dict."""
    entries = _read_entries(filepath)
    try:
        return _entries_to_atif(entries, filepath)
    except OSError:
        # A late read error must not expose a partially converted trajectory.
        return None
    finally:
        entries.close()


def _nonempty_str(value: object) -> str:
    """Return the value when it is a nonempty string, else empty."""
    return value if isinstance(value, str) and value else ""


def _entries_to_atif(entries: Iterable[dict], filepath: Path) -> Optional[dict]:

    # Identity precedence mirrors the local converter: explicit runtime-config
    # metadata wins even when it arrives late, message-level sessionId/version
    # (Claude) come next, and the filename/path only backfills when the
    # transcript carries no metadata at all.
    session_id = ""
    agent_name = ""
    agent_version = ""
    message_session_id = ""
    message_version = ""
    model_name = None
    # Only known Qoder sources use partial accounting. Unidentified exports
    # retain the existing snapshot convention for backward compatibility.
    partial_usage = ".qoder" in filepath.parts or ".qoderwork" in filepath.parts

    pending_steps = []
    unmatched_tool_results = []
    tool_call_steps = {}
    tool_call_aliases = {}
    usage_groups = {}
    request_models = {}
    model_fallbacks = []

    for entry in entries:
        entry_type = entry.get("type", "")

        # Detect agent identity from runtime-config
        if entry_type == "runtime-config":
            if model_name is None:
                model_name = entry.get("model")
            if not session_id:
                session_id = _nonempty_str(entry.get("sessionId"))
            if not agent_version:
                agent_version = _nonempty_str(entry.get("version"))
            entrypoint = entry.get("entrypoint")
            if not agent_name:
                agent_name = _nonempty_str(entrypoint)
            continue

        # Message-level identity (Claude transcripts tag user/assistant
        # records with the real session and CLI version).
        if entry_type in ("user", "assistant"):
            if not message_session_id:
                message_session_id = _nonempty_str(entry.get("sessionId"))
            if not message_version:
                message_version = _nonempty_str(entry.get("version"))

        # Detect mode/config entries (skip)
        if entry_type in ("mode", "permission-mode", "file-history-snapshot", "summary"):
            continue

        # Get message content
        msg = entry.get("message", {})
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", entry_type)
        content = msg.get("content", "")
        timestamp = entry.get("timestamp")

        # Detect model from assistant messages
        if role == "assistant" and msg.get("model"):
            model_name = msg.get("model")

        if role == "user" or entry_type == "user":
            # Tool replies can arrive after other assistant or user records.
            tool_results = extract_tool_results(content)
            unmatched_results = []
            for result in tool_results:
                call_id = result.get("source_call_id")
                owner_id = call_id
                owner = tool_call_steps.get(call_id) if isinstance(call_id, str) else None
                if owner is None and isinstance(call_id, str):
                    case_key, (kind, normalized) = _call_id_keys(call_id)
                    other_kind = "plain" if kind == "separated" else "separated"
                    matches = tool_call_aliases.get(case_key, set()) | tool_call_aliases.get(
                        (other_kind, normalized), set()
                    )
                    # An exact ID wins; an ambiguous echo must not steal a sibling's result.
                    if len(matches) == 1:
                        owner_id = next(iter(matches))
                        owner = tool_call_steps[owner_id]
                if owner is not None:
                    owner.setdefault("observation", {"results": []})["results"].append(result)
                    if isinstance(timestamp, str) and timestamp:
                        for call in owner.get("tool_calls", []):
                            if call.get("tool_call_id") == owner_id:
                                call.setdefault("extra", {})["result_timestamp"] = timestamp
                else:
                    unmatched_results.append(result)

            text = extract_text(content, include_tool_results=False)
            image_types = _user_image_types(content)
            if text.strip() or image_types:
                step = {
                    "timestamp": timestamp,
                    "source": "user",
                    "message": text[:5000] if text.strip() else "[Image attachment]",
                }
                if image_types:
                    step["extra"] = {"image_count": len(image_types), "image_types": image_types}
                if unmatched_results:
                    step["observation"] = {"results": unmatched_results}
                pending_steps.append((step, True))
            elif unmatched_results:
                # Without a real turn to attach to, retain evidence in metadata.
                # A synthetic step would change replay costs and timing windows.
                unmatched_tool_results.append(
                    {"timestamp": timestamp, "results": unmatched_results}
                )

        elif role == "assistant" or entry_type == "assistant":
            # An earlier record can name the model without reporting any usage.
            # Anonymous records have no identity to carry across updates.
            message_id = _nonempty_str(msg.get("id"))
            usage_key = (
                message_id or len(pending_steps),
                _nonempty_str(entry.get("requestId")),
            )
            if message_id and (declared_model := _nonempty_str(msg.get("model"))):
                request_models[usage_key] = declared_model

            text = extract_text(content)
            tool_calls = extract_tool_calls(content)
            thinking = extract_thinking(content)

            # Thinking is part of the turn even when the record carries no
            # text or tool call: Claude Code can stream it in its own record,
            # and dropping the step also dropped the reasoning_content.
            # A measured empty response must survive as well: its usage can
            # advance independently of visible content.
            usage = _usage_counters(msg.get("usage"))
            has_content = bool(text.strip() or tool_calls or thinking)
            if not has_content and not usage:
                continue

            step = {
                "timestamp": timestamp,
                "source": "agent",
                "message": text[:5000] if text else None,
                "model_name": msg.get("model") or model_name,
            }
            if tool_calls:
                step["tool_calls"] = tool_calls
                for call in tool_calls:
                    call_id = call.get("tool_call_id")
                    if isinstance(call_id, str) and call_id:
                        tool_call_steps[call_id] = step
                        for key in _call_id_keys(call_id):
                            tool_call_aliases.setdefault(key, set()).add(call_id)
            if thinking:
                step["reasoning_content"] = thinking[:3000]

            # Usage is attached after the walk: Claude Code splits one API
            # message into several assistant records that repeat (or
            # cumulatively advance) the same usage, so counting each record
            # doubles the cost input.
            if usage:
                usage_groups.setdefault(usage_key, []).append((step, usage))
                if not msg.get("model") and usage_key in request_models:
                    model_fallbacks.append((step, request_models[usage_key]))
            # Cache creation contributes to a prompt total only with a measured
            # input count. Defer an otherwise empty step until accounting is known.
            standalone = has_content or bool(usage.keys() - {"cache_creation_input_tokens"})
            pending_steps.append((step, standalone))

    # Use the same first nonempty declaration as the exported agent identity.
    # Unknown sources retain path-based accounting; later conflicting metadata
    # must not select a different accounting mode from the exported identity.
    if agent_name in ("qoder", "qoderwork", "claude-code"):
        partial_usage = agent_name != "claude-code"

    # Only snapshot sources inherit a model from the same message/request.
    # Qoder reports independent usage, and its identity may be declared late.
    if not partial_usage:
        for step, request_model in model_fallbacks:
            step["model_name"] = request_model

    for records in usage_groups.values():
        if not partial_usage and len(records) > 1:
            merged = {}
            for _, usage in records:
                merged.update(usage)
            records = [(records[-1][0], merged)]
        for step, usage in records:
            metrics = usage_to_metrics(usage)
            if metrics:
                step["metrics"] = metrics

    steps = [step for step, standalone in pending_steps if standalone or "metrics" in step]
    for step_id, step in enumerate(steps, start=1):
        step["step_id"] = step_id

    if not steps and not unmatched_tool_results:
        return None

    # Explicit runtime metadata retains precedence even when it arrives late.
    if not session_id:
        session_id = message_session_id
    if not agent_version:
        agent_version = message_version

    # Detect agent name from path when the transcript names none.
    path_str = str(filepath)
    if not agent_name:
        if ".claude" in path_str:
            agent_name = "claude-code"
        elif ".qoder" in path_str:
            agent_name = "qoder"

    trajectory = {
        "schema_version": "ATIF-v1.7",
        "session_id": session_id or filepath.stem,
        "agent": {
            "name": agent_name or "unknown",
            "version": agent_version,
            "model_name": model_name,
        },
        "steps": steps,
    }
    if unmatched_tool_results:
        trajectory["extra"] = {"unmatched_tool_results": unmatched_tool_results}
    return trajectory


# ─── File discovery ───────────────────────────────────────────────────────────


def export_atif(atif: dict, source: Path, directory: Path) -> Path:
    """Atomically replace the artifact for one canonical source path."""
    directory.mkdir(parents=True, exist_ok=True)
    identity = hashlib.sha256(str(source.resolve()).encode("utf-8")).hexdigest()
    target = directory / f"{identity}.atif.json"
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, prefix=".atif-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(atif, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, target)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return target


def export_files(args: argparse.Namespace) -> None:
    """Run the local export workflow without entering analyzer execution."""
    if args.file:
        files = [Path(args.file)]
    else:
        dirs = [Path(d).expanduser() for d in args.dir] if args.dir else DEFAULT_DIRS
        print(f"Scanning directories: {[str(d) for d in dirs]}", file=sys.stderr)
        files = find_conversation_files(dirs)
        print(f"Found {len(files)} conversation files", file=sys.stderr)
    counts = {"exported": 0, "skipped": 0, "failed": 0}
    for filepath in files[: args.limit]:
        print(f"\n{'='*60}\nFile: {filepath}", file=sys.stderr)
        atif = jsonl_to_atif(filepath)
        if atif is None or len(atif["steps"]) < args.min_steps:
            print("  SKIP: cannot parse, empty, or fewer than minimum steps", file=sys.stderr)
            counts["skipped"] += 1
            continue
        try:
            target = export_atif(atif, filepath, Path(args.export_atif).expanduser())
        except OSError as error:
            print(f"  FAIL: cannot export ATIF: {error}", file=sys.stderr)
            counts["failed"] += 1
            continue
        print(
            json.dumps(
                {
                    "_source_file": str(filepath),
                    "_session_id": atif["session_id"],
                    "_steps": len(atif["steps"]),
                    "_atif_file": str(target),
                },
                ensure_ascii=False,
            )
        )
        print(f"  EXPORTED: {target}", file=sys.stderr)
        counts["exported"] += 1
    print(f"\n{'='*60}", file=sys.stderr)
    print(
        f"Done: {counts['exported']} exported, {counts['skipped']} skipped, {counts['failed']} failed",
        file=sys.stderr,
    )


def find_conversation_files(dirs: List[Path], min_size: int = 1024) -> List[Path]:
    """Find JSONL conversation files in given directories."""
    files = []
    seen = set()
    for d in dirs:
        if not d.exists() or d.name in ("subagent", "subagents"):
            continue
        for f in d.rglob("*.jsonl"):
            # Only child locations inside this scan root identify a child run;
            # arbitrary ancestors and encoded project names do not.
            if "subagent" in f.name or any(
                part in ("subagent", "subagents") for part in f.relative_to(d).parent.parts
            ):
                continue
            try:
                canonical = f.resolve(strict=True)
                if canonical in seen:
                    continue
                metadata = f.stat()
                if metadata.st_size >= min_size:
                    seen.add(canonical)
                    files.append((metadata.st_mtime, f))
            except (OSError, RuntimeError):
                continue
    # Sort by modification time (newest first)
    files.sort(key=lambda item: item[0], reverse=True)
    return [path for _, path in files]


# ─── Main ─────────────────────────────────────────────────────────────────────


def analyze_file(
    filepath: Path, min_steps: int, command: list[str], dim: str
) -> tuple[str, Optional[dict], str]:
    """Own one invocation and buffer diagnostics so workers cannot mix output."""
    diagnostics = StringIO()
    atif = jsonl_to_atif(filepath)
    if atif is None:
        return "skipped", None, "  SKIP: cannot parse or empty\n"
    n_steps = len(atif["steps"])
    if n_steps < min_steps:
        return "skipped", None, f"  SKIP: only {n_steps} steps (< {min_steps})\n"
    print(
        f"  Session: {atif['session_id']} | Agent: {atif['agent']['name']} | Steps: {n_steps}",
        file=diagnostics,
    )
    temporary = None
    output = None
    status = "failed"
    operation = "prepare temporary input"
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".json", prefix="atif-", delete=False
        ) as tmp:
            temporary = tmp.name
            json.dump(atif, tmp, ensure_ascii=False)
        operation = "run analyzer"
        result = subprocess.run(
            command + [temporary, "--dim", dim],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
        if result.returncode != 0:
            print(f"  FAIL: {result.stderr.strip()[:200]}", file=diagnostics)
        else:
            decoded = json.loads(result.stdout)
            if not isinstance(decoded, dict):
                print("  FAIL: expected a JSON object from analyzer", file=diagnostics)
            else:
                output = decoded
                output.update(
                    _source_file=str(filepath),
                    _session_id=atif["session_id"],
                    _steps=n_steps,
                )
                print(f"  OK ({dim})", file=diagnostics)
                status = "analyzed"
    except OSError as error:
        print(f"  FAIL: cannot {operation}: {error}", file=diagnostics)
    except subprocess.TimeoutExpired:
        print("  TIMEOUT (300s)", file=diagnostics)
    except json.JSONDecodeError:
        print("  FAIL: invalid JSON output", file=diagnostics)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            except OSError as error:
                print(
                    f"  WARN: cannot remove temporary input: {error}", file=diagnostics
                )
    return status, output, diagnostics.getvalue()


def analyze_ordered(
    files: List[Path], jobs: int, min_steps: int, command: list[str], dim: str
) -> abc.Iterator[tuple[str, Optional[dict], str]]:
    """Bound outstanding work as well as running processes, retaining file order."""
    if jobs == 1:
        for filepath in files:
            yield analyze_file(filepath, min_steps, command, dim)
        return
    from concurrent.futures import ThreadPoolExecutor

    remaining = iter(files)
    with ThreadPoolExecutor(max_workers=jobs) as executor:
        pending = deque()
        for _ in range(jobs):
            filepath = next(remaining, None)
            if filepath is None:
                break
            pending.append(executor.submit(analyze_file, filepath, min_steps, command, dim))
        while pending:
            yield pending.popleft().result()
            filepath = next(remaining, None)
            if filepath is not None:
                pending.append(executor.submit(analyze_file, filepath, min_steps, command, dim))


def main():
    parser = argparse.ArgumentParser(
        description="Batch analyze agent trajectories from ~/.claude and ~/.qoder"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dim",
        choices=["perf", "cost", "accuracy"],
        help="Analysis dimension",
    )
    mode.add_argument(
        "--export-atif",
        metavar="DIRECTORY",
        help="Export converted ATIF files locally without invoking an analyzer",
    )
    parser.add_argument(
        "--dir",
        action="append",
        help="Directory to scan (can repeat; default: ~/.claude/projects + ~/.qoder/projects)",
    )
    parser.add_argument(
        "--file",
        help="Analyze a single JSONL file directly",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        choices=range(1, 9),
        default=1,
        metavar="N",
        help="Concurrent analyzer invocations (1-8; default: 1). May issue simultaneous LLM requests.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Max number of files to analyze (non-negative; default: 10)",
    )
    parser.add_argument(
        "--min-steps",
        type=int,
        default=3,
        help="Skip conversations with fewer steps (default: 3)",
    )
    parser.add_argument(
        "--binary",
        default=None,
        help="Path to analyze binary (default: cargo run -p agentsight-opt --bin analyze)",
    )
    parser.add_argument(
        "--stats-only",
        action="store_true",
        help="Compute local perf/cost statistics without LLM requests or credentials",
    )
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit must be non-negative")
    if args.stats_only and args.dim == "accuracy":
        parser.error("--stats-only supports perf and cost; accuracy requires LLM analysis")

    if args.export_atif is not None:
        if args.binary:
            parser.error("--binary is only supported with --dim")
        export_files(args)
        return

    # Determine analyze command
    if args.binary:
        analyze_cmd = [args.binary]
    else:
        analyze_cmd = ["cargo", "run", "-q", "-p", "agentsight-opt", "--bin", "analyze", "--"]
    if args.stats_only:
        analyze_cmd.append("--stats-only")

    # Collect files
    if args.file:
        files = [Path(args.file)]
    else:
        dirs = [Path(d).expanduser() for d in args.dir] if args.dir else DEFAULT_DIRS
        print(f"Scanning directories: {[str(d) for d in dirs]}", file=sys.stderr)
        files = find_conversation_files(dirs)
        print(f"Found {len(files)} conversation files", file=sys.stderr)

    # Only the coordinator writes stdout/stderr; emit in discovery order.
    selected = files[: args.limit]
    counts = {"analyzed": 0, "skipped": 0, "failed": 0}
    results = analyze_ordered(selected, args.jobs, args.min_steps, analyze_cmd, args.dim)
    for filepath in selected:
        print(f"\n{'='*60}", file=sys.stderr)
        print(f"File: {filepath}", file=sys.stderr)
        status, output, diagnostics = next(results)
        if output is not None:
            print(json.dumps(output, ensure_ascii=False, indent=2))
        print(diagnostics, end="", file=sys.stderr)
        counts[status] += 1

    # Summary
    print(f"\n{'='*60}", file=sys.stderr)
    print(
        f"Done: {counts['analyzed']} analyzed, {counts['skipped']} skipped, {counts['failed']} failed",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
