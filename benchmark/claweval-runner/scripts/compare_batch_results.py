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

"""Compare recorded CE task outcomes without running agents or grading."""

import argparse
import csv
import errno
import json
import math
import os
import stat
import sys
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import IO, Any, TextIO

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
from comparison_paths import resolve_file_path, validate_parent_ancestors  # noqa: E402
from report_formatting import csv_safe_cell  # noqa: E402

COLUMNS = (
    "task_id",
    "outcome_change",
    "baseline_status",
    "candidate_status",
    "baseline_score",
    "candidate_score",
    "score_delta",
    "baseline_trials",
    "candidate_trials",
    "baseline_error_trials",
    "candidate_error_trials",
)


class BatchComparisonError(ValueError):
    """Recorded batch inputs cannot produce a valid comparison."""


@dataclass(frozen=True)
class Outcome:
    status: str
    score: Decimal | None
    trials: int | None
    error_trials: int | None


def _score(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError("avg_score must be a number or null")
    score = Decimal(value)
    # Use float only for the range check. Rounding before subtraction can
    # erase a recorded difference or turn a negative score into signed zero.
    number = float(score)
    if not math.isfinite(number) or score < 0 or (number == 0 and score != 0):
        raise ValueError("avg_score must be finite, nonnegative and in float range")
    return score


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # Once decoded into a dict, conflicting recorded outcomes are indistinguishable.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field in JSON object")
    return fields


def _has_error(value: object, task_id: str, field: str = "error") -> bool:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{field} must be a string or null: {task_id}")
    return bool(value and value.strip())


def _invalid_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number: {value}")


def _task_records(stream: TextIO) -> Iterator[dict[str, Any]]:
    """Decode one task at a time, leaving nested JSON to the standard decoder."""
    decoder = json.JSONDecoder(
        object_pairs_hook=_unique_fields, parse_float=Decimal, parse_constant=_invalid_constant
    )
    chunk = 64 * 1024
    buffer = ""
    pos = 0

    def peek() -> str:
        nonlocal buffer, pos
        while True:
            while pos < len(buffer) and buffer[pos] in " \t\r\n":
                pos += 1
            if pos < len(buffer):
                return buffer[pos]
            buffer = stream.read(chunk)
            pos = 0
            if not buffer:
                return ""

    if peek() != "[":
        raise ValueError("batch root must be a JSON array")
    pos += 1
    if peek() != "]":
        while True:
            # An object, unlike a number, cannot decode successfully before
            # its closing delimiter even if a read ends inside a token.
            if peek() != "{":
                raise ValueError("task records must be JSON objects")
            while True:
                try:
                    item, pos = decoder.raw_decode(buffer, pos)
                    break
                except RecursionError as error:
                    raise ValueError("JSON nesting is too deep") from error
                except json.JSONDecodeError:
                    # A task can span many chunks. Grow geometrically so a
                    # long trial history is not reparsed for every block.
                    block = stream.read(max(chunk, len(buffer) - pos))
                    if not block:
                        raise
                    buffer = buffer[pos:] + block
                    pos = 0
            yield item
            delimiter = peek()
            if delimiter == "]":
                break
            if delimiter != ",":
                raise ValueError("expected ',' or ']' after task record")
            pos += 1
    pos += 1
    if peek():
        raise ValueError("extra data after batch array")


def load_batch(path: Path) -> dict[str, Outcome]:
    """Validate and project recorded aggregates without recomputing grades."""
    try:
        resolved = resolve_file_path(
            path, label="batch input", reject_windows_trailing_dot_space=True
        )
        validate_parent_ancestors(resolved, label="batch input")
        with resolved.open(encoding="utf-8-sig") as stream:
            outcomes = {}
            for item in _task_records(stream):
                task_id = item.get("task_id")
                if not isinstance(task_id, str) or not task_id.strip():
                    raise ValueError("task_id must be a non-empty string")
                task_id.encode("utf-8")
                if task_id in outcomes:
                    raise ValueError(f"duplicate task_id: {task_id}")
                passed = item.get("avg_passed")
                if passed is not None and not isinstance(passed, bool):
                    raise ValueError(f"avg_passed must be a boolean or null: {task_id}")
                error = _has_error(item.get("error"), task_id)
                status = (
                    "error"
                    if error
                    else "unknown"
                    if passed is None
                    else "pass"
                    if passed
                    else "fail"
                )
                trial_data = item.get("trials")
                trials = error_trials = None
                if trial_data is not None:
                    if not isinstance(trial_data, list) or any(
                        not isinstance(trial, dict) for trial in trial_data
                    ):
                        raise ValueError(
                            f"trials must be an array of objects or null: {task_id}"
                        )
                    trials = len(trial_data)
                    error_trials = sum(
                        _has_error(
                            trial.get("error"), task_id, f"trials[{index}].error"
                        )
                        for index, trial in enumerate(trial_data)
                    )
                outcomes[task_id] = Outcome(
                    status, _score(item.get("avg_score")), trials, error_trials
                )
        return outcomes
    except RecursionError as error:
        raise BatchComparisonError(
            f"Invalid batch input {path}: JSON nesting exceeds the decoder limit"
        ) from error
    except InvalidOperation as error:
        raise BatchComparisonError(
            f"Invalid batch input {path}: number outside decimal range"
        ) from error
    except (OSError, ValueError) as error:
        raise BatchComparisonError(f"Invalid batch input {path}: {error}") from error


def _number(value: Decimal | int | None) -> str:
    if value is None:
        return ""
    if isinstance(value, int):
        return str(value)
    if value == 0:
        return "0"
    with localcontext(Context(prec=700)):
        formatted = format(value.normalize(), ".12g")
    mantissa, marker, exponent = formatted.partition("e")
    if "." in mantissa:
        mantissa = mantissa.rstrip("0").rstrip(".")
    return mantissa + marker + exponent


def comparison_rows(
    baseline: dict[str, Outcome], candidate: dict[str, Outcome]
) -> list[dict[str, str]]:
    """Return the collected rows for callers that need a list."""
    return list(_iter_comparison_rows(baseline, candidate))


def _iter_comparison_rows(
    baseline: dict[str, Outcome], candidate: dict[str, Outcome]
) -> Iterator[dict[str, str]]:
    """Join exact task IDs; score changes remain separate from pass transitions."""
    for task_id in sorted(baseline.keys() | candidate.keys()):
        before, after = baseline.get(task_id), candidate.get(task_id)
        left, right = (
            before.status if before else "missing",
            after.status if after else "missing",
        )
        if before is None:
            change = "added"
        elif after is None:
            change = "removed"
        elif "unknown" in (left, right):
            change = "unknown"
        elif left == "pass" and right != "pass":
            change = "regressed"
        elif left != "pass" and right == "pass":
            change = "improved"
        else:
            change = "unchanged" if left == right else "changed"
        delta = None
        if (
            before is not None
            and after is not None
            and before.score is not None
            and after.score is not None
        ):
            # Keep bounded working precision across the full float range.
            with localcontext(Context(prec=700)):
                delta = after.score - before.score
        yield {
            "task_id": task_id,
            "outcome_change": change,
            "baseline_status": left,
            "candidate_status": right,
            "baseline_score": _number(before.score if before else None),
            "candidate_score": _number(after.score if after else None),
            "score_delta": _number(delta),
            "baseline_trials": _number(before.trials if before else None),
            "candidate_trials": _number(after.trials if after else None),
            "baseline_error_trials": _number(before.error_trials if before else None),
            "candidate_error_trials": _number(after.error_trials if after else None),
        }


def _write_rows(stream: IO[str], rows: Iterable[dict[str, str]]) -> None:
    writer = csv.DictWriter(stream, fieldnames=COLUMNS)
    writer.writeheader()
    writer.writerows(
        {column: csv_safe_cell(value) for column, value in row.items()}
        for row in rows
    )


def _preflight_output(
    output: Path, sources: tuple[Path, Path]
) -> tuple[Path, int | None]:
    """Validate destination path, ancestors, aliasing, and type before I/O."""
    try:
        resolved = resolve_file_path(
            output, label="--output", reject_windows_trailing_dot_space=True
        )
        validate_parent_ancestors(resolved, label="--output")
        resolved_target = resolved.resolve()
        validate_parent_ancestors(resolved_target, label="--output")
        aliases_source = any(
            resolved_target == source.resolve()
            or (resolved.exists() and source.exists() and resolved.samefile(source))
            for source in sources
        )
    except (OSError, RuntimeError, ValueError) as error:
        raise BatchComparisonError(
            f"Cannot resolve output path {output}: {error}"
        ) from error
    if aliases_source:
        raise BatchComparisonError(f"Output aliases a batch input: {output}")
    # Replacing a FIFO would disconnect its reader and leave an ordinary
    # CSV at the pipe path. File output requires a regular destination.
    try:
        destination = resolved.stat()
    except FileNotFoundError:
        if resolved.is_symlink():
            raise BatchComparisonError(f"Output is a dangling symlink: {output}")
        return resolved, None
    if not stat.S_ISREG(destination.st_mode):
        raise BatchComparisonError(f"Output is not a regular file: {output}")
    # Atomic replacement must update the file the caller sees, not detach
    # the symlink or leave another name pointing to an obsolete comparison.
    if destination.st_nlink > 1:
        raise BatchComparisonError(f"Output has multiple hard links: {output}")
    if not os.path.samestat(destination, resolved_target.stat()):
        raise BatchComparisonError(f"Output resolves to a different file: {output}")
    return resolved_target, destination.st_mode & 0o777


def write_comparison(
    output: Path, sources: tuple[Path, Path], rows: Iterable[dict[str, str]]
) -> None:
    """Publish a complete UTF-8 comparison through an owned temporary file."""
    output, mode = _preflight_output(output, sources)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=output.parent,
            prefix=".batch-comparison-",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            _write_rows(stream, rows)
        if mode is not None:
            temporary.chmod(mode)
        os.replace(temporary, output)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as error:
                print(
                    f"Warning: cannot remove temporary comparison {temporary}: {error}",
                    file=sys.stderr,
                )


def _file_path(value: str) -> Path:
    try:
        return resolve_file_path(
            value, label="path", reject_windows_trailing_dot_space=True
        )
    except (OSError, ValueError) as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--baseline", type=_file_path, required=True, help="Baseline batch_results.json"
    )
    parser.add_argument(
        "--candidate",
        type=_file_path,
        required=True,
        help="Candidate batch_results.json",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=_file_path,
        help="Optional CSV path; default: UTF-8 stdout",
    )
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", newline="")
    try:
        if args.output is not None:
            _preflight_output(args.output, (args.baseline, args.candidate))
        rows = _iter_comparison_rows(
            load_batch(args.baseline), load_batch(args.candidate)
        )
        if args.output is None:
            _write_rows(sys.stdout, rows)
        else:
            write_comparison(args.output, (args.baseline, args.candidate), rows)
    except (BatchComparisonError, OSError) as error:
        if isinstance(error, BrokenPipeError) or (
            isinstance(error, OSError)
            and os.name == "nt"
            and error.errno == errno.EINVAL
            and error.filename is None
        ):
            raise
        print(f"Cannot compare batches: {error}", file=sys.stderr)
        return 1
    return 0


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
    code = 0
    pending = None
    try:
        code = main()
    except OSError as error:
        if error.errno == errno.EPIPE or (os.name == "nt" and error.errno == errno.EINVAL and error.filename is None):
            return _report_stdout_failure("batch comparison output", error)
        raise
    except SystemExit as error:
        pending = error
    if sys.stdout is not None:
        try:
            sys.stdout.flush()
        except (OSError, ValueError) as error:
            return _report_stdout_failure("batch comparison output", error)
    if pending is not None:
        raise pending
    return code


if __name__ == "__main__":
    raise SystemExit(_run_cli())
