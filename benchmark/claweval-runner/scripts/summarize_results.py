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

"""Summarize batch_results.json into a table with one task header row and three trial sub-rows.

Usage:
    # Default: looks for batch_results.json in claw-eval/traces/<latest>/
    python scripts/summarize_results.py

    # Specify input file directly
    python scripts/summarize_results.py --input /path/to/batch_results.json

    # Use a claw-eval config YAML to resolve base dirs
    python scripts/summarize_results.py --config claw-eval/config_general.yaml

    # Include LLM failure analysis from generate_trial_reports.py output
    python scripts/summarize_results.py \
        --input /path/to/batch_results.json \
        --report-dir /path/to/reports/

    # Output as CSV to file
    python scripts/summarize_results.py --format csv --output results.csv
"""

import argparse
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

from report_formatting import (
    build_table as build_table,
    col_widths as col_widths,
    count_passed_tasks,
    count_passed_trials,
    extract_failure_info as extract_failure_info,
    extract_trial_hash as extract_trial_hash,
    fmt as fmt,
    index_trial_report,
    load_batch_results,
    render_csv as render_csv,
    render_table as render_table,
    reported_pass_percentage,
    trial_totals,
    unique_batch_fields,
    validate_pass_flags,
)

from report_paths import (
    check_batch_output,
    expand_report_path,
    find_latest_batch_dir,
    has_control_chars,
    iter_trial_reports,
    report_fs_path,
    report_path_text,
    validate_dir_target,
    validate_file_target,
)

try:
    import yaml
except ImportError:
    yaml = None

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent
DEFAULT_BASE_DIR = REPO_DIR


def find_latest_trace_dir(base: Path) -> Path | None:
    """Find the most recently modified batch under base/claw-eval/traces/."""
    return find_latest_batch_dir(base / "claw-eval" / "traces")


def _validate_file_arg(raw: str, flag: str) -> Path:
    path = expand_report_path(raw, flag=flag)
    validate_file_target(path, flag=flag, raw=raw)
    return path


def _validate_cli_paths(args: argparse.Namespace) -> None:
    """Validate and expand explicit CLI path arguments before disk I/O."""
    for attr, flag in (("input", "--input"), ("config", "--config"), ("output", "--output")):
        raw = getattr(args, attr)
        if attr == "output" and raw == os.devnull:
            # Only the literal discard target is special, never an alias or input.
            continue
        if raw is not None:
            setattr(args, attr, str(_validate_file_arg(raw, flag)))
    if args.report_dir is not None:
        report_path = expand_report_path(args.report_dir, flag="--report-dir")
        validate_dir_target(report_path, flag="--report-dir")
        args.report_dir = str(report_path)


def resolve_input(args) -> Path:
    """Resolve the batch_results.json path from args."""
    if args.input is not None:
        if args.config is not None:
            _validate_file_arg(args.config, "--config")
        return _validate_file_arg(args.input, "--input")

    traces = DEFAULT_BASE_DIR / "claw-eval" / "traces"
    if args.config is not None:
        raw_config = args.config
        try:
            config_path = _validate_file_arg(raw_config, "--config")
        except (OSError, ValueError) as error:
            print(f"Error reading {raw_config}: {error}", file=sys.stderr)
            sys.exit(1)
        if yaml is None:
            print("Error: pyyaml is required for --config. Install with: pip install pyyaml", file=sys.stderr)
            sys.exit(1)
        try:
            from yaml_validation import load_yaml_unique

            with open(config_path, encoding="utf-8") as f:
                cfg = load_yaml_unique(f)
            if cfg is not None and not isinstance(cfg, dict):
                raise ValueError("expected a YAML mapping")
            defaults = (cfg or {}).get("defaults")
            if defaults is not None and not isinstance(defaults, dict):
                raise ValueError("defaults must be a mapping or null")
            directory = (defaults or {}).get("trace_dir")
            if directory is not None and not isinstance(directory, str):
                raise ValueError("defaults.trace_dir must be a string or null")
            if directory is not None and has_control_chars(directory):
                raise ValueError("defaults.trace_dir must not contain control characters")
            # Preserve existing defaults.trace_dir whitespace trimming contract.
            trimmed = directory.strip() if directory is not None else ""
            if trimmed:
                expanded = expand_report_path(
                    trimmed, flag="defaults.trace_dir", anchor_relative_tilde=False
                )
                expanded = Path(report_fs_path(str(expanded)))
                traces = expanded if expanded.is_absolute() else config_path.parent / expanded
                if not traces.is_absolute() and traces.parts and traces.parts[0].startswith("~"):
                    traces = Path.cwd() / traces
            else:
                traces = config_path.parent / "traces"
        except RecursionError:
            print(
                f"Error reading {config_path}: YAML is nested too deeply to load",
                file=sys.stderr,
            )
            sys.exit(1)
        except (OSError, ValueError, yaml.YAMLError) as error:
            print(f"Error reading {config_path}: {error}", file=sys.stderr)
            sys.exit(1)

    latest = find_latest_batch_dir(traces)
    if latest:
        return latest / "batch_results.json"

    print(f"Error: no batch result directories found in {traces}.", file=sys.stderr)
    print("  Use --input to specify batch_results.json path.", file=sys.stderr)
    sys.exit(1)


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant: {value}")


def load_data(path):
    with open(path, encoding="utf-8-sig") as f:
        return load_batch_results(f, parse_constant=_reject_constant)


def load_reports(report_dir: str | None, *, sources: list[Path] | None = None) -> dict:
    """Load per-trial JSON reports generated by generate_trial_reports.py.

    If supplied, sources collects the paths of accepted reports.
    Returns dict mapping trace filename (e.g. M001_clock_abc123.jsonl) -> report dict.
    """
    reports = {}
    conflicts: set[str] = set()
    if report_dir is None:
        return reports
    rd = expand_report_path(report_dir, flag="--report-dir")
    validate_dir_target(rd, flag="--report-dir")
    if not rd.is_dir():
        print(f"Warning: report directory not found: {report_dir}", file=sys.stderr)
        return reports
    for rp in iter_trial_reports(rd):
        try:
            with open(rp, encoding="utf-8-sig") as f:
                report = json.load(
                    f,
                    object_pairs_hook=unique_batch_fields,
                    parse_constant=_reject_constant,
                )
            if not isinstance(report, dict):
                continue
            if "trace_file" not in report:
                continue
            trace_file = report["trace_file"]
            if not isinstance(trace_file, str) or not trace_file.strip():
                print(f"Skipping {rp}: invalid trace_file", file=sys.stderr)
                continue
            index_trial_report(reports, conflicts, trace_file, report)
            if sources is not None:
                sources.append(rp)
        except (json.JSONDecodeError, KeyError):
            continue
        except (OSError, ValueError, RecursionError) as error:
            print(f"Skipping {rp}: {error}", file=sys.stderr)
            continue
    return reports


def write_summary(
    path: str,
    output: str,
    newline: str | None,
    sources: list[Path],
    parser: argparse.ArgumentParser,
) -> None:
    """Publish a regular file only after the complete stream has closed."""
    if path == os.devnull:
        return
    # Keep the original path for the OS checks (including a trailing slash).
    try:
        destination = os.stat(path)
    except FileNotFoundError:
        parent, name = os.path.split(path)
        if not name or name in (".", "..") or os.path.islink(path):
            raise
        target = Path(parent).resolve(strict=True) / name
        destination = None
    else:
        # Require write access as before, and stream directly to pipes/devices.
        with open(path, "a", encoding="utf-8", newline=newline) as stream:
            destination = os.fstat(stream.fileno())
            if not stat.S_ISREG(destination.st_mode):
                stream.write(output)
                return
            for source in sources:
                if os.path.samestat(destination, source.stat()):
                    parser.error(f"--output would overwrite input file {source}")

        # Follow an output symlink without replacing the link itself.
        target = Path(path).resolve(strict=True)
        if destination.st_nlink > 1:
            parser.error("--output has multiple hard links; choose a separate file")
        if not os.path.samestat(destination, target.stat()):
            parser.error("--output resolves to a different file")

    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline=newline,
            dir=target.parent,
            prefix=".summary-",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(output)
        if destination is not None:
            temporary.chmod(destination.st_mode & 0o777)
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(
        description="Summarize batch evaluation results.", allow_abbrev=False
    )
    parser.add_argument("--input", "-i", default=None,
                        help="Path to batch_results.json (default: latest trace dir)")
    parser.add_argument("--config", "-c", default=None,
                        help="Config YAML; relative trace_dir paths start at the config directory")
    parser.add_argument("--report-dir", "-r", default=None,
                        help="Directory containing per-trial JSON reports (from generate_trial_reports.py)")
    parser.add_argument("-f", "--format", choices=["table", "csv"], default="table",
                        help="Output format (default: table)")
    parser.add_argument("-o", "--output", default=None,
                        help="Output file path (default: stdout)")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    try:
        _validate_cli_paths(args)
    except (ValueError, IsADirectoryError, NotADirectoryError) as error:
        parser.error(str(error))

    input_file = resolve_input(args)
    print(f"Reading: {input_file}", file=sys.stderr)

    sources = [input_file]
    if args.config is not None and args.output is not None:
        # --input overrides batch discovery, not protection of a named config.
        config = Path(args.config)
        if args.input is None or config.exists():
            sources.append(config)
    reports = load_reports(args.report_dir, sources=sources)
    if reports:
        print(f"Loaded {len(reports)} trial reports from: {args.report_dir}", file=sys.stderr)

    try:
        data = load_data(input_file)
        validate_pass_flags(data)
        trial_totals(data)  # Check the same measurements as the structured report.
    except ValueError as error:
        sys.exit(f"Error: batch_results.json: {error}")
    rows = build_table(data, reports)

    if args.format == "csv":
        output = render_csv(rows)
    else:
        output = render_table(rows)
        # Summary stats for table mode
        total_tasks = len(data)
        passed_tasks = count_passed_tasks(data)
        total_trials = sum(len(t.get("trials", [])) for t in data)
        passed_trials = sum(count_passed_trials(t.get("trials", [])) for t in data)
        task_pct = reported_pass_percentage(passed_tasks, total_tasks)
        trial_pct = reported_pass_percentage(passed_trials, total_trials)
        output += f"\n\nSummary: {total_tasks} tasks, {passed_tasks} passed ({task_pct}%)\n"
        output += f"Trials: {total_trials} total, {passed_trials} passed ({trial_pct}%)\n"

    if args.output is not None:
        if args.output != os.devnull:
            try:
                check_batch_output(Path(args.output), input_file)
            except (OSError, RuntimeError, ValueError) as error:
                parser.error(f"--output {error}")
        newline = "" if args.format == "csv" else None
        write_summary(args.output, output, newline, sources, parser)
        print(f"Written to {report_path_text(args.output)}")
    elif args.format == "csv":
        # csv.writer already terminated every record, including the last.
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(newline="")
        sys.stdout.write(output)
    else:
        print(output)


if __name__ == "__main__":
    try:
        main()
    except OSError as error:
        sys.exit(f"Error: {error}")
