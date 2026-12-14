#!/usr/bin/env python3
"""Calibrate the session-level triage thresholds against a real trajectories.db.

The "useless" rule decides which trajectories leave the retrieval scope, so its
thresholds must be set from measured data rather than guessed. This script
reports the bucket distribution and prints the trajectories a given threshold
would exclude, so the excluded set can be eyeballed for false kills before the
rule is switched on.

Only the structural inputs are computed here (tool calls, user turns, answer
length). The grounding findings count is deliberately left out: it comes from
the Rust layer (`server::causal::grounding::evidence::build_index`) and cannot
be reproduced faithfully in Python.

Usage:
    calibrate-triage.py <path-to-trajectories.db> [--max-agent-len N] [--samples N]

Read-only: the database is opened with `mode=ro`. A WAL-mode database needs a
writable directory for its `-shm` file, so copy it somewhere writable first if
the original lives on a read-only mount.
"""

import argparse
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path

#: Default answer-length ceiling below which a tool-less single-turn session is
#: considered to carry nothing reusable. Deliberately a parameter, not a
#: constant: §5.2 of the design requires it to be set from measured data.
DEFAULT_MAX_AGENT_LEN = 2000

#: XML-style tag pairs injected into user turns by IDEs/CLIs; mirrors
#: `SYSTEM_TAG_PAIRS` in `agentsight-trajectory-collector/src/store.rs`.
SYSTEM_TAG_PAIRS = (
    ("<system-reminder>", "</system-reminder>"),
    ("<current_notes_content>", "</current_notes_content>"),
    ("<command-message>", "</command-message>"),
    ("<command-name>", "</command-name>"),
    ("<command-args>", "</command-args>"),
    ("<local-command-caveat>", "</local-command-caveat>"),
    ("<local-command-stdout>", "</local-command-stdout>"),
    ("<local-command-stderr>", "</local-command-stderr>"),
)


def non_negative_int(value: str) -> int:
    """Parse a CLI count or threshold without accepting Python slice semantics."""
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return parsed


def _message_text(message: object) -> str:
    """Flatten string, null and content-part ATIF messages like `de_message`."""
    if message is None:
        return ""
    if isinstance(message, str):
        return message
    # agentsight_atif::de_message preserves structured messages as compact
    # JSON text. Counting the input array measures parts instead of characters.
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"))


def message_length(message: object) -> int:
    """Measure the shared ATIF reader's string, null and content-part forms."""
    return len(_message_text(message))


def strip_system_context(text: str) -> str:
    """Strip IDE/CLI-injected tag blocks left-to-right, mirroring `strip_system_context`."""
    out = []
    cursor = 0
    while cursor < len(text):
        best_pos = -1
        best_open = ""
        best_close = ""
        for open_tag, close_tag in SYSTEM_TAG_PAIRS:
            pos = text.find(open_tag, cursor)
            if pos != -1 and (best_pos == -1 or pos < best_pos):
                best_pos = pos
                best_open = open_tag
                best_close = close_tag
        if best_pos == -1:
            out.append(text[cursor:])
            break
        out.append(text[cursor:best_pos])
        after_open = best_pos + len(best_open)
        close_pos = text.find(best_close, after_open)
        if close_pos == -1:
            break
        cursor = close_pos + len(best_close)
    result = "".join(out)
    while "\n\n\n" in result:
        result = result.replace("\n\n\n", "\n\n")
    return result.strip()


def _is_typed_content_parts(value: object) -> bool:
    """Return whether `value` is an ATIF v1.6+ Array<ContentPart>."""
    return isinstance(value, list) and all(
        isinstance(part, dict) and isinstance(part.get("type"), str)
        for part in value
    )


def has_user_authored_text(message: object) -> bool:
    """Return whether a user step keeps user-authored content after stripping tags."""
    if _is_typed_content_parts(message):
        for part in message:
            if part.get("type") == "text":
                raw = part.get("text")
                if isinstance(raw, str) and strip_system_context(raw):
                    return True
            else:
                return True
        return False
    text = _message_text(message)
    if not any(open_tag in text for open_tag, _ in SYSTEM_TAG_PAIRS):
        return bool(text.strip())
    return bool(strip_system_context(text))


def measure(atif_json):
    """Extract the structural triage inputs from one ATIF document.

    Mirrors `reuse::triage::TriageMetrics::measure` in `src/reuse/triage.rs`:
    only user steps with non-empty text remaining after stripping injected
    system context count toward `n_user_turns`.
    """
    doc = json.loads(atif_json)
    steps = doc.get("steps") or []
    return {
        "n_steps": len(steps),
        "n_user_turns": sum(
            1
            for s in steps
            if s.get("source") == "user" and has_user_authored_text(s.get("message"))
        ),
        "n_tool_calls": sum(len(s.get("tool_calls") or []) for s in steps),
        "max_agent_len": max(
            (
                message_length(s.get("message"))
                for s in steps
                if s.get("source") == "agent"
            ),
            default=0,
        ),
    }


def classify(m, max_agent_len):
    """Bucket one trajectory. Mirrors the rule in §5.2 of the design."""
    # Mirrors `reuse::triage::classify` in src/reuse/triage.rs: only a
    # trajectory with neither agent text nor tool calls recorded nothing.
    # Tool-only transcripts are work (71 steps / 84 calls / zero agent text in
    # the corpus the Rust comment documents), not emptiness.
    if m["max_agent_len"] == 0 and m["n_tool_calls"] == 0:
        return "empty"
    # More than one user turn means the topic was carried forward, which the
    # design treats as evidence of value regardless of the other inputs.
    if (
        m["n_tool_calls"] == 0
        and m["n_user_turns"] <= 1
        and m["max_agent_len"] < max_agent_len
    ):
        return "useless"
    return "substantive"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("db", help="path to trajectories.db (opened read-only)")
    ap.add_argument(
        "--max-agent-len", type=non_negative_int, default=DEFAULT_MAX_AGENT_LEN
    )
    ap.add_argument(
        "--samples", type=non_negative_int, default=25, help="excluded rows to print"
    )
    args = ap.parse_args()

    buckets = Counter()
    excluded = []
    tool_dist = Counter()
    unparsable = 0
    total = 0

    try:
        uri = Path(args.db).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            rows = conn.execute(
                "SELECT session_id, first_user_message, atif_json FROM collected_trajectories"
            )
            for _session_id, first_msg, atif_json in rows:
                total += 1
                try:
                    m = measure(atif_json)
                except (json.JSONDecodeError, AttributeError, TypeError):
                    unparsable += 1
                    continue

                bucket = classify(m, args.max_agent_len)
                buckets[bucket] += 1
                if bucket != "substantive":
                    excluded.append((bucket, m, (first_msg or "")[:70]))

                n = m["n_tool_calls"]
                tool_dist[
                    "0" if n == 0 else "1-5" if n <= 5 else "6-20" if n <= 20 else "20+"
                ] += 1
    except sqlite3.Error as e:
        print(f"cannot read {args.db}: {e}", file=sys.stderr)
        return 1

    if total == 0:
        print("database has no collected trajectories", file=sys.stderr)
        return 1

    print(f"total={total} unparsable={unparsable} max_agent_len={args.max_agent_len}")
    for name in ("substantive", "useless", "empty"):
        n = buckets[name]
        print(f"  {name:12s} {n:5d}  ({100.0 * n / total:.1f}%)")

    excluded_pct = 100.0 * (buckets["useless"] + buckets["empty"]) / total
    print(f"\nwould be excluded from retrieval: {excluded_pct:.1f}%")
    if excluded_pct > 30.0:
        print("  WARNING: above the 30% ceiling — threshold is too wide (design §14)")

    print(f"\n=== excluded samples (up to {args.samples}) ===")
    for bucket, m, preview in excluded[: args.samples]:
        print(
            f"[{bucket:10s}] steps={m['n_steps']:3d} users={m['n_user_turns']:2d} "
            f"tools={m['n_tool_calls']:3d} answer={m['max_agent_len']:6d} | {preview!r}"
        )

    print("\n=== tool_call count distribution ===")
    for key in ("0", "1-5", "6-20", "20+"):
        print(f"  tools={key:5s} {tool_dist[key]:5d}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
