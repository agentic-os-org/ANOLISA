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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "ce_runner"))
try:
    from session_order import (
        InvalidBranch,
        _event_sort_key,
        _event_time,
        _session_timestamp,
        active_entries,
    )
finally:
    sys.path.pop(0)


class _DuplicateField(ValueError):
    """A JSON object contains more than one value for the same key."""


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
                    record = json.loads(line, object_pairs_hook=_unique_fields)
                except _DuplicateField:
                    # Never certify a pair after silently discarding an earlier count.
                    print(f"{path}:{number}: duplicate JSON field", file=sys.stderr)
                    yield None
                    continue
                except json.JSONDecodeError:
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


def session_totals(path: Path) -> dict:
    n_assist = 0
    measured = 0
    in_sum = out_sum = total_sum = cache_r = cache_w = 0
    last_total = None
    total_mismatch = False
    readable = True

    def records() -> Iterator[dict]:
        nonlocal readable
        for rec in _iter_jsonl_records(path):
            if rec is None:
                readable = False
            else:
                yield rec

    def usage(rec: dict) -> dict | None:
        msg = rec.get("message")
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            return {"usage": msg.get("usage")}
        return None

    def active_usage() -> Iterator[dict]:
        nonlocal readable
        try:
            for msg in active_entries(records(), usage):
                if msg is not None:
                    yield msg
        except InvalidBranch as exc:
            print(f"{path}: {exc}", file=sys.stderr)
            readable = False

    for msg in active_usage():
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
            for count in (input_tokens, output_tokens, total_tokens, cache_read, cache_write)
        ):
            measured += 1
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


def trace_totals(path: Path) -> dict:
    n_assist = 0
    measured = 0
    in_sum = out_sum = 0
    end_counts: dict[str, list[int] | None] = {
        "end_input": [],
        "end_output": [],
        "end_total": [],
    }
    readable = True
    missing = object()
    trace_id: Any = missing
    trace_id_conflict = False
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
        if t == "message":
            msg = rec.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                n_assist += 1
                u = rec.get("usage")
                if not isinstance(u, dict):
                    continue
                input_tokens = _token_count(u.get("input_tokens"))
                output_tokens = _token_count(u.get("output_tokens"))
                if input_tokens is not None and output_tokens is not None:
                    measured += 1
                in_sum += input_tokens or 0
                out_sum += output_tokens or 0
        elif t == "trace_end":
            # A later record or alias must not hide an earlier discrepancy.
            # Two distinct counts suffice: at least one will disagree with
            # the final sum. Still check later values for invalid counts.
            for source, target in (
                ("model_input_tokens", "end_input"),
                ("input_tokens", "end_input"),
                ("model_output_tokens", "end_output"),
                ("output_tokens", "end_output"),
                ("total_tokens", "end_total"),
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
    ):
        counts = end_counts[target]
        if counts:
            out[target] = next((n for n in counts if n != expected), counts[0])
    return out


def session_turns(path: Path) -> dict:
    """Read assistant usage in the converter's dialogue order."""
    readable = True
    undated = False
    turns: list[tuple[tuple, int, Any]] = []

    def records() -> Iterator[dict]:
        nonlocal readable
        for rec in _iter_jsonl_records(path):
            if rec is None:
                readable = False
            else:
                yield rec

    def dialogue(rec: dict) -> dict | None:
        if rec.get("type") == "message":
            msg = rec.get("message")
            if isinstance(msg, dict) and msg.get("role") in ("user", "assistant"):
                return rec
        return None

    try:
        for event in active_entries(records(), dialogue):
            if event is None:
                continue
            msg = event["message"]
            ts = _session_timestamp(event)
            if _event_time(ts) is None:
                undated = True
            if msg.get("role") == "assistant":
                turns.append((_event_sort_key({"timestamp": ts}), len(turns), msg.get("usage")))
    except InvalidBranch as exc:
        print(f"{path}: {exc}", file=sys.stderr)
        readable = False

    if not undated or not turns:
        turns.sort(key=lambda item: item[0])

    counts: list[tuple[int | None, int | None]] = []
    measured = 0
    for _, _, usage in turns:
        if not isinstance(usage, dict):
            counts.append((None, None))
            continue
        input_tokens = _token_count(usage.get("input"))
        output_tokens = _token_count(usage.get("output"))
        if input_tokens is not None and output_tokens is not None:
            measured += 1
        counts.append((input_tokens, output_tokens))
    return {
        "turns": counts,
        "has_usage_evidence": readable and len(counts) > 0 and measured == len(counts),
    }


def trace_turns(path: Path) -> dict:
    """Read assistant usage in trace order."""
    readable = True
    turns: list[tuple[int | None, int | None]] = []
    measured = 0
    missing = object()
    trace_id: Any = missing
    for rec in _iter_jsonl_records(path):
        if rec is None:
            readable = False
            continue
        if "trace_id" in rec:
            declared = rec["trace_id"]
            if trace_id is missing:
                trace_id = declared
            elif type(declared) is not type(trace_id) or declared != trace_id:
                readable = False
        if rec.get("type") != "message":
            continue
        msg = rec.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        usage = rec.get("usage")
        if not isinstance(usage, dict):
            turns.append((None, None))
            continue
        input_tokens = _token_count(usage.get("input_tokens"))
        output_tokens = _token_count(usage.get("output_tokens"))
        if input_tokens is not None and output_tokens is not None:
            measured += 1
        turns.append((input_tokens, output_tokens))
    return {
        "turns": turns,
        "has_usage_evidence": readable and len(turns) > 0 and measured == len(turns),
    }


def compare_turns(session: dict, trace: dict) -> dict:
    """Compare per-turn counts without treating missing evidence as a difference."""
    if not session["has_usage_evidence"] or not trace["has_usage_evidence"]:
        return {
            "status": "insufficient_evidence",
            "diff_count": None,
            "first_diff": None,
            "session_counts": None,
            "trace_counts": None,
        }
    session_turn_list = session["turns"]
    trace_turn_list = trace["turns"]
    diff_count = 0
    first_diff = None
    for index in range(max(len(session_turn_list), len(trace_turn_list))):
        session_counts = (
            session_turn_list[index] if index < len(session_turn_list) else (None, None)
        )
        trace_counts = (
            trace_turn_list[index] if index < len(trace_turn_list) else (None, None)
        )
        if session_counts != trace_counts:
            diff_count += 1
            if first_diff is None:
                first_diff = (index + 1, session_counts, trace_counts)
    return {
        "status": "ok" if diff_count == 0 else "mismatch",
        "diff_count": diff_count,
        "first_diff": first_diff[0] if first_diff else None,
        "session_counts": first_diff[1] if first_diff else None,
        "trace_counts": first_diff[2] if first_diff else None,
    }


def _join_worker_copies(run_dir: Path, pairs: list[tuple]) -> list[tuple]:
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
            data = json.load(stream, object_pairs_hook=_unique_fields)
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
    by_session: Counter[str] = Counter()
    by_trace: Counter[str] = Counter()
    candidates = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        source, target = item.get("session_file"), item.get("trace_file")
        if not isinstance(source, str) or not isinstance(target, str):
            continue
        by_session[source] += 1
        by_trace[target] += 1
        if source not in sessions or target not in traces:
            continue
        task, trial = item.get("task_id"), item.get("trial")
        if not isinstance(task, str) or not task or type(trial) is not int:
            continue
        # Batch worker and converter choose independent random suffixes.
        if (
            sessions[source][0].rsplit("_", 1)[0] == f"{task}_t{trial}"
            and traces[target][0].rsplit("_", 1)[0] == task
        ):
            candidates.append((source, target))

    joined = []
    used = set()
    for source, target in candidates:
        if by_session[source] != 1 or by_trace[target] != 1:
            continue
        session_stem, session = sessions[source]
        trace_stem, trace = traces[target]
        used.update((session_stem, trace_stem))
        joined.append((trace_stem, session, trace))
    return [pair for pair in pairs if pair[0] not in used] + joined


def find_pairs(run_dir: Path):
    sess_dir = run_dir / "sessions"
    sessions = {
        path.name.removesuffix(".session.jsonl"): path
        for path in sess_dir.glob("*.session.jsonl")
        if path.is_file()
    }
    pairs = []
    for stem, session in sessions.items():
        trace = run_dir / f"{stem}.jsonl"
        pairs.append((stem, session, trace if trace.is_file() else None))
    # Conversion writes trace_start first. Other JSONL files at the run
    # root (logs, timers) do not represent trials with a missing archive.
    for trace in run_dir.glob("*.jsonl"):
        if trace.stem not in sessions and trace.is_file():
            # Decode errors are signalled by None. Only the first readable
            # object can identify a trace, even if a log mentions one later.
            for record in _iter_jsonl_records(trace):
                if record is None:
                    continue
                if record.get("type") == "trace_start":
                    pairs.append((trace.stem, None, trace))
                break
    pairs = _join_worker_copies(run_dir, pairs)
    pairs.sort(key=lambda pair: pair[0])
    return pairs


def _check_csv_target(
    target: Path, display_name: str, sources: list[Path], ap: argparse.ArgumentParser
) -> os.stat_result | None:
    """Verify destination type and non-aliasing before creating dirs or writing."""
    try:
        previous = target.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(previous.st_mode):
        ap.error(f"--csv expected a regular file: {display_name}")
    for source in sources:
        if os.path.samestat(previous, source.stat()):
            ap.error(f"--csv would overwrite input file {source}")
    return previous


@contextmanager
def _csv_output(
    target: Path, display_name: str, sources: list[Path], ap: argparse.ArgumentParser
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
        help="compare assistant input/output counts turn by turn",
    )
    ap.add_argument("--csv", help="CSV path separate from session and trace inputs")
    args = ap.parse_args()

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
            _check_csv_target(csv_target, args.csv, [], ap)
        except (OSError, RuntimeError, ValueError) as exc:
            ap.error(f"--csv {args.csv}: {exc}")

    rows = []
    per_turn_results: dict[tuple[str, str], dict] = {}
    sources: list[Path] = []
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

    for run_dir in runs:
        pairs = find_pairs(run_dir)
        mapping = run_dir / "session_map.json"
        if args.csv and mapping.is_file():
            sources.append(mapping)
        if not pairs:
            if args.run is not None:
                ap.error(f"no session/trace pairs found in selected run: {args.run}")
            continue
        for stem, sess, trace in pairs:
            if args.csv:
                sources.extend(path for path in (sess, trace) if path is not None)
            summary["total_pairs"] += 1
            if sess is None:
                summary["missing_session"] += 1
                rows.append(
                    (run_dir.name, stem, None, trace_totals(trace), "missing_session")
                )
                if args.per_turn:
                    per_turn_results[(run_dir.name, stem)] = {
                        "status": "missing_session",
                        "diff_count": None,
                        "first_diff": None,
                        "session_counts": None,
                        "trace_counts": None,
                    }
                continue
            srow = session_totals(sess)
            if trace is None:
                summary["missing_trace"] += 1
                rows.append((run_dir.name, stem, srow, None, "missing_trace"))
                if args.per_turn:
                    per_turn_results[(run_dir.name, stem)] = {
                        "status": "missing_trace",
                        "diff_count": None,
                        "first_diff": None,
                        "session_counts": None,
                        "trace_counts": None,
                    }
                continue
            trow = trace_totals(trace)
            if args.per_turn:
                per_turn_results[(run_dir.name, stem)] = compare_turns(
                    session_turns(sess), trace_turns(trace)
                )
            if not srow["has_usage_evidence"] or not trow["has_usage_evidence"]:
                summary["insufficient_evidence"] += 1
                rows.append((run_dir.name, stem, srow, trow, "insufficient_evidence"))
                continue

            issues = []
            if srow["assistants"] != trow["assistants"]:
                issues.append("assistants")
                summary["assistants_mismatch"] += 1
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
            if any(reported is not None and reported != measured for reported, measured in end_counts):
                issues.append("trace_end")
                summary["trace_end_mismatch"] += 1
            if srow["cache_read"] or srow["cache_write"]:
                summary["cache_nonzero"] += 1
                issues.append("cache_nonzero")

            if not issues:
                summary["matched"] += 1
            rows.append((run_dir.name, stem, srow, trow, ",".join(issues) if issues else "ok"))

    if args.per_turn:
        summary["per_turn_ok"] = sum(
            result["status"] == "ok" for result in per_turn_results.values()
        )
        summary["per_turn_mismatch"] = sum(
            result["status"] == "mismatch" for result in per_turn_results.values()
        )
        summary["per_turn_insufficient_evidence"] = sum(
            result["status"] == "insufficient_evidence"
            for result in per_turn_results.values()
        )

    if csv_target is not None:
        try:
            _check_csv_target(csv_target, args.csv, sources, ap)
        except OSError as exc:
            ap.error(f"--csv {args.csv}: {exc}")

    print("=== Summary ===")
    for k, v in summary.items():
        print(f"  {k}: {v}")

    if args.per_turn:
        print("\n=== Per-turn ===")
        for run, stem, s, t, why in rows:
            result = per_turn_results[(run, stem)]
            status = result["status"]
            if status == "mismatch":
                session_counts = result["session_counts"]
                trace_counts = result["trace_counts"]
                print(
                    f"  [{status}] {run}/{stem}  "
                    f"differing_turns={result['diff_count']}  "
                    f"first_diff={result['first_diff']}  "
                    f"session(in={session_counts[0]}, out={session_counts[1]})  "
                    f"trace(in={trace_counts[0]}, out={trace_counts[1]})"
                )
            elif status == "ok":
                print(f"  [{status}] {run}/{stem}  differing_turns=0")
            else:
                print(f"  [{status}] {run}/{stem}  differing_turns=None")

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
                print(
                    f"  [{why}] {run}/{stem}  "
                    f"session(in={si}, out={so}, n={sa})  "
                    f"trace(in={t['input']}, out={t['output']}, n={t['assistants']}, "
                    f"end_in={t['end_input']}, end_out={t['end_output']}, end_total={t['end_total']})"
                )

    if args.detail:
        print("\n=== All rows ===")
        for run, stem, s, t, why in rows:
            print(f"  [{why}] {run}/{stem}  s_in={(s or {}).get('input')} s_out={(s or {}).get('output')} "
                  f"t_in={(t or {}).get('input')} t_out={(t or {}).get('output')}")

    if csv_target is not None:
        import csv

        with _csv_output(csv_target, args.csv, sources, ap) as f:
            w = csv.writer(f)
            header = [
                "run", "trial", "status",
                "session_assistants", "session_input", "session_output", "session_total",
                "session_cache_read", "session_cache_write",
                "trace_assistants", "trace_input", "trace_output",
                "trace_end_input", "trace_end_output", "trace_end_total",
            ]
            if args.per_turn:
                header.extend([
                    "per_turn_status", "per_turn_diff_count", "per_turn_first_diff",
                    "per_turn_session_input", "per_turn_session_output",
                    "per_turn_trace_input", "per_turn_trace_output",
                ])
            w.writerow(header)
            for run, stem, s, t, why in rows:
                row = [
                    run, stem, why,
                    *((s or {}).get(k) for k in ("assistants", "input", "output", "total", "cache_read", "cache_write")),
                    (t or {}).get("assistants"), (t or {}).get("input"), (t or {}).get("output"),
                    (t or {}).get("end_input"), (t or {}).get("end_output"), (t or {}).get("end_total"),
                ]
                if args.per_turn:
                    result = per_turn_results[(run, stem)]
                    session_counts = result["session_counts"] or (None, None)
                    trace_counts = result["trace_counts"] or (None, None)
                    row.extend([
                        result["status"], result["diff_count"], result["first_diff"],
                        session_counts[0], session_counts[1],
                        trace_counts[0], trace_counts[1],
                    ])
                w.writerow(row)
        print(f"\nCSV written: {args.csv}")


if __name__ == "__main__":
    main()
