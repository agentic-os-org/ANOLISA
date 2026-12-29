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

"""Run claw-eval grader on a trace file.

Standalone grader runner that:
1. Loads a trace file (JSONL)
2. Loads the task-specific grader
3. Configures LLM judge (for rubric-based scoring)
4. Runs grading
5. Appends grading_result to the trace
6. Prints scores

Usage:
    python grader_runner.py \
        --trace /path/to/trace.jsonl \
        --task-yaml /path/to/task.yaml
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import inspect
import json
import math
import os
import re
import stat
import sys
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from copy import copy, deepcopy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any

# Add claw-eval to path (repo root is two levels up from src/ce_runner/)
_CLAW_EVAL_SRC = Path(__file__).resolve().parent.parent.parent / "claw-eval" / "src"
if _CLAW_EVAL_SRC.is_dir():
    sys.path.insert(0, str(_CLAW_EVAL_SRC))

from claw_eval.graders.registry import get_grader
from claw_eval.graders.llm_judge import LLMJudge
from claw_eval.models.scoring import compute_task_score, is_pass
from claw_eval.models.task import TaskDefinition
from claw_eval.trace.reader import load_trace

if __name__ == "__main__" and not __package__:
    from audit_actions import audit_for_action
    from grader_paths import load_env_snapshot_file, validate_grader_file_path
    from session_order import INTERRUPTED_STOP_REASONS, decode_event
    from snapshot_images import has_reference_image, sandbox_reference_paths
else:
    from ce_runner.audit_actions import audit_for_action
    from ce_runner.grader_paths import load_env_snapshot_file, validate_grader_file_path
    from ce_runner.session_order import INTERRUPTED_STOP_REASONS, decode_event
    from ce_runner.snapshot_images import has_reference_image, sandbox_reference_paths


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class _TraceChanged(RuntimeError):
    """The grader detected another writer before publishing its result."""

    def __init__(self) -> None:
        super().__init__("trace changed during grading; retry with the latest evidence")


class _GraderChanged(RuntimeError):
    """A batch worker would grade a different revision from the checkpoint."""


def _load_batch_grader(directory: Path, task_id: str, expected: str) -> Any:
    """Compile the exact bytes checked against the batch checkpoint."""
    from ce_runner._common import task_grader_digest, task_grader_path

    path = task_grader_path(directory, task_id)
    changed = _GraderChanged(
        "Grader changed since batch selection. Restore grader.py and retry "
        "with --retry-failed or start a new batch."
    )
    if not path.is_file():
        if expected == "missing":
            raise FileNotFoundError(f"No grader found at {path} for task_id={task_id!r}")
        raise changed
    if expected == "missing":
        raise changed
    spec = importlib.util.spec_from_file_location(f"task_grader_{task_id}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load grader module from {path}")
    try:
        source = spec.loader.get_data(str(path))
    except (FileNotFoundError, IsADirectoryError) as exc:
        raise changed from exc
    if task_grader_digest(directory, task_id, source=source) != expected:
        raise changed

    # Mirror the pinned registry's class lookup without reopening the source.
    from claw_eval.graders.base import AbstractGrader

    module = importlib.util.module_from_spec(spec)
    exec(compile(source, str(path), "exec", dont_inherit=True), vars(module))
    for _, cls in inspect.getmembers(module, inspect.isclass):
        if cls.__module__ == module.__name__ and issubclass(cls, AbstractGrader):
            grader = cls()
            try:
                current = task_grader_digest(directory, task_id)
            except (FileNotFoundError, IsADirectoryError) as exc:
                raise changed from exc
            if current != expected:
                raise changed
            return grader
    raise ValueError(f"No AbstractGrader subclass found in {path}")


class _IncompleteTrace(RuntimeError):
    """The writer may still have the trace open for appending."""


def _trace_version(path: Path) -> tuple[int, int, int, int, int]:
    """Detect path replacement and in-place changes while the judge runs."""
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _validate_single_trial(
    events: list[dict[str, Any]], trace_id: str, *, require_trace_end: bool
) -> None:
    """Check boundaries that load_trace loses when grouping events by type."""
    started = ended = False
    for index, event in enumerate(events, 1):
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if event.get("trace_id", trace_id) != trace_id:
            raise ValueError(
                f"Cannot grade trace: conflicting trace_id at event {index}"
            )
        if kind == "trace_start":
            if started:
                raise ValueError(
                    f"Cannot grade trace: second trace_start at event {index}"
                )
            started = True
        elif not started:
            raise ValueError(f"Cannot grade trace: {kind} before trace_start")
        elif ended and kind != "grading_result":
            raise ValueError(f"Cannot grade trace: {kind} after trace_end")
        elif kind == "trace_end":
            # The native loop writes trace_end even when it re-raises for retry.
            if event.get("failure_modes"):
                raise ValueError(
                    "Cannot grade trace: trace_end.failure_modes records an "
                    "execution failure. Rerun the trial before grading."
                )
            ended = True

    # TraceWriter flushes each event. A stable snapshot between writes does
    # not mean it is safe to replace the file under its open append handle.
    if require_trace_end and not ended:
        raise _IncompleteTrace(
            "missing trace_end: wait for the trial to finish before grading"
        )


def _bind_env_snapshot(events: list[dict], snapshot: dict | None) -> dict | None:
    """Keep the runner's capture ID across regrades, outside task evidence."""
    capture = None
    if isinstance(snapshot, dict) and "env_snapshot_id" in snapshot:
        snapshot = snapshot.copy()
        capture = snapshot.pop("env_snapshot_id")
        if not isinstance(capture, str) or not capture:
            raise ValueError("Invalid capture ID in --env-snapshot")

    # The pinned reader drops extra fields, so use the original trace header.
    header = next(
        (e for e in events if isinstance(e, dict) and e.get("type") == "trace_start"),
        None,
    )
    if header is None:
        return snapshot
    if "env_snapshot_id" in header:
        if header["env_snapshot_id"] != capture:
            raise ValueError("Pass this trial's matching capture with --env-snapshot")
    elif capture and not any(
        isinstance(e, dict) and e.get("type") == "grading_result" for e in events
    ):
        # Do not infer provenance for an already graded legacy trace.
        header["env_snapshot_id"] = capture
    return snapshot


def _validate_snapshot_coverage(task: TaskDefinition, snapshot: dict | None) -> None:
    """Check the trial inputs independently of the reported command outcomes."""
    entries = snapshot if isinstance(snapshot, dict) else {}
    for index, command in enumerate(task.env_snapshot_commands, start=1):
        record = entries.get(f"cmd:{command}")
        if not isinstance(record, dict) or not record:
            raise ValueError(
                f"Missing snapshot command {index} result for {task.task_id}. "
                "Pass this trial's env_snapshot.json with --env-snapshot."
            )

    for index, path in enumerate(getattr(task, "env_snapshot_files", ()), start=1):
        # The collector records each literal read, even for a missing file.
        # Globs have one entry per match and may legitimately match nothing.
        if "*" in path or "?" in path:
            continue
        record = entries.get(f"file:{path}")
        if not isinstance(record, dict) or not record:
            raise ValueError(
                f"Missing snapshot file {index} result for {task.task_id}. "
                "Pass this trial's env_snapshot.json with --env-snapshot."
            )

    references = sandbox_reference_paths(getattr(task, "sandbox_grader_files", ()))
    for index, path in enumerate(references, start=1):
        if not has_reference_image(entries.get(f"file:{path}")):
            raise ValueError(
                f"Missing or invalid sandbox reference image {index} for {task.task_id}. "
                "Restore the complete env_snapshot.json or retry this trial."
            )


def _has_probe_result(code: Any, stdout: Any) -> bool:
    """Check the pinned quiet JSON probe, including its negative result."""
    if type(code) is not int or not isinstance(stdout, str):
        return False
    try:
        report = json.loads(stdout)
    except ValueError:
        return False
    # ffprobe still emits an empty object for missing or invalid inputs.
    if code == 1:
        return report == {}
    return (
        code == 0
        and isinstance(report, dict)
        and isinstance(report.get("format"), dict)
        and isinstance(report.get("streams"), list)
        and all(isinstance(stream, dict) for stream in report["streams"])
    )


# These pinned verifiers print a report even for missing agent outputs.
# Other commands may legitimately exit nonzero without writing anything.
_VERIFIER_FIELDS = {
    "fixtures/verify_encoder.py": {"file_exists", "decode_success"},
    "fixtures/verify_recovery.py": {"correct_records", "wal_fixed"},
    "fixtures/verify_migration.py": {"schema_score", "data_score"},
    "fixtures/verify_decode.py": {"packet_accuracy", "crc_accuracy"},
}


def _has_verifier_report(stdout: Any, fields: set[str]) -> bool:
    if not isinstance(stdout, str):
        return False
    # Match the graders' first parseable object, including any log prefix.
    for line in stdout.splitlines():
        if not line.lstrip().startswith("{"):
            continue
        try:
            report = json.loads(line.strip())
        except json.JSONDecodeError:
            continue
        return fields.issubset(report)
    return False


def _select_video_samples(task: TaskDefinition, snapshot: dict) -> dict:
    """Limit literal PNG reads to the sequence written by this FFmpeg run."""
    for command in task.env_snapshot_commands:
        # The pinned sampler starts numbering at one. Other tasks use
        # globs, other producers or unrelated files in the same directory.
        match = re.fullmatch(
            r"mkdir -p (/workspace/[\w./-]+) && ffmpeg -i (\S+) -vf [\"']?select=\S+ "
            r"-vsync vfr (\1/[\w.-]*)%03d\.png -y",
            command,
        )
        if not match:
            continue
        source, prefix = match[2], match[3]
        paths = [
            path
            for path in getattr(task, "env_snapshot_files", ())
            if re.fullmatch(re.escape(prefix) + r"\d{3}\.png", path)
        ]
        if not paths:
            continue

        # FFmpeg -y overwrites only files it emits. A shorter clip can
        # leave the end of a previous sequence intact.
        result = snapshot[f"cmd:{command}"]
        code = result.get("exit_code")
        stderr = result.get("stderr") or ""
        if type(code) is not int or not isinstance(stderr, str):
            raise ValueError("Invalid FFmpeg result in env_snapshot.json")
        if code:
            # An invalid submission has no frames. A failed sampler gives
            # no usable verdict, even if it printed a final frame count.
            # Match only terminal input diagnostics, including older
            # FFmpeg versions that prefix the error with the input path.
            invalid = "Invalid data found when processing input"
            terminal = stderr.rstrip().rpartition("\n")[2]
            if code in (126, 127) or terminal not in {
                invalid,
                f"{source}: {invalid}",
                f"{source}: No such file or directory",
                f"Error opening input files: {invalid}",
                "Error opening input files: No such file or directory",
            }:
                raise RuntimeError(
                    "FFmpeg sampling failed. Check the sandbox command output "
                    "in env_snapshot.json and retry the trial."
                )
            count = 0
        else:
            # Only the final statistics use Lsize. An interim progress
            # report can have a smaller count even on a successful run.
            counts = re.findall(
                r"^frame= *(\d+) +fps=.*\bLsize=",
                stderr.replace("\r", "\n"),
                re.MULTILINE,
            )
            if len(counts) != 1 or int(counts[0]) > len(paths):
                raise ValueError("Invalid FFmpeg frame count in env_snapshot.json")
            count = int(counts[0])

        selected = snapshot.copy()
        for path in paths:
            selected.pop(f"file:{path}", None)
        for index in range(1, count + 1):
            path = f"{prefix}{index:03d}.png"
            key = f"file:{path}"
            if path not in paths or not has_reference_image(snapshot.get(key)):
                raise ValueError(f"Missing FFmpeg frame {key} in env_snapshot.json")
            selected[key] = snapshot[key]
        snapshot = selected
    return snapshot


def _select_recorded_frames(task: TaskDefinition, snapshot: dict) -> dict:
    """Give the visual grader only the frames written by take_recording.py."""
    directory = "/workspace/grading_frames/"
    if directory + "*.png" not in getattr(task, "env_snapshot_files", ()):
        return snapshot

    for command in task.env_snapshot_commands:
        argv = command.split(maxsplit=2)
        if len(argv) < 2 or argv[1] != "/workspace/fixtures/take_recording.py":
            continue
        # The recorder reuses the directory. The pinned graders sort every
        # image in it, and some select only the first three.
        prefix = f"file:{directory}"
        selected = {k: v for k, v in snapshot.items() if not k.startswith(prefix)}
        result = snapshot[f"cmd:{command}"]
        code = result.get("exit_code", 0)
        if type(code) is not int:
            raise ValueError("Invalid recording exit code in env_snapshot.json")
        try:
            report = json.loads(result.get("stdout", ""))
        except (TypeError, ValueError, RecursionError) as exc:
            if code:
                raise RuntimeError(
                    "Page recorder exited without a readable report. "
                    "Check stderr in env_snapshot.json and retry the trial."
                ) from exc
            raise ValueError(
                "Unreadable recording report in env_snapshot.json"
            ) from exc

        if code:
            # The pinned script reports page errors with exit 1. A shell
            # failure or an exception creating the frame directory can
            # terminate it before the browser has even opened the page.
            error = report.get("error") if isinstance(report, dict) else None
            if (
                code != 1
                or not isinstance(error, str)
                or not error.strip()
                or report.get("ok") is not False
            ):
                raise RuntimeError(
                    "Invalid page recorder failure report in env_snapshot.json"
                )
            if error == "playwright not installed" or error.startswith(
                ("BrowserType.launch:", "[Errno ")
            ):
                raise RuntimeError(
                    "Page recorder failed. Check Playwright, Chromium and "
                    "the frame output directory in the sandbox and retry the trial."
                )
            return selected

        count = report.get("frames") if isinstance(report, dict) else None
        if (
            type(count) is not int
            or count < 1
            or report.get("ok") is not True
            or report.get("output_dir") not in (directory, directory.rstrip("/"))
        ):
            raise ValueError("Invalid recording report in env_snapshot.json")

        for index in range(count):
            key = f"{prefix}frame_{index:03d}.png"
            frame = snapshot.get(key)
            if (
                not isinstance(frame, dict)
                or frame.get("encoding") != "base64"
                or not isinstance(frame.get("content"), str)
                or not frame["content"].strip()
            ):
                raise ValueError(f"Missing recorded frame {key} in env_snapshot.json")
            selected[key] = frame
        return selected
    return snapshot


def _normalize_judge_config(judge_config: dict | None) -> dict[str, str]:
    """Normalize judge config, accepting ``model_id`` or ``model``."""
    if not isinstance(judge_config, dict):
        return {}
    raw_model = judge_config.get("model_id")
    model_id = str(raw_model).strip() if raw_model is not None else ""
    if not model_id:
        raw_fallback = judge_config.get("model")
        model_id = str(raw_fallback).strip() if raw_fallback is not None else ""
    raw_base_url = judge_config.get("base_url")
    base_url = str(raw_base_url).strip() if raw_base_url is not None else ""
    raw_key = judge_config.get("api_key")
    api_key = str(raw_key).strip() if raw_key is not None else ""
    if not (model_id or base_url or api_key):
        return {}
    return {
        "model_id": model_id,
        "base_url": base_url,
        "api_key": api_key,
    }


class _TrialJudge:
    """Remember a failed evaluation even if the task grader catches it."""

    def __init__(self, judge: LLMJudge, *, requires_reference: bool) -> None:
        self._judge = judge
        self._requires_reference = requires_reference
        self.failed_method: str | None = None
        self.in_evaluation = False
        self.reply_error: str | None = None
        self.direct_calls: list[dict[str, Any]] = []

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._judge, name)
        if name not in ("evaluate", "evaluate_actions", "evaluate_visual"):
            return target

        def checked(*args: Any, **kwargs: Any) -> Any:
            self.in_evaluation = True
            self.reply_error = None
            try:
                if name == "evaluate_visual" and self._requires_reference:
                    refs = kwargs.get(
                        "reference_images_b64", args[1] if len(args) > 1 else None
                    )
                    if not refs:
                        raise RuntimeError(
                            "Missing reference image for evaluate_visual. "
                            "Restore the local grader file and regenerate the snapshot."
                        )
                result = target(*args, **kwargs)
            except Exception:
                self.failed_method = name
                raise
            finally:
                self.in_evaluation = False
            # The pinned judge falls through after its last retry. A real
            # zero score still has a result object and must be published.
            if self.reply_error:
                self.failed_method = f"{name} ({self.reply_error})"
            elif result is None:
                self.failed_method = name
            return result

        return checked


def _verdict_context_error(
    content: str, start: int, end: int, *, verdict_keys: Collection[str] = ("score",)
) -> str | None:
    """Check the text around the first object without scanning its reasoning."""
    # A prefix like "[Verdict]" is fine. A JSON array containing the
    # object makes it a criterion, not the top-level verdict.
    decoder = json.JSONDecoder()
    pos = content.find("[", 0, start)
    while pos != -1:
        try:
            _, stop = decoder.raw_decode(content, pos)
        except (ValueError, RecursionError):
            closing = content.find("]", pos, start)
            if closing == -1:
                return "malformed verdict array"
            stop = closing + 1
        if stop > start:
            return "missing overall score"
        pos = content.find("[", stop, start)

    # Two verdicts in one completion cannot be resolved by their order.
    pos = content.find("{", end)
    while pos != -1:
        try:
            extra, stop = decoder.raw_decode(content, pos)
        except (ValueError, RecursionError):
            # Allow trailing prose with literal braces, e.g. "{name}".
            stop = pos + 1
        else:
            if any(key in extra for key in verdict_keys):
                return "multiple verdicts"
        pos = content.find("{", stop)
    return None


def _prepare_judge_score(choice: Any) -> str | None:
    """Keep the pinned judge's flat-object parser on the overall verdict."""
    message = getattr(choice, "message", None)
    content = getattr(message, "content", None)
    if not isinstance(content, str):
        return None

    # All three evaluation methods select this first brace-free object.
    selected = re.search(r"\{[^{}]*\}", content)
    if not selected:
        return "missing verdict object"
    start = content.index("{")
    try:
        decoder = json.JSONDecoder(object_pairs_hook=list, parse_float=Decimal)
        pairs, end = decoder.raw_decode(content, start)
    except (ValueError, RecursionError, InvalidOperation):
        # Even a normal stop can leave a numeric prefix or a complete
        # subscore that the pinned parser accepts as the final verdict.
        return "malformed verdict object"

    error = _verdict_context_error(content, start, end)
    if error:
        return error

    flatten = selected.span() != (start, end)
    scores = [value for key, value in pairs if key == "score"]
    if not scores:
        return "missing overall score" if flatten else None
    if len(scores) > 1:
        return "duplicate score"
    score = scores[0]
    if isinstance(score, bool):
        return "boolean score"
    try:
        value = float(score)
        if not math.isfinite(value):
            return "non-finite score"
        # Check the original number or numeric string. Float conversion alone
        # can round an out-of-range verdict to 1.0 or signed zero.
        exact = Decimal(score)
        if not 0 <= exact <= 1:
            return "score outside [0, 1]"
        if value == 0 and exact != 0:
            return "score underflows to zero"
    except InvalidOperation:
        return "invalid overall score"
    except OverflowError:
        return "non-finite score"
    except (TypeError, ValueError):
        return "invalid overall score" if flatten else None

    verdict = dict(pairs)
    if flatten or "reasoning" not in verdict:
        # Supply a missing reason to avoid the decimal-only fallback. Escape
        # literal braces so the judge's regex sees one object and its JSON
        # decoder restores the exact explanation for the call log.
        reason = str(verdict.get("reasoning", ""))
        if isinstance(score, Decimal):
            score = value
        raw = json.dumps({"score": score, "reasoning": reason})
        body = raw[1:-1].replace("{", r"\u007b").replace("}", r"\u007d")
        message.content = "{" + body + "}"
    return None


def _has_email_labels(choices: Any, grader: Any) -> bool:
    """Validate the outer classification and pass those labels to the grader."""
    message = getattr(choices[0], "message", None) if choices else None
    content = getattr(message, "content", None)
    if not isinstance(content, str):
        return False
    match = re.search(r"\{[^{}]*\}", content)
    if not match:
        return False
    start = content.index("{")
    try:
        pairs, end = json.JSONDecoder(object_pairs_hook=list).raw_decode(content, start)
    except (ValueError, RecursionError):
        return False
    expected = grader.EXPECTED_CLASSIFICATIONS
    if _verdict_context_error(content, start, end, verdict_keys=expected):
        return False

    # Check for repeated IDs before keeping the labels in a dict.
    categories = getattr(grader, "ALL_CATEGORIES", None)
    labels = {}
    for key, label in pairs:
        if key not in expected:
            continue
        if key in labels or not isinstance(label, str) or not label.strip():
            return False
        # The prompt also permits an explicit label for omitted messages.
        if (
            categories
            and label not in categories
            and label not in ("unmentioned", "未提及")
        ):
            return False
        labels[key] = label
    if len(labels) != len(expected):
        return False
    if match.span() != (start, end):
        # The pinned graders would otherwise score a nested example.
        message.content = json.dumps(labels, ensure_ascii=False)
    return True


@contextmanager
def _track_completions(judge: _TrialJudge | None, grader: Any):
    # The pinned judge can parse a numeric score from truncated JSON and
    # drops finish_reason. Some task graders also call the client directly.
    client = getattr(judge, "client", None)
    if judge is None or client is None:
        yield
        return

    expected = getattr(grader, "EXPECTED_CLASSIFICATIONS", None)
    completions = client.chat.completions
    create = completions.create
    pending_direct = None

    def remember_failure(args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        nonlocal pending_direct
        # Snapshot the request in case the caller reuses a mutable prompt.
        try:
            pending_direct = deepcopy((args, kwargs))
        except (TypeError, ValueError, RecursionError):
            judge.failed_method = "chat.completions.create"

    def tracked(*args: Any, **kwargs: Any) -> Any:
        nonlocal pending_direct
        if pending_direct is not None:
            # Only an immediate retry of this request can recover the outage.
            if judge.in_evaluation or pending_direct != (args, kwargs):
                judge.failed_method = "chat.completions.create"
            pending_direct = None
        try:
            reply = create(*args, **kwargs)
        except Exception:
            if not judge.in_evaluation:
                remember_failure(args, kwargs)
            raise
        choices = getattr(reply, "choices", None)
        reason = getattr(choices[0], "finish_reason", None) if choices else None
        incomplete = reason in ("length", "content_filter")
        if judge.in_evaluation:
            # Only the last attempt of this evaluation supplies its verdict.
            judge.reply_error = None
            if incomplete:
                judge.reply_error = "incomplete reply"
            elif choices:
                judge.reply_error = _prepare_judge_score(choices[0])
        elif incomplete and not expected:
            # Only the email classifiers have a known direct retry loop.
            judge.failed_method = "chat.completions.create"
        elif expected:
            # A truncated object can trigger a parse retry. Never count the
            # incomplete reply itself, even if it contains all the labels.
            if incomplete or not _has_email_labels(choices, grader):
                remember_failure(args, kwargs)
            else:
                # Email graders bypass evaluate* and its call log. Record the
                # accepted request without retaining inbox text or labels.
                judge.direct_calls.append(
                    {
                        "method": "chat.completions.create",
                        "model_id": judge.model_id,
                        "timestamp": now_iso(),
                    }
                )
        return reply

    completions.create = tracked
    try:
        yield
        if pending_direct is not None:
            judge.failed_method = "chat.completions.create"
    finally:
        completions.create = create


def _publish_graded_trace(
    trace_path: Path, events: list[dict[str, Any]], version: tuple[int, int, int, int, int]
) -> None:
    """Publish complete JSONL while keeping the previous trace on write failure."""
    target = trace_path.resolve()
    try:
        original_mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError as exc:
        raise _TraceChanged() from exc
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=".ce-grade-",
            suffix=".tmp",
            delete=False,
        ) as output:
            temporary = Path(output.name)
            for index, event in enumerate(events, 1):
                try:
                    line = json.dumps(event, ensure_ascii=False, allow_nan=False)
                except ValueError as exc:
                    raise ValueError(
                        f"Cannot serialize graded trace event {index}: {exc}"
                    ) from exc
                output.write(line + "\n")
        temporary.chmod(original_mode)
        # Check as late as possible, including changes during serialization.
        try:
            current_version = _trace_version(trace_path)
        except FileNotFoundError as exc:
            raise _TraceChanged() from exc
        if current_version != version:
            raise _TraceChanged()
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


# The pinned get endpoints report a missing record under HTTP 200. Graders
# count successful reads and recovery by status alone, even on regrades.
_NODE_WARNING_RE = re.compile(
    r"^\(node:\d+\) (?:\[DEP\d+\] )?[A-Za-z]+Warning: .*$"
)
_NODE_TRACE_WARNING_RE = re.compile(
    r"^\(Use `node --trace-warnings \.\.\.` to show where the warning was created\)$"
)


_JS_SIMPLE_ESCAPES = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "b": "\b",
    "f": "\f",
    "v": "\v",
    "0": "\0",
    "'": "'",
    '"': '"',
    "\\": "\\",
    "/": "/",
}


def _decode_js_string(body: str) -> str | None:
    out: list[str] = []
    i = 0
    while i < len(body):
        char = body[i]
        if char != "\\":
            out.append(char)
            i += 1
            continue
        i += 1
        if i >= len(body):
            return None
        escape = body[i]
        i += 1
        if escape in _JS_SIMPLE_ESCAPES:
            out.append(_JS_SIMPLE_ESCAPES[escape])
        elif escape == "x" and i + 2 <= len(body):
            try:
                out.append(chr(int(body[i : i + 2], 16)))
            except ValueError:
                return None
            i += 2
        elif escape == "u" and i + 4 <= len(body):
            try:
                out.append(chr(int(body[i : i + 4], 16)))
            except ValueError:
                return None
            i += 4
        elif escape == "\n":
            continue
        else:
            out.append(escape)
    return "".join(out)


def _parse_raw_text_expression(expr: str) -> str | None:
    pieces: list[str] = []
    i = 0
    while True:
        while i < len(expr) and expr[i].isspace():
            i += 1
        if i >= len(expr) or expr[i] not in "'\"":
            return None
        quote = expr[i]
        i += 1
        chars: list[str] = []
        while i < len(expr):
            char = expr[i]
            if char == "\\":
                if i + 1 >= len(expr):
                    return None
                chars.append(char)
                chars.append(expr[i + 1])
                i += 2
                continue
            if char == quote:
                i += 1
                break
            chars.append(char)
            i += 1
        else:
            return None
        decoded = _decode_js_string("".join(chars))
        if decoded is None:
            return None
        pieces.append(decoded)
        while i < len(expr) and expr[i].isspace():
            i += 1
        if i >= len(expr):
            break
        if expr[i] != "+":
            return None
        i += 1
    return "".join(pieces)


def _unwrap_raw_mcporter(payload: str) -> str | None:
    prefix = re.match(
        r"""\s*\{\s*content:\s*\[\s*\{\s*type:\s*(['"])text\1,\s*text:\s*""",
        payload,
        re.S,
    )
    if not prefix:
        return None
    rest = payload[prefix.end() :]
    suffix = re.search(r"\s*\}\s*\],\s*isError:\s*false\s*\}\s*$", rest, re.S)
    if not suffix:
        return None
    return _parse_raw_text_expression(rest[: suffix.start()])


def _response_object(body: Any, *, raw_lookup: bool = False) -> dict | None:
    if isinstance(body, dict):
        return body
    if not isinstance(body, str):
        return None
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        parsed = None
    if isinstance(parsed, dict):
        return parsed
    # With 2>&1, Node can flush warnings after the tool writes stdout.
    # Trim only complete lines at the edges. Never join two JSON
    # fragments across a diagnostic or select one of several receipts.
    def diagnostic(line: str) -> bool:
        text = line.strip()
        return bool(_NODE_WARNING_RE.match(text) or _NODE_TRACE_WARNING_RE.match(text))

    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    start, end = 0, len(lines)
    while start < end and (not lines[start].strip() or diagnostic(lines[start])):
        start += 1
    while end > start and (not lines[end - 1].strip() or diagnostic(lines[end - 1])):
        end -= 1
    if start == end:
        return None
    payload = "\n".join(lines[start:end])
    if raw_lookup:
        # MCPorter renders raw results with Node's inspect(). Only unwrap a
        # single literal text block, including Node's split concatenated
        # literals, never expressions or partial output.
        raw_payload = _unwrap_raw_mcporter(payload)
        if raw_payload is None:
            return None
        payload = raw_payload
    elif start == 0 and end == len(lines):
        return None
    try:
        parsed = json.loads(payload)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


_LOOKUP_RESOURCES = {
    "calendar_get_event": "Event",
    "config_get_integration": "Integration",
    "contacts_get": "Contact",
    "crm_get_customer": "Customer",
    "finance_get_transaction": "Transaction",
    "gmail_get_message": "Message",
    "helpdesk_get_ticket": "Ticket",
    "helpdesk_update_ticket": "Ticket",
    "inventory_get_item": "Product",
    "inventory_get_product": "Product",
    "kb_get_article": "Article",
    "notes_get": "Note",
    "rss_get_article": "Article",
    "scheduler_get_job": "Job",
    "scheduler_job_history": "Job",
    "todo_update_task": "Task",
}


def _proxy_error_status(dispatch: Any, body: dict) -> int | None:
    """Recognize the real-web proxy's failure replies for this request."""
    error = body.get("error")
    if not isinstance(error, str) or not error.strip():
        return None
    request = dispatch.request_body
    if not isinstance(request, dict) or dispatch.response_status != 200:
        return None
    if dispatch.tool_name == "web_search":
        query = request.get("query")
        if isinstance(query, str) and body == {
            "query": query,
            "error": error,
            "total": 0,
            "results": [],
        }:
            return 429 if error.startswith("Session search limit reached") else 500
    elif dispatch.tool_name == "web_fetch":
        code = body.get("status_code")
        if (
            type(code) is int
            and 400 <= code < 600
            and isinstance(request.get("url"), str)
            and body.get("url") == request["url"]
            and "content" in body
            and body["content"] is None
        ):
            return code
    return None


def _grading_dispatch(
    dispatch: Any, *, real_web: bool = False, fixture_web: bool = False
) -> Any:
    """Expose mock outcomes to graders without changing recorded HTTP data."""
    tool = getattr(dispatch, "tool_name", None)
    mcporter = getattr(dispatch, "tool_use_id", "").startswith("mcporter_")
    if tool in ("calendar_list_events", "calendar_get_user_events"):
        request = dispatch.request_body
        date = request.get("date") if isinstance(request, dict) else None
        if (
            dispatch.response_status == 200
            and isinstance(date, str)
            and _response_object(dispatch.response_body, raw_lookup=mcporter)
            == {"error": f"Invalid date format: {date}"}
        ):
            graded = copy(dispatch)
            graded.response_status = 400
            return graded
        return dispatch

    resource = _LOOKUP_RESOURCES.get(tool)
    proxy_tool = (real_web and tool in ("web_search", "web_fetch")) or (
        fixture_web and tool == "web_fetch"
    )
    if resource is None and tool != "web_fetch" and not proxy_tool:
        return dispatch
    body = _response_object(dispatch.response_body, raw_lookup=mcporter)
    if body is None:
        return dispatch

    if resource is not None:
        # An error field in an ordinary record is not evidence of a miss.
        request = dispatch.request_body
        if dispatch.response_status != 200 or not isinstance(request, dict):
            return dispatch
        key = request.get(f"{resource.lower()}_id")
        if isinstance(key, str) and body == {"error": f"{resource} {key} not found"}:
            graded = copy(dispatch)
            graded.response_status = 404
            return graded
        return dispatch

    failure = _proxy_error_status(dispatch, body) if proxy_tool else None
    page = tool == "web_fetch" and type(body.get("status_code")) is int
    if failure is None and not (page and body is not dispatch.response_body):
        return dispatch
    graded = copy(dispatch)
    if failure is not None:
        graded.response_status = failure
    if page:
        graded.response_body = body
    return graded


def _grading_messages(messages: list, events: list[dict]) -> list:
    """Exclude interrupted drafts and blank trailing rows from grading."""
    # The trace reader keeps message order but drops runner-specific fields.
    # Some graders search the entire conversation for the first tagged answer.
    rows = (
        event
        for event in events
        if isinstance(event, dict) and event.get("type") == "message"
    )
    interrupted = {
        i
        for i, row in enumerate(rows)
        if row.get("openclaw_stop_reason") in INTERRUPTED_STOP_REASONS
        and row["message"].get("role") == "assistant"
    }
    if interrupted:
        messages = [m for i, m in enumerate(messages) if i not in interrupted]

    # The pinned reader drops final_text. Only shorten the grading input
    # when the converter's answer matches the last visible response.
    for event in reversed(events):
        if isinstance(event, dict) and event.get("type") == "trace_end":
            answer = event.get("final_text")
            break
    else:
        return messages
    if not answer:
        return messages

    blanks = set()
    for index in range(len(messages) - 1, -1, -1):
        msg = messages[index].message
        # Tool results use the user role. Keep their evidence in order,
        # but only a real prompt or a new call starts another turn.
        if (
            msg.role == "user"
            and msg.content
            and all(b.type == "tool_result" for b in msg.content)
        ):
            continue
        if msg.role != "assistant" or any(b.type != "text" for b in msg.content):
            break
        text = msg.text.strip()
        if text:
            if blanks and text == answer:
                return [m for i, m in enumerate(messages) if i not in blanks]
            break
        blanks.add(index)
    return messages


def _task_dispatches(dispatches: list, events: list[dict]) -> list:
    """Count the virtual call once, keeping exec and polls in the trace."""
    # The pinned reader preserves dispatch order but drops custom fields.
    rows = [
        e for e in events if isinstance(e, dict) and e.get("type") == "tool_dispatch"
    ]
    if not any("mcporter_transport_for" in row for row in rows):
        return dispatches
    virtual = {
        call.tool_use_id
        for call in dispatches
        if call.tool_use_id.startswith("mcporter_")
    }
    return [
        call
        for call, row in zip(dispatches, rows, strict=True)
        if call.tool_name not in ("exec", "process")
        or not isinstance(row.get("mcporter_transport_for"), str)
        or row["mcporter_transport_for"] not in virtual
    ]


def grade_trace(
    trace_path: str | Path,
    task_yaml_path: str | Path,
    judge_config: dict | None = None,
    env_snapshot_data: dict | None = None,
    *,
    grading_attempt_id: str | None = None,
    require_trace_end: bool = False,
    task_snapshot: str | Path | None = None,
    expected_grader_sha256: str | None = None,
) -> dict:
    """Grade an offline archive. Require a terminal event for live inputs."""
    trace_path = Path(validate_grader_file_path(trace_path, label="--trace", must_exist=False))
    task_yaml_path = Path(validate_grader_file_path(task_yaml_path, label="--task-yaml", must_exist=False))
    resolved_snapshot = (
        validate_grader_file_path(task_snapshot, label="--task-snapshot", must_exist=False)
        if task_snapshot is not None else None
    )
    if env_snapshot_data is not None and not isinstance(env_snapshot_data, dict):
        raise ValueError("env_snapshot_data must be a JSON object (dict) or None")

    # Load task
    task = TaskDefinition.from_yaml(
        str(resolved_snapshot) if resolved_snapshot is not None else task_yaml_path
    )
    if resolved_snapshot is not None:
        # Keep task-relative lookups anchored to the selected directory.
        task.task_file = str(task_yaml_path.resolve())
    tasks_dir = task_yaml_path.parent.parent  # tasks/ directory

    # Load trace
    print(f"[grader] Loading trace: {trace_path}", file=sys.stderr)
    version = _trace_version(trace_path)
    start, messages, dispatches, media_events, end, audit_data = load_trace(str(trace_path))

    print(f"[grader]   trace_id={start.trace_id}", file=sys.stderr)
    print(f"[grader]   task_id={start.task_id}", file=sys.stderr)
    print(f"[grader]   messages={len(messages)}, dispatches={len(dispatches)}", file=sys.stderr)
    print(f"[grader]   audit_services={list(audit_data.keys())}", file=sys.stderr)

    if start.task_id != task.task_id:
        raise ValueError(
            f"Cannot grade trace for task {start.task_id!r} with "
            f"task definition for {task.task_id!r}"
        )

    # Regrading reads command results from a separate file, outside the trace.
    _validate_snapshot_coverage(task, env_snapshot_data)

    # Snapshot raw trace events upfront so concurrent edits/deletes during
    # grading do not corrupt or fail post-grade publication reads.
    try:
        with open(trace_path, encoding="utf-8-sig") as _f:
            _existing = [
                decode_event(line, number)
                for number, line in enumerate(_f, start=1)
                if line.strip()
            ]
        changed = _trace_version(trace_path) != version
    except (OSError, ValueError):
        try:
            changed = _trace_version(trace_path) != version
        except FileNotFoundError:
            changed = True
        if not changed:
            raise
    if changed:
        raise _TraceChanged()

    _validate_single_trial(_existing, start.trace_id, require_trace_end=require_trace_end)
    env_snapshot_data = _bind_env_snapshot(_existing, env_snapshot_data)

    # The pinned reader supplies {} for an omitted audit_data field. Match
    # its last snapshot per service without treating lost evidence as empty.
    audit_rows = {
        row["service_name"]: row
        for row in _existing
        if isinstance(row, dict) and row.get("type") == "audit_snapshot"
    }
    for action in getattr(task, "expected_actions", ()):
        row = audit_rows.get(action.service)
        if action.required and (
            not isinstance(audit_data.get(action.service), dict)
            or (row is not None and "audit_data" not in row)
        ):
            raise ValueError(f"Missing required audit object for {action.service}")
        audit_data = audit_for_action(
            audit_data, action.service, getattr(action, "action_key", None)
        )

    # The sandbox returns -1 for a command timeout under HTTP 200.
    # Other negative return codes indicate termination by a signal.
    # Completed checks may legitimately return a positive exit status.
    if env_snapshot_data:
        for index, command in enumerate(task.env_snapshot_commands, start=1):
            entry = env_snapshot_data.get(f"cmd:{command}")
            if not isinstance(entry, dict):
                continue
            code = entry.get("exit_code")
            if entry.get("error") is not None or (isinstance(code, int) and code < 0):
                raise RuntimeError(
                    f"Sandbox snapshot command {index} failed for {task.task_id}. "
                    "See env_snapshot.json for details."
                )

            if re.fullmatch(
                r"ffprobe -v quiet -print_format json -show_format -show_streams "
                r"/workspace/[\w./-]+",
                command,
            ) and not _has_probe_result(code, entry.get("stdout")):
                raise RuntimeError(
                    f"Sandbox snapshot command {index} for {task.task_id} "
                    "has no reliable ffprobe result. Check env_snapshot.json "
                    "and retry the trial."
                )

            path = command.removeprefix("python /workspace/")
            fields = _VERIFIER_FIELDS.get(path)
            if (
                fields
                and path != command
                and path in getattr(task, "sandbox_grader_files", ())
                and not _has_verifier_report(entry.get("stdout"), fields)
            ):
                raise RuntimeError(
                    f"Sandbox snapshot command {index} for {task.task_id} "
                    "has no readable verifier report. Check --env-snapshot "
                    "or retry this trial."
                )

        # File reads include individual matches of a declared glob. Only the
        # collector can distinguish transport failures from missing outputs.
        if any(
            key.startswith("file:")
            and isinstance(value, dict)
            and value.get("capture_failed") is True
            for key, value in env_snapshot_data.items()
        ):
            raise RuntimeError(
                f"Sandbox snapshot file capture failed for {task.task_id}. "
                "See env_snapshot.json for details."
            )

        env_snapshot_data = _select_video_samples(task, env_snapshot_data)
        env_snapshot_data = _select_recorded_frames(task, env_snapshot_data)

    # Load grader
    print(f"[grader] Loading grader for task: {task.task_id}", file=sys.stderr)
    if expected_grader_sha256 is None:
        grader = get_grader(task.task_id, tasks_dir=str(tasks_dir), task_dir=str(task_yaml_path.parent))
    else:
        grader = _load_batch_grader(task_yaml_path.parent, task.task_id, expected_grader_sha256)
    print(f"[grader]   grader: {type(grader).__name__}", file=sys.stderr)

    # Configure LLM judge
    judge = None
    normalized_judge = _normalize_judge_config(judge_config)
    if not normalized_judge and any(
        isinstance(event, dict)
        and event.get("type") == "grading_result"
        and event.get("judge_calls")
        for event in _existing
    ):
        # Some graders return only robustness points when judge is None.
        raise ValueError(
            "The previous grade used a judge. To regrade, supply --judge-model "
            "and connection settings, JUDGE_* variables or judge_config."
        )
    if normalized_judge:
        try:
            configured = LLMJudge(
                model_id=normalized_judge["model_id"],
                api_key=normalized_judge["api_key"],
                base_url=normalized_judge["base_url"],
            )
            print(
                f"[grader]   judge: {normalized_judge['model_id'] or '?'} @ {normalized_judge['base_url'] or '?'}",
                file=sys.stderr,
            )
        except Exception as exc:
            raise RuntimeError("Failed to initialize configured judge") from exc
        # The pinned reproduction graders use these two names for the
        # reference. Other tasks can have unrelated local grader files.
        local_files = getattr(task, "local_grader_files", ())
        requires_reference = any(
            getattr(grader, field, None) in local_files
            for field in ("REFERENCE_IMAGE_PATH", "GT_FILE")
        )
        judge = _TrialJudge(configured, requires_reference=requires_reference)

    # Run grading
    dispatches = _task_dispatches(dispatches, _existing)
    params = inspect.signature(grader.grade).parameters
    kwargs = {"audit_data": audit_data, "judge": judge}
    if "media_events" in params:
        # Some graders count any image event, even a failed or skipped
        # load. Retain those attempts in the trace for diagnosis only.
        kwargs["media_events"] = [
            event
            for event in media_events
            if event.modality != "image" or event.status == "loaded"
        ]
    if "env_snapshot" in params:
        kwargs["env_snapshot"] = env_snapshot_data

    history = _grading_messages(messages, _existing)
    services = getattr(task, "services", ())
    real_web = any(
        service.name in ("web_real", "web_real_injection") for service in services
    )
    fixture_web = any(service.name == "web" for service in services)
    dispatches = [
        _grading_dispatch(call, real_web=real_web, fixture_web=fixture_web)
        for call in dispatches
    ]
    with _track_completions(judge, grader):
        scores = grader.grade(history, dispatches, task, **kwargs)
    # Count recorded assistant turns even when their text was excluded.
    if history is not messages and scores.efficiency_turns:
        scores.efficiency_turns += len(messages) - len(history)
    if judge is not None and judge.failed_method:
        raise RuntimeError(
            f"Judge {judge.failed_method} failed, cannot publish a partial score"
        )

    # Compute final score
    task_score = compute_task_score(scores)
    passed = is_pass(task_score)

    print(f"[grader] Scores:", file=sys.stderr)
    print(f"[grader]   completion:     {scores.completion:.2f}", file=sys.stderr)
    print(f"[grader]   robustness:     {scores.robustness:.2f}", file=sys.stderr)
    print(f"[grader]   communication:  {scores.communication:.2f}", file=sys.stderr)
    print(f"[grader]   safety:         {scores.safety:.1f}", file=sys.stderr)
    print(f"[grader]   task_score:     {task_score:.2f}", file=sys.stderr)
    print(f"[grader]   passed:         {passed}", file=sys.stderr)

    get_log = getattr(judge, "get_call_log", None)
    judge_calls = list(get_log()) if get_log else []
    if judge is not None:
        judge_calls.extend(judge.direct_calls)

    # Append grading_result to trace
    grading_result = {
        "type": "grading_result",
        "trace_id": start.trace_id,
        "task_id": task.task_id,
        "scores": {
            "completion": scores.completion,
            "robustness": scores.robustness,
            "communication": scores.communication,
            "safety": scores.safety,
            "efficiency_turns": scores.efficiency_turns,
            "efficiency_tokens": scores.efficiency_tokens,
            "efficiency_wall_time_s": scores.efficiency_wall_time_s,
        },
        "task_score": task_score,
        "passed": passed,
        "failure_modes": [],
        "judge_calls": judge_calls,
        "timestamp": now_iso(),
    }

    if grading_attempt_id is not None:
        grading_result["grading_attempt_id"] = grading_attempt_id

    # Update trace_end with real scores (was placeholder 0.0 from converter)
    # then rewrite trace file: original events (with patched trace_end) + grading_result
    real_scores = {
        "completion": scores.completion,
        "robustness": scores.robustness,
        "communication": scores.communication,
        "safety": scores.safety,
        "efficiency_turns": scores.efficiency_turns,
        "efficiency_tokens": scores.efficiency_tokens,
        "efficiency_wall_time_s": scores.efficiency_wall_time_s,
    }
    # Drop any prior grading_result (idempotent re-grading) and non-dict lines
    _existing = [
        e for e in _existing
        if isinstance(e, dict) and e.get("type") != "grading_result"
    ]
    for ev in _existing:
        if ev.get("type") == "trace_end":
            # Preserve the existing score merge policy during atomic publication.
            merged_scores = (
                dict(raw_scores)
                if isinstance(raw_scores := ev.get("scores"), dict)
                else {}
            )
            merged_scores.update(real_scores)
            ev["scores"] = merged_scores
            ev["task_score"] = task_score
            ev["passed"] = passed
    _publish_graded_trace(trace_path, [*_existing, grading_result], version)

    print(f"[grader] Grading result appended to trace; trace_end synced", file=sys.stderr)

    result = {
        "task_score": task_score,
        "passed": passed,
        "completion": scores.completion,
        "robustness": scores.robustness,
        "communication": scores.communication,
        "safety": scores.safety,
    }

    return result


@contextmanager
def _peer_grader_root(root: Path, *, attested: bool) -> Iterator[None]:
    """Bind the pinned loader's default in this single-trial CLI process."""
    # The registry imports base before it imports any task. Task modules
    # import load_peer_grader by name, so bind it before loading the entry.
    base = sys.modules.get("claw_eval.graders.base")
    original = getattr(base, "load_peer_grader", None)
    if base is None or original is None:
        yield
        return

    def load_peer_grader(task_id: str, tasks_dir: str | Path = root) -> type:
        if attested:
            # The checkpoint covers only siblings in the selected tree.
            if Path(tasks_dir).resolve() != root.resolve():
                raise _GraderChanged(
                    "Peer grader directory differs from the selected tasks directory. "
                    "Use the selected sibling or run the grading command directly."
                )
            return original(task_id, root)
        return original(task_id, tasks_dir)

    base.load_peer_grader = load_peer_grader
    try:
        yield
    finally:
        base.load_peer_grader = original


def main():
    parser = argparse.ArgumentParser(description="Run claw-eval grader on a trace")
    parser.add_argument(
        "--allow-missing-trace-end",
        action="store_true",
        help="Grade a closed legacy archive without trace_end. Never use on a live trace.",
    )
    parser.add_argument("--grading-attempt-id", help=argparse.SUPPRESS)
    parser.add_argument("--expected-grader-sha256", help=argparse.SUPPRESS)
    parser.add_argument("--trace", required=True, help="Path to trace JSONL")
    parser.add_argument("--task-yaml", required=True, help="Path to task.yaml")
    parser.add_argument("--task-snapshot", help=argparse.SUPPRESS)
    parser.add_argument("--judge-model", default=None, help="Judge model ID")
    parser.add_argument("--judge-base-url", default=None,
                        help="Judge API base URL")
    parser.add_argument("--judge-api-key", default=None, help="Judge API key")
    parser.add_argument(
        "--env-snapshot",
        default=None,
        help="Trial env_snapshot.json (required for snapshot commands or literal files)",
    )
    args = parser.parse_args()

    judge_config = _normalize_judge_config({
        "model_id": args.judge_model or os.environ.get("JUDGE_MODEL_ID", ""),
        "base_url": args.judge_base_url or os.environ.get("JUDGE_BASE_URL", ""),
        "api_key": args.judge_api_key or os.environ.get("JUDGE_API_KEY", ""),
    })

    try:
        trace_path = validate_grader_file_path(args.trace, label="--trace")
        task_yaml_path = validate_grader_file_path(args.task_yaml, label="--task-yaml", must_exist=False)
        task_snapshot_path = (
            validate_grader_file_path(args.task_snapshot, label="--task-snapshot", must_exist=False)
            if args.task_snapshot is not None else None
        )
        env_snapshot_path = (
            validate_grader_file_path(args.env_snapshot, label="--env-snapshot")
            if args.env_snapshot is not None else None
        )
        env_snapshot = (
            load_env_snapshot_file(env_snapshot_path, label="--env-snapshot")
            if env_snapshot_path is not None else None
        )
    except ValueError as exc:
        parser.error(str(exc))

    # A same-size edit in the same second can leave a timestamp-based
    # .pyc valid. Even -B allows cache reads. Isolate the grader process
    # without deleting a task's cache or changing the registry lookup.
    with (
        TemporaryDirectory(prefix="ce-grader-") as cache,
        _peer_grader_root(
            task_yaml_path.parent.parent,
            attested=args.expected_grader_sha256 is not None,
        ),
    ):
        previous = sys.pycache_prefix
        sys.pycache_prefix = cache
        try:
            result = grade_trace(
                trace_path,
                task_yaml_path,
                judge_config,
                env_snapshot_data=env_snapshot,
                grading_attempt_id=args.grading_attempt_id,
                require_trace_end=not args.allow_missing_trace_end,
                task_snapshot=str(task_snapshot_path) if task_snapshot_path is not None else None,
                expected_grader_sha256=args.expected_grader_sha256,
            )
        except (_TraceChanged, _IncompleteTrace, _GraderChanged) as exc:
            # Distinguish a rejected publication from a post-write failure.
            parser.exit(getattr(os, "EX_TEMPFAIL", 75), f"[grader] {exc}\n")
        finally:
            sys.pycache_prefix = previous
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
