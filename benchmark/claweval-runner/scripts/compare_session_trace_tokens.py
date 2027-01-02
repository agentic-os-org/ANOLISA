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

"""Compare token usage between openclaw session.jsonl and ce-runner trace.jsonl across all trials."""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Any, TextIO

# Keep this standalone audit free of the runner's optional runtime imports.
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
from comparison_paths import (  # noqa: E402
    expand_validated_path,
    has_control_chars,
    resolve_file_path,
    validate_parent_ancestors,
)
from report_formatting import csv_safe_cell  # noqa: E402
from trace_events import EXECUTION_EVENTS, TRIAL_EVIDENCE

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "ce_runner"))
try:
    from session_order import (
        InvalidBranch,
        SessionBoundary,
        _event_time,
        _session_timestamp,
        active_entries,
    )
finally:
    sys.path.pop(0)


class _DuplicateField(ValueError):
    """A JSON object contains more than one value for the same key."""


class _InvalidConstant(ValueError):
    """The JSON decoder encountered a non-standard numeric constant."""


def _reject_constant(token: str) -> None:
    raise _InvalidConstant(f"invalid JSON constant {token}")


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise _DuplicateField
    return fields


def _iter_jsonl_records(path: Path) -> Iterator[dict[str, Any] | None]:
    """Stream physical records without buffering the complete transcript."""
    try:
        with path.open("rb") as source:
            for number, raw in enumerate(source, 1):
                try:
                    line = raw.decode("utf-8-sig" if number == 1 else "utf-8")
                except UnicodeDecodeError:
                    print(f"{path}:{number}: invalid UTF-8", file=sys.stderr)
                    yield None
                    continue
                if not line.strip():
                    continue
                try:
                    record = json.loads(
                        line, object_pairs_hook=_unique_fields, parse_constant=_reject_constant
                    )
                except _DuplicateField:
                    # Never certify a pair after silently discarding an earlier count.
                    print(f"{path}:{number}: duplicate JSON field", file=sys.stderr)
                    yield None
                    continue
                except (json.JSONDecodeError, _InvalidConstant):
                    print(f"{path}:{number}: malformed JSON record", file=sys.stderr)
                    yield None
                    continue
                except (ValueError, RecursionError):
                    # An unreadable object may hide a turn. Non-objects stay ignorable.
                    if line.lstrip().startswith("{"):
                        print(
                            f"{path}:{number}: JSON object exceeds decoder limits",
                            file=sys.stderr,
                        )
                        yield None
                    continue
                if isinstance(record, dict):
                    yield record
    except OSError as error:
        # Keep other trials reportable and mark this file's evidence incomplete.
        print(f"{path}: cannot read JSONL: {error}", file=sys.stderr)
        yield None


def _token_count(value: Any) -> int | None:
    """Keep explicit integer counts, including zero, separate from missing values."""
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            return int(value)
        except ValueError:  # Exceeds Python's integer string conversion limit.
            return None
    return None


_TURN_COLUMNS = (
    "mismatched_turns",
    "first_mismatch_turn",
    "first_session_input",
    "first_session_output",
    "first_trace_input",
    "first_trace_output",
)


class _TurnAudit:
    """Keep one session's ordering keys and counts while streaming the trace."""

    def __init__(self) -> None:
        self.expected: list[tuple[Any, int, int]] = []
        self.mismatches = 0
        self.first: tuple[int, ...] = ()

    def check(self, number: int, inputs: int, outputs: int) -> None:
        if number > len(self.expected):
            return  # Different turn counts are reported separately.
        _, s_in, s_out = self.expected[number - 1]
        if (s_in, s_out) != (inputs, outputs):
            self.mismatches += 1
            if not self.first:
                self.first = number, s_in, s_out, inputs, outputs

    def fields(self) -> dict[str, int]:
        fields = {"mismatched_turns": self.mismatches}
        if self.first:
            fields.update(zip(_TURN_COLUMNS[1:], self.first, strict=True))
        return fields


def _turn_detail(row: dict | None) -> str:
    if not row or "mismatched_turns" not in row:
        return ""
    return "".join(f" {key}={row[key]}" for key in _TURN_COLUMNS if key in row)


def session_totals(path: Path, *, turns: _TurnAudit | None = None) -> dict:
    n_assist = 0
    measured = 0
    in_sum = out_sum = total_sum = cache_r = cache_w = 0
    last_total = None
    total_mismatch = False
    readable = True
    timed = True

    def records() -> Iterator[dict]:
        nonlocal readable
        boundary = SessionBoundary()
        for rec in _iter_jsonl_records(path):
            if rec is None:
                readable = False
                continue
            if problem := boundary.observe(rec):
                print(f"{path}: {problem}", file=sys.stderr)
                readable = False
            yield rec

    def usage(rec: dict) -> dict | None:
        # Metadata can quote a reply. Keep its branch links but count only
        # message events and legacy records that omit the event type.
        if rec.get("type", "message") != "message":
            return None
        msg = rec.get("message")
        if not isinstance(msg, dict):
            # The converter rejects explicit non-object payloads. Only the
            # selected branch can invalidate this pair, not a discarded retry.
            if rec.get("type") == "message" and "message" in rec:
                return {"invalid_payload": True}
            return None
        if msg.get("role") == "assistant":
            entry = {"usage": msg.get("usage")}
        elif turns is not None and msg.get("role") == "user":
            # A prompt without a timestamp puts the entire active dialogue
            # in file order. Defer that decision until after branch selection.
            entry = {"user": True}
        else:
            return None
        if turns is not None:
            entry["instant"] = _event_time(_session_timestamp(rec))
        return entry

    def active_usage() -> Iterator[dict]:
        nonlocal readable
        try:
            for msg in active_entries(records(), usage):
                if msg is None:
                    continue
                if msg.get("invalid_payload"):
                    readable = False
                    print(f"{path}: expected message payload to be an object", file=sys.stderr)
                    continue
                yield msg
        except InvalidBranch as exc:
            print(f"{path}: {exc}", file=sys.stderr)
            readable = False

    for msg in active_usage():
        if turns is not None:
            if msg["instant"] is None:
                timed = False
            if msg.get("user"):
                continue
        n_assist += 1
        u = msg.get("usage")
        if not isinstance(u, dict):
            last_total = None
            continue
        input_tokens = _token_count(u.get("input"))
        output_tokens = _token_count(u.get("output"))
        total_tokens = _token_count(u.get("totalTokens", 0))
        cache_read = _token_count(u.get("cacheRead", 0))
        cache_write = _token_count(u.get("cacheWrite", 0))
        if all(
            count is not None
            for count in (
                input_tokens,
                output_tokens,
                total_tokens,
                cache_read,
                cache_write,
            )
        ):
            measured += 1
            if turns is not None:
                turns.expected.append((msg["instant"], input_tokens, output_tokens))
            # Cached tokens can follow provider-specific conventions. For
            # uncached turns check each explicit total before errors cancel.
            if (
                "totalTokens" in u and not cache_read and not cache_write
                and total_tokens != input_tokens + output_tokens
            ):
                total_mismatch = True
        in_sum += input_tokens or 0
        out_sum += output_tokens or 0
        total_sum += total_tokens or 0
        cache_r += cache_read or 0
        cache_w += cache_write or 0
        last_total = total_tokens if "totalTokens" in u else None
    if turns is not None and timed:
        turns.expected.sort(key=lambda turn: turn[0])
    return {
        "assistants": n_assist,
        "has_usage_evidence": readable and n_assist > 0 and measured == n_assist,
        "input": in_sum,
        "output": out_sum,
        "total": total_sum,
        "cache_read": cache_r,
        "cache_write": cache_w,
        "last_total": last_total,
        "total_mismatch": total_mismatch,
    }


def trace_totals(path: Path, *, turns: _TurnAudit | None = None) -> dict:
    n_assist = 0
    measured = 0
    in_sum = out_sum = 0
    end_counts: dict[str, list[int] | None] = {
        "end_input": [],
        "end_output": [],
        "end_total": [],
        "end_turns": [],
    }
    readable = True
    missing = object()
    trace_id: Any = missing
    trace_id_conflict = False
    starts = 0
    evidence_seen = False
    ended = False
    for rec in _iter_jsonl_records(path):
        if rec is None:
            readable = False
            continue
        # Legacy records may omit trace_id; when declared, every record must
        # agree with the first declared identity without discarding counts.
        if "trace_id" in rec:
            declared = rec["trace_id"]
            if trace_id is missing:
                trace_id = declared
            elif type(declared) is not type(trace_id) or declared != trace_id:
                readable = False
                if not trace_id_conflict:
                    trace_id_conflict = True
                    print(f"{path}: conflicting trace_id", file=sys.stderr)
        t = rec.get("type")
        if t in TRIAL_EVIDENCE:
            evidence_seen = True
        if ended and t in EXECUTION_EVENTS and readable:
            # Keep counting late turns so the CSV can explain the discrepancy.
            readable = False
            print(f"{path}: {t} after trace_end", file=sys.stderr)
        if t == "trace_start":
            starts += 1
            if starts == 1 and evidence_seen:
                readable = False
                print(f"{path}: trial evidence before trace_start", file=sys.stderr)
            if starts == 2:
                # Keep measuring for diagnostics without certifying a joined trace.
                readable = False
                print(f"{path}: second trace_start", file=sys.stderr)
        elif t == "message":
            msg = rec.get("message")
            if not isinstance(msg, dict):
                if "message" in rec:
                    readable = False
                    print(f"{path}: expected message payload to be an object", file=sys.stderr)
                continue
            if msg.get("role") == "assistant":
                n_assist += 1
                u = rec.get("usage")
                if not isinstance(u, dict):
                    continue
                input_tokens = _token_count(u.get("input_tokens"))
                output_tokens = _token_count(u.get("output_tokens"))
                if input_tokens is not None and output_tokens is not None:
                    measured += 1
                    if turns is not None:
                        turns.check(n_assist, input_tokens, output_tokens)
                in_sum += input_tokens or 0
                out_sum += output_tokens or 0
        elif t == "trace_end":
            ended = True
            # A later record or alias must not hide an earlier discrepancy.
            # Two distinct counts suffice: at least one will disagree with
            # the final sum. Still check later values for invalid counts.
            for source, target in (
                ("model_input_tokens", "end_input"),
                ("input_tokens", "end_input"),
                ("model_output_tokens", "end_output"),
                ("output_tokens", "end_output"),
                ("total_tokens", "end_total"),
                ("total_turns", "end_turns"),
            ):
                if source not in rec:
                    continue
                count = _token_count(rec[source])
                counts = end_counts[target]
                if count is None:
                    end_counts[target] = None
                    readable = False
                elif counts is not None and len(counts) < 2 and count not in counts:
                    counts.append(count)
    out = {
        "assistants": n_assist,
        "has_usage_evidence": readable and n_assist > 0 and measured == n_assist,
        "input": in_sum,
        "output": out_sum,
        "end_input": None,
        "end_output": None,
        "end_total": None,
    }
    for target, expected in (
        ("end_input", in_sum),
        ("end_output", out_sum),
        ("end_total", in_sum + out_sum),
        ("end_turns", n_assist),
    ):
        counts = end_counts[target]
        if counts:
            out[target] = next((n for n in counts if n != expected), counts[0])
    return out


def _mapping_path_key(value: str) -> str:
    """Normalize a session-map reference so Windows and POSIX separators agree."""
    normalized = value.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _entry_task_trial(item: dict[str, Any]) -> tuple[str, int] | None:
    """Return a valid positive task/trial owner from one session-map entry."""
    task, trial = item.get("task_id"), item.get("trial")
    if not isinstance(task, str) or not task.strip() or type(trial) is not int or trial < 1:
        return None
    return task, trial


def _complete_pair_paths(
    pairs: list[tuple],
) -> tuple[dict[str, tuple], dict[str, tuple]]:
    """Index complete same-stem pairs by the map references they own."""
    sessions: dict[str, tuple] = {}
    traces: dict[str, tuple] = {}
    for pair in pairs:
        _, session, trace = pair
        if session is None or trace is None:
            continue
        sessions[f"sessions/{session.name}"] = pair
        traces[trace.name] = pair
    return sessions, traces


def _entry_claims_complete_pair(
    source: str,
    target: str,
    complete_sessions: dict[str, tuple],
    complete_traces: dict[str, tuple],
) -> bool:
    """Return True when a map entry names an already paired same-stem trial."""
    session_pair = complete_sessions.get(source)
    trace_pair = complete_traces.get(target)
    return session_pair is not None and session_pair is trace_pair


def _join_worker_copies(
    run_dir: Path, pairs: list[tuple], header_tasks: dict[str, Any]
) -> list[tuple]:
    """Recover a batch's saved worker copy when the same-stem archive failed."""
    sessions = {
        f"sessions/{session.name}": (stem, session)
        for stem, session, trace in pairs
        if session is not None and trace is None
    }
    traces = {
        trace.name: (stem, trace)
        for stem, session, trace in pairs
        if trace is not None and session is None
    }
    if not sessions or not traces:
        return pairs
    mapping = run_dir / "session_map.json"
    try:
        with mapping.open(encoding="utf-8-sig") as stream:
            data = json.load(
                stream, object_pairs_hook=_unique_fields, parse_constant=_reject_constant
            )
    except FileNotFoundError:
        return pairs
    except (OSError, ValueError, RecursionError) as exc:
        print(f"{mapping}: cannot read session map: {exc}", file=sys.stderr)
        return pairs
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return pairs

    # Look up only local files already discovered by the audit. Do not
    # open original_session_path or resolve paths supplied by an archive.
    complete_sessions, complete_traces = _complete_pair_paths(pairs)
    by_session: Counter[str] = Counter()
    by_trace: Counter[str] = Counter()
    by_trial: Counter[tuple[str, int]] = Counter()
    candidates = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        source_raw, target_raw = item.get("session_file"), item.get("trace_file")
        if not isinstance(source_raw, str) or not isinstance(target_raw, str):
            continue
        source = _mapping_path_key(source_raw)
        target = _mapping_path_key(target_raw)
        by_session[source] += 1
        by_trace[target] += 1
        owner = _entry_task_trial(item)
        if owner is None:
            continue
        task, trial = owner
        key = (task, trial)
        if _entry_claims_complete_pair(source, target, complete_sessions, complete_traces):
            # A direct same-stem pair keeps priority over a worker recovery.
            by_trial[key] += 1
            continue
        if source not in sessions or target not in traces:
            continue
        # Batch worker and converter choose independent random suffixes.
        worker, _, session_suffix = sessions[source][0].rpartition("_")
        owner_stem, _, trace_suffix = traces[target][0].rpartition("_")
        if (
            session_suffix
            and trace_suffix
            and worker == f"{task}_t{trial}"
            and owner_stem == task
            and header_tasks.get(target, task) == task
        ):
            # A retry can leave two complete pairs with distinct filenames.
            by_trial[key] += 1
            candidates.append((source, target, key))

    joined = []
    used = set()
    for source, target, key in candidates:
        if by_session[source] != 1 or by_trace[target] != 1 or by_trial[key] != 1:
            continue
        session_stem, session = sessions[source]
        trace_stem, trace = traces[target]
        used.update((session_stem, trace_stem))
        joined.append((trace_stem, session, trace))
    return [pair for pair in pairs if pair[0] not in used] + joined


def find_pairs(run_dir: Path, *, csv_inputs: set[Path] | None = None):
    sess_dir = run_dir / "sessions"
    # glob() can hide scan errors. Only an absent archive directory is
    # expected when conversion saved the traces but no session copies.
    try:
        sessions = {
            path.name[: -len(".session.jsonl")]: path
            for path in sess_dir.iterdir()
            if path.match("*.session.jsonl") and path.is_file()
        }
    except FileNotFoundError:
        sessions = {}
    pairs = []
    traces = {path.name: path for path in run_dir.iterdir() if path.match("*.jsonl")}
    aliases = {}
    for stem, session in sessions.items():
        trace = run_dir / f"{stem}.jsonl"
        if not trace.is_file():
            pairs.append((stem, session, None))
            continue
        pairs.append((stem, session, trace))
        # A successful lookup without that exact directory entry can be
        # a case alias. Never collapse two names that both exist on disk.
        if trace.name not in traces:
            aliases[trace.name.casefold()] = trace
    header_tasks = {}
    # Conversion writes trace_start first. Other JSONL files at the run
    # root (logs, timers) do not represent trials with a missing archive.
    for trace in traces.values():
        if trace.stem not in sessions and trace.is_file():
            if csv_inputs is not None:
                csv_inputs.add(trace)
            alias = aliases.get(trace.name.casefold())
            if alias is not None and trace.samefile(alias):
                continue
            # Decode errors are signalled by None. Only the first readable
            # object can identify a trace, even if a log mentions one later.
            for record in _iter_jsonl_records(trace):
                if record is None:
                    continue
                if record.get("type") == "trace_start":
                    pairs.append((trace.stem, None, trace))
                    # Legacy headers can omit the task. An explicit ID must
                    # agree with the map before joining two different names.
                    if "task_id" in record:
                        header_tasks[trace.name] = record["task_id"]
                break
    if csv_inputs is not None:
        # A new same-stem file wins over a worker mapping on the next scan.
        # Preserve both original slots before the join changes their names.
        csv_inputs.add(run_dir / "session_map.json")
        for stem, session, trace in pairs:
            csv_inputs.add(session or sess_dir / f"{stem}.session.jsonl")
            csv_inputs.add(trace or run_dir / f"{stem}.jsonl")
    pairs = _join_worker_copies(run_dir, pairs, header_tasks)
    pairs.sort(key=lambda pair: pair[0])
    return pairs


def _shared_pair_files(pairs: list[tuple]) -> set[Path]:
    """Find complete pairs that reuse evidence under different names."""
    seen: dict[tuple[int, int], Path] = {}
    shared: set[Path] = set()
    for _, session, trace in pairs:
        if session is None or trace is None:
            continue
        for path in (session, trace):
            info = path.stat()
            if not info.st_ino:
                continue
            key = (info.st_dev, info.st_ino)
            if key in seen:
                shared.update((seen[key], path))
            else:
                seen[key] = path
    return shared


def _check_csv_target(
    target: Path, display_name: str, sources: set[Path], ap: argparse.ArgumentParser
) -> os.stat_result | None:
    """Verify destination type and non-aliasing before creating dirs or writing."""
    try:
        previous = target.stat()
    except FileNotFoundError:
        previous = None
    if previous is not None and not stat.S_ISREG(previous.st_mode):
        ap.error(f"--csv expected a regular file: {display_name}")
    for source in sources:
        try:
            info = source.stat()
        except FileNotFoundError:
            # No inode yet. Check the resolved name, including any directories
            # CSV publication would create in place of an input.
            slot = source.resolve()
            if slot == target or slot in target.parents or target in slot.parents:
                ap.error(f"--csv would create or block input file {source}")
            continue
        if previous is not None and os.path.samestat(previous, info):
            ap.error(f"--csv would overwrite input file {source}")
    return previous


@contextmanager
def _csv_output(
    target: Path, display_name: str, sources: set[Path], ap: argparse.ArgumentParser
) -> Iterator[TextIO]:
    """Publish beside the resolved target so replacing it keeps the link intact."""
    try:
        previous = _check_csv_target(target, display_name, sources, ap)
        target.parent.mkdir(parents=True, exist_ok=True)

        fd, tmp = tempfile.mkstemp(dir=target.parent)
        try:
            with os.fdopen(fd, "w", newline="", encoding="utf-8") as stream:
                yield stream
                stream.flush()
                os.fsync(stream.fileno())
            if previous is not None:
                os.chmod(tmp, stat.S_IMODE(previous.st_mode))
            os.replace(tmp, target)
        finally:
            Path(tmp).unlink(missing_ok=True)
    except (OSError, RuntimeError, ValueError) as exc:
        ap.error(f"--csv {display_name}: {exc}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="claw-eval/traces", help="traces root dir")
    ap.add_argument("--run", help="only one run dir name; default: scan all")
    ap.add_argument("--detail", action="store_true", help="print per-trial rows even when matched")
    ap.add_argument(
        "--per-turn",
        action="store_true",
        help="compare token counts by assistant turn and show the first difference",
    )
    ap.add_argument("--csv", help="CSV path separate from session and trace inputs")
    args = ap.parse_args()

    # Trial names and the CSV destination can exceed the console encoding.
    # Keep redirected diagnostics readable even for undecodable filenames.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")

    try:
        root_candidate = expand_validated_path(args.root, label="--root")
        validate_parent_ancestors(root_candidate, label="--root")
        root = root_candidate.resolve()
        if not root.is_dir():
            ap.error(f"--root: no such dir: {root}")
        if args.run is None:
            by_resolved: dict[Path, Path] = {}
            for candidate in root.iterdir():
                if not candidate.is_dir():
                    continue
                try:
                    resolved = candidate.resolve()
                except (OSError, RuntimeError):
                    continue
                if resolved.parent != root:
                    continue
                current = by_resolved.get(resolved)
                if current is None or (current.is_symlink() and not candidate.is_symlink()):
                    by_resolved[resolved] = candidate
            runs = sorted(by_resolved.values(), key=lambda path: path.name)
    except (OSError, RuntimeError, ValueError) as exc:
        ap.error(f"--root: {exc}")

    if args.run is not None:
        if not args.run.strip() or has_control_chars(args.run):
            ap.error("--run requires a non-blank name without control characters")
        if (
            args.run in {".", ".."} or "/" in args.run or "\\" in args.run
            or PureWindowsPath(args.run).drive
        ):
            ap.error("--run must name a direct child directory of --root")
        run_dir = root / args.run
        try:
            if run_dir.resolve().parent != root:
                ap.error("--run must stay directly under --root")
            if not run_dir.is_dir():
                ap.error(f"--run: no such run directory: {args.run}")
        except (OSError, RuntimeError, ValueError) as exc:
            ap.error(f"--run: {exc}")
        runs = [run_dir]

    csv_target: Path | None = None
    if args.csv is not None:
        try:
            csv_path = resolve_file_path(args.csv, label="--csv")
            validate_parent_ancestors(csv_path, label="--csv")
            csv_target = csv_path.resolve()
            validate_parent_ancestors(csv_target, label="--csv")
            _check_csv_target(csv_target, args.csv, set(), ap)
        except (OSError, RuntimeError, ValueError) as exc:
            ap.error(f"--csv {args.csv}: {exc}")

    rows = []
    sources: set[Path] = set()
    summary = {
        "total_pairs": 0,
        "matched": 0,
        "missing_trace": 0,
        "missing_session": 0,
        "insufficient_evidence": 0,
        "input_mismatch": 0,
        "output_mismatch": 0,
        "assistants_mismatch": 0,
        "trace_end_mismatch": 0,
        "session_total_mismatch": 0,
        "cache_nonzero": 0,
    }
    turn_columns = _TURN_COLUMNS if args.per_turn else ()
    if args.per_turn:
        summary["turn_usage_mismatch"] = 0

    for run_dir in runs:
        try:
            pairs = find_pairs(run_dir, csv_inputs=sources if csv_target is not None else None)
            shared = _shared_pair_files(pairs)
        except OSError as exc:
            ap.error(f"cannot scan run {run_dir}: {exc}")
        if not pairs:
            if args.run is not None:
                ap.error(f"no session/trace pairs found in selected run: {args.run}")
            continue
        for stem, sess, trace in pairs:
            summary["total_pairs"] += 1
            if sess is None:
                summary["missing_session"] += 1
                rows.append(
                    (run_dir.name, stem, None, trace_totals(trace), "missing_session")
                )
                continue
            turns = _TurnAudit() if args.per_turn and trace is not None else None
            srow = session_totals(sess, turns=turns)
            if trace is None:
                summary["missing_trace"] += 1
                rows.append((run_dir.name, stem, srow, None, "missing_trace"))
                continue
            trow = trace_totals(trace, turns=turns)
            if (
                sess in shared
                or trace in shared
                or not srow["has_usage_evidence"]
                or not trow["has_usage_evidence"]
            ):
                summary["insufficient_evidence"] += 1
                rows.append((run_dir.name, stem, srow, trow, "insufficient_evidence"))
                continue

            issues = []
            if srow["assistants"] != trow["assistants"]:
                issues.append("assistants")
                summary["assistants_mismatch"] += 1
            elif turns is not None:
                trow.update(turns.fields())
                if turns.mismatches:
                    issues.append("turn_usage")
                    summary["turn_usage_mismatch"] += 1
            if srow["input"] != trow["input"]:
                issues.append("input")
                summary["input_mismatch"] += 1
            if srow["output"] != trow["output"]:
                issues.append("output")
                summary["output_mismatch"] += 1
            if srow["total_mismatch"]:
                issues.append("session_total")
                summary["session_total_mismatch"] += 1
            end_counts = (
                (trow["end_input"], trow["input"]),
                (trow["end_output"], trow["output"]),
                (trow["end_total"], trow["input"] + trow["output"]),
            )
            token_mismatch = any(
                reported is not None and reported != measured for reported, measured in end_counts
            )
            # The converter counts one turn per assistant message, including
            # a single response that dispatches several tools.
            turn_mismatch = trow.get("end_turns") not in (None, trow["assistants"])
            if token_mismatch:
                issues.append("trace_end")
            if turn_mismatch:
                issues.append("trace_end_turns")
            if token_mismatch or turn_mismatch:
                summary["trace_end_mismatch"] += 1
            if srow["cache_read"] or srow["cache_write"]:
                summary["cache_nonzero"] += 1
                issues.append("cache_nonzero")

            if not issues:
                summary["matched"] += 1
            rows.append((run_dir.name, stem, srow, trow, ",".join(issues) if issues else "ok"))

    if csv_target is not None:
        try:
            _check_csv_target(csv_target, args.csv, sources, ap)
        except OSError as exc:
            ap.error(f"--csv {args.csv}: {exc}")

    print("=== Summary ===")
    for k, v in summary.items():
        print(f"  {k}: {v}")

    bad = [r for r in rows if r[4] != "ok"]
    if bad:
        print(f"\n=== {len(bad)} trials with discrepancies ===")
        for run, stem, s, t, why in bad:
            if s is None:
                print(
                    f"  [{why}] {run}/{stem}  session=MISSING  trace(in={t['input']}, out={t['output']})"
                )
                continue
            si = s["input"]
            so = s["output"]
            sa = s["assistants"]
            if t is None:
                print(f"  [{why}] {run}/{stem}  session(in={si}, out={so}, n={sa})  trace=MISSING")
            else:
                turn_detail = f"end_turns={t['end_turns']}, " if "trace_end_turns" in why else ""
                print(
                    f"  [{why}] {run}/{stem}  "
                    f"session(in={si}, out={so}, n={sa})  "
                    f"trace(in={t['input']}, out={t['output']}, n={t['assistants']}, "
                    f"{turn_detail}"
                    f"end_in={t['end_input']}, end_out={t['end_output']}, end_total={t['end_total']})"
                    f"{_turn_detail(t)}"
                )

    if args.detail:
        print("\n=== All rows ===")
        for run, stem, s, t, why in rows:
            print(f"  [{why}] {run}/{stem}  s_in={(s or {}).get('input')} s_out={(s or {}).get('output')} "
                  f"t_in={(t or {}).get('input')} t_out={(t or {}).get('output')}"
                  f"{_turn_detail(t)}")

    if csv_target is not None:
        import csv

        with _csv_output(csv_target, args.csv, sources, ap) as f:
            w = csv.writer(f)
            w.writerow([
                "run", "trial", "status",
                "session_assistants", "session_input", "session_output", "session_total",
                "session_cache_read", "session_cache_write",
                "trace_assistants", "trace_input", "trace_output",
                "trace_end_input", "trace_end_output", "trace_end_total",
                *turn_columns,
            ])
            for run, stem, s, t, why in rows:
                w.writerow([csv_safe_cell(value) for value in [
                    run, stem, why,
                    *((s or {}).get(k) for k in ("assistants", "input", "output", "total", "cache_read", "cache_write")),
                    (t or {}).get("assistants"), (t or {}).get("input"), (t or {}).get("output"),
                    (t or {}).get("end_input"), (t or {}).get("end_output"), (t or {}).get("end_total"),
                    *((t or {}).get(key) for key in turn_columns),
                ]])
        print(f"\nCSV written: {args.csv}")


if __name__ == "__main__":
    main()
