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
import csv
import json
import os
import stat
import sys
import tempfile
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path, PureWindowsPath
from typing import Any


def _iter_jsonl_records(path: Path) -> Iterator[dict[str, Any] | None]:
    """Stream physical records without buffering the complete transcript."""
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
                record = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(record, dict):
                yield record


def _token_count(value: Any) -> int | None:
    """Keep explicit integer counts, including zero, separate from missing values."""
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or not stripped.isascii() or not stripped.isdigit():
            return None
        value = stripped
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return count if count >= 0 else None


def session_totals(path: Path) -> dict:
    n_assist = 0
    measured = 0
    in_sum = out_sum = total_sum = cache_r = cache_w = 0
    last_total = None
    readable = True
    for rec in _iter_jsonl_records(path):
        if rec is None:
            readable = False
            continue
        msg = rec.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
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
            for count in (input_tokens, output_tokens, total_tokens, cache_read, cache_write)
        ):
            measured += 1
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
    for rec in _iter_jsonl_records(path):
        if rec is None:
            readable = False
            continue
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
    pairs.sort(key=lambda pair: pair[0])
    return pairs


def _resolve_selected_run_dir(root: Path, run_name: str, ap: argparse.ArgumentParser) -> Path:
    if (
        not run_name
        or run_name in {".", ".."}
        or "\x00" in run_name
        or "/" in run_name
        or "\\" in run_name
    ):
        ap.error("--run must name a direct child directory of --root")
    candidate_rel = Path(run_name)
    if (
        candidate_rel.is_absolute()
        or candidate_rel.drive
        or PureWindowsPath(run_name).drive
        or candidate_rel.root
        or candidate_rel.name != run_name
    ):
        ap.error("--run must name a direct child directory of --root")
    run_dir = root / run_name
    try:
        resolved_root = root.resolve()
        resolved_run = run_dir.resolve()
    except (OSError, RuntimeError):
        ap.error(f"no such run directory: {run_name}")
    if resolved_run.parent != resolved_root:
        ap.error("--run must name a direct child directory of --root")
    if not run_dir.is_dir():
        ap.error(f"no such run directory: {run_name}")
    return run_dir


def _write_csv_report(
    csv_path: str,
    rows: list[tuple[str, str, dict | None, dict | None, str]],
    sources: list[Path],
    ap: argparse.ArgumentParser,
) -> None:
    if (
        not csv_path
        or not csv_path.strip()
        or "\x00" in csv_path
        or csv_path.endswith(("/", "\\"))
    ):
        ap.error("--csv must be a valid file path")
    raw_target = Path(csv_path)
    dest_stat: os.stat_result | None = None
    try:
        dest_stat = raw_target.stat()
    except FileNotFoundError:
        dest_stat = None
    except OSError as exc:
        ap.error(f"--csv must be a valid file path: {csv_path} ({exc})")
    if dest_stat is not None:
        if stat.S_ISDIR(dest_stat.st_mode):
            ap.error(f"--csv path is a directory: {csv_path}")
        if stat.S_ISREG(dest_stat.st_mode):
            for source in sources:
                try:
                    source_stat = source.stat()
                except OSError:
                    continue
                if os.path.samestat(dest_stat, source_stat):
                    ap.error(f"--csv would overwrite input file {source}")

    header = [
        "run", "trial", "status",
        "session_assistants", "session_input", "session_output", "session_total",
        "session_cache_read", "session_cache_write",
        "trace_assistants", "trace_input", "trace_output",
        "trace_end_input", "trace_end_output", "trace_end_total",
    ]
    body_rows = [
        [
            run, stem, why,
            *((s or {}).get(k) for k in ("assistants", "input", "output", "total", "cache_read", "cache_write")),
            (t or {}).get("assistants"), (t or {}).get("input"), (t or {}).get("output"),
            (t or {}).get("end_input"), (t or {}).get("end_output"), (t or {}).get("end_total"),
        ]
        for run, stem, s, t, why in rows
    ]

    if dest_stat is not None and not stat.S_ISREG(dest_stat.st_mode):
        try:
            with open(raw_target, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(header)
                w.writerows(body_rows)
        except OSError as exc:
            ap.error(f"cannot write --csv {csv_path}: {exc}")
        return

    try:
        target = raw_target.resolve() if raw_target.is_symlink() else raw_target
    except (OSError, RuntimeError):
        ap.error(f"--csv must be a valid file path: {csv_path}")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        ap.error(f"cannot create parent directory for --csv {csv_path}: {exc}")
    existing_mode = stat.S_IMODE(dest_stat.st_mode) if dest_stat is not None else None
    tmp_path: str | None = None
    fd = -1
    try:
        try:
            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
            )
        except OSError as exc:
            ap.error(f"cannot write --csv {csv_path}: {exc}")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                fd = -1
                w = csv.writer(f)
                w.writerow(header)
                w.writerows(body_rows)
                f.flush()
                os.fsync(f.fileno())
            if existing_mode is not None:
                with suppress(OSError):
                    os.chmod(tmp_path, existing_mode)
            os.replace(tmp_path, target)
            tmp_path = None
        except OSError as exc:
            ap.error(f"cannot write --csv {csv_path}: {exc}")
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
        if tmp_path is not None:
            with suppress(OSError):
                os.unlink(tmp_path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="claw-eval/traces", help="traces root dir")
    ap.add_argument("--run", help="only one run dir name; default: scan all")
    ap.add_argument("--detail", action="store_true", help="print per-trial rows even when matched")
    ap.add_argument("--csv", help="CSV path separate from session and trace inputs")
    args = ap.parse_args()

    if not args.root or not args.root.strip() or "\x00" in args.root:
        print(f"no such dir: {args.root}", file=sys.stderr)
        sys.exit(1)
    root = Path(args.root)
    try:
        root_is_dir = root.is_dir()
    except (OSError, RuntimeError, ValueError):
        root_is_dir = False
    if not root_is_dir:
        print(f"no such dir: {root}", file=sys.stderr)
        sys.exit(1)

    if args.run is not None:
        runs = [_resolve_selected_run_dir(root, args.run, ap)]
    else:
        try:
            runs = sorted(p for p in root.iterdir() if p.is_dir())
        except (OSError, RuntimeError) as exc:
            print(f"no such dir: {root}: {exc}", file=sys.stderr)
            sys.exit(1)

    rows = []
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
        "cache_nonzero": 0,
    }

    for run_dir in runs:
        pairs = find_pairs(run_dir)
        if not pairs:
            if args.run is not None:
                ap.error(f"no session/trace pairs found in selected run: {args.run}")
            continue
        for stem, sess, trace in pairs:
            if args.csv is not None:
                sources.extend(path for path in (sess, trace) if path is not None)
            summary["total_pairs"] += 1
            if sess is None:
                summary["missing_session"] += 1
                rows.append(
                    (run_dir.name, stem, None, trace_totals(trace), "missing_session")
                )
                continue
            srow = session_totals(sess)
            if trace is None:
                summary["missing_trace"] += 1
                rows.append((run_dir.name, stem, srow, None, "missing_trace"))
                continue
            trow = trace_totals(trace)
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

    if args.csv is not None:
        _write_csv_report(args.csv, rows, sources, ap)
        print(f"\nCSV written: {args.csv}")


if __name__ == "__main__":
    main()
