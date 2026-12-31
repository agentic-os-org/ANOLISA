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

"""Evaluation service – runner and report generation."""

from __future__ import annotations

import errno
import glob
import hashlib
import inspect
import json
import logging
import os
import stat
import sys
import tarfile
import tempfile
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from io import BytesIO, StringIO
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import ValidationError
from rich.console import Console
from rich.table import Table
from rich.text import Text

from swe_runner.common.dataset_json import (
    JSONInputError,
    decode_input_json,
    iter_dataset_json,
    iter_json_entries,
    unique_fields,
)
from swe_runner.common.dataset_registry import _has_available_home, get_dataset_name, resolve_dataset_source
from swe_runner.common.dataset_splits import discovered_split_files
from swe_runner.common.models import EvaluationConfig
from swe_runner.common.path_validation import has_control_chars, resolve_directory_path, resolve_file_path
from swe_runner.evaluation.models import EvalReport

logger = logging.getLogger(__name__)


@contextmanager
def _pushd(path: Path) -> Iterator[None]:
    previous_cwd = Path.cwd()
    path.mkdir(parents=True, exist_ok=True)
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous_cwd)


# ---------------------------------------------------------------------------
# Prediction loading
# ---------------------------------------------------------------------------


class PredictionInputError(ValueError):
    """Predictions, a local dataset or saved evaluation data cannot be verified."""


def _load_normalized_predictions(preds_path: Path | str) -> dict[str, dict[str, Any]]:
    """Load predictions and return the instance_id-keyed entries worth evaluating.

    swebench's own parser accepts both an instance_id-keyed mapping and a
    list of prediction records, and it validates every entry before the
    instance_ids filter applies — so the wrapper must hand the harness the
    same data it counted, or an entry the wrapper skipped (a null
    prediction, an empty patch) still crashes the harness that just
    reported a successful skip. Normalize the shapes, diagnose every
    skipped entry once, and evaluate the survivors; the caller writes the
    result out and keeps the user's file untouched.
    """
    preds_path = resolve_file_path(preds_path, label="preds_path")
    if not preds_path.exists():
        raise FileNotFoundError(f"Predictions file not found: {preds_path}")

    nesting_error = PredictionInputError(f"Could not read predictions from {preds_path}: JSON nesting is too deep.")
    with preds_path.open(encoding="utf-8-sig") as stream:
        if preds_path.suffix == ".jsonl":
            # A retry log can be much larger than its usable predictions.
            records = _jsonl_records(stream, nesting_error)
            rows = (_record_row(pred, f"JSONL line {number}") for number, pred in records)
            return _normalize_predictions((row for row in rows if row is not None), jsonl=True)
        chunks = iter(lambda: stream.read(64 * 1024), "")
        return _normalize_predictions(_json_prediction_rows(chunks, nesting_error))


def _jsonl_records(stream: Iterator[str], nesting_error: PredictionInputError) -> Iterator[tuple[int, object]]:
    for number, line in enumerate(stream, 1):
        if not line.strip():
            continue
        try:
            record = decode_input_json(line.removesuffix("\n"), nesting_error, unique_fields)
        except PredictionInputError:
            raise
        except json.JSONDecodeError as exc:
            # The decoder only sees one line and caches its location in the message.
            exc.lineno = number
            exc.args = (f"{exc.msg}: JSONL line {number} column {exc.colno}",)
            raise
        except ValueError as exc:
            raise ValueError(f"JSONL line {number}: {exc}") from exc
        yield number, record


def _json_prediction_rows(chunks: Iterator[str], nesting_error: PredictionInputError) -> Iterator[tuple[str, object, str]]:
    entries = iter_json_entries(chunks, nesting_error, unique_fields)
    for number, (key, pred) in enumerate(entries, 1):
        if key is None:
            row = _record_row(pred, f"array item {number}")
            if row is not None:
                yield row
        elif not key.strip():
            logger.warning("EVAL_SKIP_PREDICTION_MISSING_ID")
        else:
            yield key, pred, ""


def _record_row(pred: object, location: str) -> tuple[str, object, str] | None:
    if not isinstance(pred, dict):
        logger.warning("EVAL_SKIP_MALFORMED_PREDICTION type=%s", type(pred).__name__)
        return None
    iid = pred.get("instance_id")
    if not isinstance(iid, str) or not iid.strip():
        logger.warning("EVAL_SKIP_PREDICTION_MISSING_ID keys=%s", sorted(pred))
        return None
    return iid, pred, location


def _normalize_predictions(
    rows: Iterator[tuple[str, object, str]], *, jsonl: bool = False
) -> dict[str, dict[str, Any]]:
    normalized: dict[str, dict[str, Any]] = {}
    first_location: dict[str, str] = {}
    identity_error: str | None = None
    patch_error: str | None = None
    for iid, pred, location in rows:
        if not isinstance(pred, dict):
            logger.warning("EVAL_SKIP_EMPTY_PATCH instance=%s", iid)
            continue
        patch = pred.get("model_patch")
        if patch is not None and not isinstance(patch, str):
            where = f" at {location}" if location else ""
            message = f"Expected a string or null model_patch for {iid!r}{where}"
            if jsonl:
                raise ValueError(message)
            # Whole-document JSON must still reject syntax errors in the tail.
            patch_error = patch_error or message
            continue
        if not patch or not patch.strip():
            logger.warning("EVAL_SKIP_EMPTY_PATCH instance=%s", iid)
            continue

        # A later malformed patch still takes precedence over an ID error.
        # Keep only the first diagnostic and never overwrite a usable row.
        if identity_error is not None:
            continue
        if pred.get("instance_id") != iid:
            identity_error = f"Expected a matching non-empty instance_id for prediction {iid!r}"
        elif iid in normalized:
            identity_error = f"Duplicate prediction for instance_id {iid!r} ({first_location[iid]} and {location})"
        else:
            normalized[iid] = pred
            if location:
                first_location[iid] = location

    if patch_error is not None:
        raise ValueError(patch_error)
    if identity_error is not None:
        raise ValueError(identity_error)
    return normalized


def _verify_grading_inputs(predictions: dict[str, dict[str, Any]]) -> None:
    """Check text used for grading files and the shared model summary."""
    first_id = next(iter(predictions))
    first_model = predictions[first_id].get("model_name_or_path")
    for iid, prediction in predictions.items():
        model = prediction.get("model_name_or_path")
        if not isinstance(model, str) or not model.strip():
            raise PredictionInputError(f"Expected a nonblank model_name_or_path for {iid!r}.")
        # JSON escapes can decode to lone surrogates even in an ASCII input.
        for field in ("instance_id", "model_name_or_path", "model_patch"):
            try:
                prediction[field].encode("utf-8")
            except UnicodeEncodeError as exc:
                raise PredictionInputError(f"Cannot encode {field} for {iid!r} as UTF-8.") from exc
        if model != first_model:
            raise PredictionInputError(
                f"Predictions {first_id!r} and {iid!r} have different model_name_or_path values. "
                "Evaluate each model separately."
            )


def _verify_dataset_destinations(report: Path, files: list[Path]) -> None:
    """Protect the files SWE-bench reopens, including the members of a directory split."""
    for destination in (report, report.parent / "predictions.normalized.json"):
        try:
            info = destination.stat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise PredictionInputError(f"Cannot check {destination.name}. Use a different --output directory.") from exc
        try:
            shared = any(os.path.samestat(info, path.stat()) for path in files)
        except OSError as exc:
            raise PredictionInputError(f"Cannot compare the local dataset with {destination.name}.") from exc
        if shared:
            if destination == report:
                raise PredictionInputError(
                    "The report would overwrite an evaluation input. Use a different --run-id or --output directory."
                )
            raise PredictionInputError(
                f"The dataset shares {destination.name}. Use a different --output directory."
            )


def _verify_report_destination(report: Path, predictions: Path) -> None:
    """Check the summary SWE-bench opens for writing after grading."""
    remedy = "Use a different --run-id or --output directory."
    # The latest copy may not exist yet, even on a case-insensitive filesystem.
    if report.name.casefold() == "predictions.normalized.json":
        raise PredictionInputError(f"The report would replace predictions.normalized.json. {remedy}")
    error = f"Cannot verify the report destination. {remedy}"
    try:
        info = report.lstat()
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        raise PredictionInputError(error) from exc
    # Do not follow a symlink to a file that has yet to be published.
    if not stat.S_ISREG(info.st_mode):
        raise PredictionInputError(f"The report destination must be a regular file. {remedy}")
    if info.st_nlink != 1:
        raise PredictionInputError(
            f"The report destination must not be a hard link to another file. {remedy}"
        )
    try:
        if os.path.samestat(info, predictions.stat()):
            raise PredictionInputError(f"The report would overwrite an evaluation input. {remedy}")
    except OSError as exc:
        raise PredictionInputError(error) from exc


def _read_saved_json(path: Path, error: str, *, harness_input: bool = False) -> Any:
    """Apply the same duplicate-field and decoder checks to saved runs and verdicts."""
    try:
        # SWE-bench reopens resume files with read_text() and passes the
        # resulting string to json.loads(), which rejects a leading BOM.
        text = path.read_text(encoding="utf-8" if harness_input else "utf-8-sig")
    except (OSError, ValueError) as exc:
        raise PredictionInputError(error) from exc
    if harness_input and text.startswith("\ufeff"):
        raise PredictionInputError(f"{error} SWE-bench requires UTF-8 without a BOM.")
    try:
        return json.loads(text, object_pairs_hook=_unique_evaluation_fields)
    except (ValueError, RecursionError) as exc:
        raise PredictionInputError(error) from exc


def _check_report_owner(report: Path, model: str, run_id: str, *, reserve: bool) -> None:
    """Keep the original pair because the harness filename loses both slash and dot boundaries."""
    owners = report.parent / ".report-owners"
    record = owners / report.name
    identity = json.JSONEncoder().encode([model, run_id]).encode("ascii")
    remedy = "Use a different --run-id or --output directory."
    error = f"Cannot verify the owner of report {report.name}. {remedy}"
    try:
        if reserve:
            owners.mkdir(parents=True, exist_ok=True)
        elif not os.path.lexists(record):
            return
        if not stat.S_ISDIR(owners.lstat().st_mode):
            raise PredictionInputError(error)
        if reserve:
            try:
                with record.open("xb") as stream:
                    stream.write(identity)
                return
            except FileExistsError:
                pass  # Check the winning reservation, including concurrent first runs.
        info = record.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise PredictionInputError(error)
        if info.st_size != len(identity) or record.read_bytes() != identity:
            raise PredictionInputError(f"The report {report.name} is reserved for another model or run. {remedy}")
    except OSError as exc:
        raise PredictionInputError(error) from exc


def _verify_run_dataset(output_dir: Path, run_id: str, dataset_name: str, split: str) -> None:
    """Check the run-wide grading source before SWE-bench overwrites its metadata."""
    from swebench.harness.constants import RUN_EVALUATION_LOG_DIR

    # SWE-bench 5 records this once per run, not per model or instance.
    # Older harnesses may have reports but no run.json or LOG_RUN_METADATA.
    path = output_dir / RUN_EVALUATION_LOG_DIR / run_id / "run.json"
    error = f"Cannot verify run.json for run {run_id}. Use a fresh --run-id."
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PredictionInputError(error) from exc
    # SWE-bench rewrites run.json in place, even on a matching resume.
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PredictionInputError(error)
    saved = _read_saved_json(path, error, harness_input=True)
    if not isinstance(saved, dict):
        raise PredictionInputError(error)
    # A task repository overrides the dataset in the harness. This wrapper
    # only evaluates datasets, so it cannot resume a task-repository run.
    if saved.get("dataset") != dataset_name or saved.get("split") != split or saved.get("task_repo") is not None:
        raise PredictionInputError(
            f"The grading source in run.json for run {run_id} does not match --subset and --split. "
            "Use a fresh --run-id."
        )


def _local_instance_ids(source: Path, *, update: Callable[[bytes], None] | None = None) -> Iterator[object]:
    """Stream dataset rows, optionally hashing the exact bytes of text inputs."""
    try:
        if source.suffix == ".parquet":
            from pyarrow.parquet import ParquetFile  # type: ignore[import-untyped]

            with source.open("rb") as stream:
                parquet = ParquetFile(stream)
                for batch in parquet.iter_batches(columns=["instance_id"], use_threads=False):
                    yield from batch.column("instance_id").to_pylist()
            return

        for row in iter_dataset_json(source, update=update):
            yield row["instance_id"]
    except JSONInputError as exc:
        raise PredictionInputError(f"{exc} Use a fresh --run-id if the file changed.") from exc.__cause__ or exc
    except json.JSONDecodeError as exc:
        raise PredictionInputError(
            "Cannot parse the local dataset. Use UTF-8 without a BOM and one JSON object per JSONL line. "
            "Remove blank lines and escape line separators inside strings."
        ) from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise PredictionInputError(
            "Cannot read instance IDs from the local dataset. Check the file and use a fresh --run-id if it changed."
        ) from exc


def _directory_split(source: Path, name: str) -> tuple[Iterable[object], list[Path]]:
    """Read the selected split as SWE-bench does, ignoring unrelated cache files."""
    from datasets import load_dataset, load_from_disk
    from datasets.exceptions import DatasetsError

    try:
        saved = source / name
        files = []
        if (saved / "dataset_info.json").is_file():
            split = load_from_disk(str(saved), keep_in_memory=False)
            files = [saved / "state.json", saved / "dataset_info.json"]
        else:
            # Let Datasets resolve split patterns and metadata just as the
            # harness does. Only the chosen split's Arrow files affect reuse.
            split = load_dataset(str(source), split=name, keep_in_memory=False)
        if not split.cache_files:
            raise ValueError("No backing shards")
        files.extend(Path(item["filename"]) for item in split.cache_files)
        ids = split.select_columns(["instance_id"])
        return (iid for batch in ids.iter(batch_size=1024) for iid in batch["instance_id"]), files
    except (AttributeError, KeyError, TypeError, ValueError, OSError, IndexError, DatasetsError) as exc:
        raise PredictionInputError("Cannot verify the local dataset split. Check --subset and --split.") from exc


def _check_selected_ids(ids: Iterable[object], selected: set[str]) -> None:
    """SWE-bench keys each worker's output and resume check by instance ID."""
    seen: set[str] = set()
    for row, iid in enumerate(ids, start=1):
        # SWE-bench builds a set of all IDs before filtering the dataset.
        if not isinstance(iid, str):
            try:
                hash(iid)
            except TypeError as exc:
                raise PredictionInputError(
                    f"Invalid instance_id in local dataset row {row}. Use a string for the instance ID."
                ) from exc
            continue
        if iid not in selected:
            continue
        if iid in seen:
            raise PredictionInputError(
                f"Duplicate instance_id {iid!r} in the local dataset. Keep one row per selected instance."
            )
        seen.add(iid)
    # The harness checks coverage only after writing run metadata. Catch
    # missing rows before binding a fresh run ID to an unusable dataset.
    missing = selected - seen
    if missing:
        raise PredictionInputError(
            f"Missing instance_id {min(missing)!r} in the local dataset. Check the predictions and --subset."
        )


def _check_local_dataset(report: Path, run_id: str, dataset_name: str, split: str, selected: set[str]) -> None:
    """Bind new file-backed runs to the bytes used for grading, not just a filename."""
    from swebench.harness.constants import RUN_EVALUATION_LOG_DIR

    logs = report.parent / RUN_EVALUATION_LOG_DIR
    run = logs / run_id
    record = run / "local-dataset.sha256"
    source = Path(dataset_name)
    # SWE-bench prefers <split>.parquet over other directory layouts.
    # Verify that file while keeping the directory as the run.json identity.
    directory = source.is_absolute() and source.is_dir()
    from_directory = directory
    if directory:
        parquet = source / f"{split}.parquet"
        if parquet.is_file():
            source = parquet
            directory = False
    local = source.is_absolute() and source.suffix in {".json", ".jsonl", ".parquet"}
    error = f"Cannot verify the local dataset for run {run_id}. Use a fresh --run-id."
    try:
        # Never backfill an old run with today's data. Check for an empty run
        # before looking for the record so a concurrent creator is not ignored.
        file_backed = directory or (local and source.is_file())
        files = [source]
        text_digest = None
        if directory:
            ids, files = _directory_split(source, split)
            _check_selected_ids(ids, selected)
            # Protect the original inputs as well as the cache, but keep the
            # existing digest based on the Arrow files in their load order.
            if not (source / split / "dataset_info.json").is_file() and (
                report.exists() or (report.parent / "predictions.normalized.json").exists()
            ):
                try:
                    inputs = discovered_split_files(source, split)
                except ValueError as exc:
                    raise PredictionInputError(str(exc)) from exc
                _verify_dataset_destinations(report, inputs)
        elif file_backed and source.suffix in {".json", ".jsonl"}:
            text_digest = hashlib.sha256()
            _check_selected_ids(_local_instance_ids(source, update=text_digest.update), selected)
        elif file_backed:
            _check_selected_ids(_local_instance_ids(source), selected)
        if from_directory:
            _verify_dataset_destinations(report, files)
        initialize = file_backed and (not run.exists() or not any(run.iterdir()))
        if not initialize:
            try:
                info = record.lstat()
            except FileNotFoundError:
                return  # Keep the existing checks for runs without a digest.
            if not file_backed or not stat.S_ISREG(info.st_mode) or info.st_size != 64:
                raise PredictionInputError(error)

        if not run.resolve().is_relative_to(logs.resolve()):
            raise PredictionInputError(error)
        # Combine fixed-size digests in load order. Retain the original
        # single-file digest so existing runs can still resume.
        if text_digest is not None:
            identity = text_digest.digest()
        else:
            parts = []
            for path in files:
                with path.open("rb") as stream:
                    parts.append(hashlib.file_digest(stream, "sha256").digest())
            identity = parts[0] if len(parts) == 1 else hashlib.sha256(b"".join(parts)).digest()
        digest = identity.hex().encode("ascii")
        if initialize:
            run.mkdir(parents=True, exist_ok=True)
            try:
                with record.open("xb") as saved:
                    saved.write(digest)
                return
            except FileExistsError:
                # A concurrent evaluator won the race. Never replace its record.
                if not stat.S_ISREG(record.lstat().st_mode):
                    raise PredictionInputError(error) from None
        if record.read_bytes() != digest:
            raise PredictionInputError(f"The local dataset has changed for run {run_id}. Use a fresh --run-id.")
    except OSError as exc:
        raise PredictionInputError(error) from exc


def _unique_evaluation_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject ambiguous grading sources and verdicts before JSON drops an earlier value."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field in saved evaluation data")
    return fields


def _verify_retry_outputs(directory: Path) -> None:
    """Do not write through a link to another evaluation's saved evidence."""
    from swebench.harness.constants import LOG_INSTANCE, LOG_TEST_OUTPUT

    # The harness opens these files in place. A hard-linked copy with
    # report.json removed can otherwise change the patch behind a pass.
    for name in ("patch.diff", LOG_INSTANCE, "eval.sh", LOG_TEST_OUTPUT):
        path = directory / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise PredictionInputError(f"Cannot check {path}. Use a fresh --run-id.") from exc
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PredictionInputError(
                f"Retry needs a separate regular file for {name} in {directory.name}. Use a fresh --run-id."
            )


def _verify_saved_resolution(verdict: dict[str, Any], error: str) -> None:
    """The harness summary trusts resolved without rechecking the saved test results."""
    if not verdict["resolved"]:
        return
    # Older reports can omit the evidence. Check only what was recorded.
    for field, expected in (("patch_is_None", False), ("patch_exists", True), ("patch_successfully_applied", True)):
        if field in verdict and verdict[field] is not expected:
            raise PredictionInputError(f"{error} A resolved instance requires {field}={str(expected).lower()}.")

    tests = verdict.get("tests_status", {})
    if not isinstance(tests, dict):
        raise PredictionInputError(f"{error} Expected an object for tests_status.")
    # SWE-bench uses just these two groups to determine full resolution.
    for group in ("FAIL_TO_PASS", "PASS_TO_PASS"):
        if group in tests and (not isinstance(tests[group], dict) or tests[group].get("failure") != []):
            raise PredictionInputError(f"{error} A resolved instance requires an empty {group} failure list.")


def _case_insensitive_logs(output: Path, run_id: str, model: str) -> bool:
    """Probe the nearest existing log parent without creating a run or model."""
    from swebench.harness.constants import RUN_EVALUATION_LOG_DIR

    directory = output / RUN_EVALUATION_LOG_DIR / run_id / model.replace("/", "__")
    try:
        while directory != output:
            try:
                directory.stat()
            except FileNotFoundError:
                directory = directory.parent
            else:
                break
        if not directory.resolve().is_relative_to(output):
            raise PredictionInputError("Cannot check instance names outside the evaluation output.")
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".swe-case-") as probe:
            name = Path(probe.name)
            try:
                return name.samefile(name.with_name(name.name.upper()))
            except FileNotFoundError:
                return False
    except OSError as exc:
        raise PredictionInputError(f"Cannot check case sensitivity of SWE-bench logs: {exc}") from exc


def _verify_completed_patches(output_dir: Path, run_id: str, predictions: dict[str, dict[str, Any]]) -> None:
    """Verify both the verdict and the patch before SWE-bench skips an instance."""
    from swebench.harness.constants import LOG_REPORT, RUN_EVALUATION_LOG_DIR

    logs = output_dir / RUN_EVALUATION_LOG_DIR
    for prediction in predictions.values():
        model = prediction.get("model_name_or_path")
        instance = prediction.get("instance_id")
        if not isinstance(model, str) or not isinstance(instance, str):
            # Leave malformed harness metadata to the prediction loader.
            continue
        directory = logs / run_id / model.replace("/", "__") / instance
        message = f"Cannot verify the completed patch for {instance} in run {run_id}. Use a fresh --run-id."
        try:
            report_path = directory / LOG_REPORT
            report_info = report_path.lstat()
        except FileNotFoundError:
            _verify_retry_outputs(directory)
            continue
        except OSError as exc:
            raise PredictionInputError(message) from exc

        # SWE-bench skips the instance based on the report's existence.
        # Require the verdict the harness will later read from that file.
        report_error = f"Cannot verify {LOG_REPORT} for {instance} in run {run_id}. Use a fresh --run-id."
        try:
            if not stat.S_ISREG(report_info.st_mode) or not directory.resolve().is_relative_to(logs.resolve()):
                raise PredictionInputError(report_error)
        except (OSError, ValueError) as exc:
            raise PredictionInputError(report_error) from exc
        report = _read_saved_json(report_path, report_error, harness_input=True)
        verdict = report.get(instance) if isinstance(report, dict) else None
        if not isinstance(verdict, dict) or not isinstance(verdict.get("resolved"), bool):
            raise PredictionInputError(report_error)
        _verify_saved_resolution(verdict, report_error)

        patch = directory / "patch.diff"
        try:
            info = patch.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise PredictionInputError(message)
            # Text mode would silently equate LF and CRLF patches.
            expected = prediction["model_patch"].encode("utf-8")
            if info.st_size != len(expected) or patch.read_bytes() != expected:
                raise PredictionInputError(
                    f"The patch for {instance} differs from the one graded in run {run_id}. Use a fresh --run-id."
                )
        except OSError as exc:
            raise PredictionInputError(message) from exc


def _verified_snapshot_exists(snapshot: Path, digest: str) -> bool:
    """Keep a conflicting snapshot for inspection instead of grading or replacing it."""
    message = f"Cannot verify prediction snapshot {snapshot}. Use a fresh --output directory."
    try:
        if not stat.S_ISREG(snapshot.lstat().st_mode):
            raise PredictionInputError(message)
        # An edited snapshot can still contain a valid patch for the same ID.
        with snapshot.open("rb") as saved:
            if hashlib.file_digest(saved, "sha256").hexdigest() != digest:
                raise PredictionInputError(message)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise PredictionInputError(f"{message} {exc}") from exc
    return True


def _encode_normalized_predictions(predictions: dict[str, dict[str, Any]], preds_path: Path) -> bytes:
    """Indented output can exceed the encoder's recursion limit even if decoding succeeded."""
    try:
        text = json.dumps(predictions, indent=2, allow_nan=False)
    except ValueError as exc:
        raise PredictionInputError(
            f"Prediction numbers must be finite in {preds_path}: {exc}"
        ) from exc
    except RecursionError as exc:
        raise PredictionInputError(
            f"Could not encode normalized predictions from {preds_path}: JSON nesting is too deep."
        ) from exc
    return text.encode("utf-8")


def _save_normalized_predictions(output_dir: Path, payload: bytes) -> Path:
    """Keep the harness input stable while other runs publish their predictions."""
    snapshots = output_dir / "prediction-inputs"
    snapshots.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(payload).hexdigest()
    snapshot = snapshots / f"{digest}.json"
    # Stage on the same filesystem. Readers of either name must only see a
    # complete JSON document. The public latest copy can be edited independently.
    with tempfile.TemporaryDirectory(dir=snapshots) as staging:
        pending = Path(staging) / "predictions.json"
        if not _verified_snapshot_exists(snapshot, digest):
            pending.write_bytes(payload)
            pending.replace(snapshot)
        pending.write_bytes(payload)
        pending.replace(output_dir / "predictions.normalized.json")
    return snapshot


# ---------------------------------------------------------------------------
# Evaluation runner
# ---------------------------------------------------------------------------


_MISSING_ATTR: object = object()


def _normalize_tar_owner(tar_info: tarfile.TarInfo) -> tarfile.TarInfo:
    tar_info.uid = 0
    tar_info.gid = 0
    tar_info.uname = "root"
    tar_info.gname = "root"
    return tar_info


def _normalize_container_destination(dst: os.PathLike[str] | str) -> PurePosixPath:
    """Validate and normalize an absolute POSIX destination path inside a container."""
    raw = os.fspath(dst)
    if not isinstance(raw, str):
        raise ValueError("Destination path must be a string path")
    if has_control_chars(raw):
        raise ValueError(f"Destination path must not contain control characters: {raw!r}")
    if not raw.strip():
        raise ValueError(f"Destination path must not be empty: {raw!r}")
    if not raw.startswith("/"):
        raise ValueError(f"Destination path must be an absolute POSIX path: {raw!r}")

    raw_segments = raw.split("/")
    if any(segment in {".", ".."} for segment in raw_segments):
        raise ValueError(f"Destination path must not contain '.' or '..' components: {raw!r}")

    segments = [segment for segment in raw_segments if segment]
    if not segments:
        raise ValueError(f"Destination path must not be the root directory: {raw!r}")
    if raw.endswith("/"):
        raise ValueError(f"Destination path must name a file or directory, not end with '/': {raw!r}")

    target = PurePosixPath("/", *segments)
    if not target.name or target == PurePosixPath("/"):
        raise ValueError(f"Destination path must not be the root directory: {raw!r}")
    return target


def _resolve_container_source(src: os.PathLike[str] | str) -> Path:
    """Validate a local source path before archiving it for container copy."""
    raw = os.fspath(src)
    if not isinstance(raw, str):
        raise ValueError("Source path must be a string path")
    if has_control_chars(raw):
        raise ValueError(f"Source path must not contain control characters: {raw!r}")
    if not raw.strip():
        raise ValueError(f"Source path must not be empty: {raw!r}")
    source = Path(raw)
    if not source.exists():
        raise FileNotFoundError(f"Source path does not exist: {source}")
    return source


def _extract_exec_result(result: Any) -> tuple[int | None, Any]:
    """Extract a concrete integer exit code and output from docker-py exec_run results."""
    if hasattr(result, "exit_code"):
        exit_code = result.exit_code
        output = getattr(result, "output", None)
    elif isinstance(result, tuple) and len(result) == 2:
        exit_code, output = result
    else:
        return None, None
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        return None, None
    return exit_code, output


def _format_exec_output(output: Any) -> str:
    """Decode docker-py exec_run output without failing on invalid UTF-8 or mocks."""
    if output is None:
        return ""
    if isinstance(output, (bytes, bytearray, memoryview)):
        return bytes(output).decode("utf-8", errors="replace").strip()
    if isinstance(output, str):
        return output.strip()
    if isinstance(output, tuple):
        parts = [_format_exec_output(item) for item in output]
        return "\n".join(part for part in parts if part)
    return ""


def _copy_to_container_normalized_owner(
    container: Any,
    src: os.PathLike[str] | str,
    dst: os.PathLike[str] | str,
) -> None:
    """Copy files into Docker without preserving host UID/GID.

    Rootless Docker can only chown files to mapped IDs. The SWE-bench harness
    archives patches with the host user's UID/GID, which fails on rootless
    daemons when those IDs are not mapped inside the container.
    """
    target = _normalize_container_destination(dst)
    source = _resolve_container_source(src)
    parent = str(target.parent)

    with BytesIO() as archive:
        with tarfile.open(fileobj=archive, mode="w") as tar:
            tar.add(source, arcname=target.name, filter=_normalize_tar_owner)
        archive_bytes = archive.getvalue()

    exec_result = container.exec_run(["mkdir", "-p", "--", parent])
    exit_code, exec_output = _extract_exec_result(exec_result)
    if exit_code is not None and exit_code != 0:
        detail = _format_exec_output(exec_output)
        message = f"Failed to create container directory {parent!r} (exit code {exit_code})"
        if detail:
            message = f"{message}: {detail}"
        raise RuntimeError(message)

    put_result = container.put_archive(parent, archive_bytes)
    if put_result is False:
        raise RuntimeError(f"Failed to copy {source} to container path {str(target)!r}")


class _SwebenchCopyPatchRestore:
    """Restore handle for ``_install_swebench_rootless_copy_patch``."""

    def __init__(self, saved: list[tuple[Any, str, Any]]) -> None:
        self._saved = saved

    def restore(self) -> None:
        for module, attr, original in reversed(self._saved):
            if original is _MISSING_ATTR:
                if hasattr(module, attr):
                    delattr(module, attr)
            else:
                setattr(module, attr, original)


def _install_swebench_rootless_copy_patch() -> _SwebenchCopyPatchRestore:
    import swebench.harness.docker_utils as docker_utils
    import swebench.harness.run_evaluation as run_evaluation_module

    targets: tuple[Any, ...] = (docker_utils, run_evaluation_module)
    saved: list[tuple[Any, str, Any]] = []
    try:
        for module in targets:
            original = getattr(module, "copy_to_container", _MISSING_ATTR)
            module.copy_to_container = _copy_to_container_normalized_owner
            saved.append((module, "copy_to_container", original))
    except BaseException:
        _SwebenchCopyPatchRestore(saved).restore()
        raise
    return _SwebenchCopyPatchRestore(saved)


@contextmanager
def _patched_swebench_rootless_copy() -> Iterator[None]:
    """Temporarily patch SWE-bench's container copy helper and restore on exit."""
    restore_handle = _install_swebench_rootless_copy_patch()
    try:
        yield
    finally:
        if isinstance(restore_handle, _SwebenchCopyPatchRestore):
            restore_handle.restore()


def _rootless_context_selected(docker_config: Path | str | None) -> bool:
    if docker_config is not None:
        config_path = resolve_file_path(docker_config, label="docker_config")
    elif context := os.environ.get("DOCKER_CONTEXT"):
        return context == "rootless"
    elif config_dir := os.environ.get("DOCKER_CONFIG"):
        # Resolve relative directories from the caller's working directory.
        # A missing config there must not revive ~/.docker's context.
        if has_control_chars(config_dir):
            return False
        config_path = Path(config_dir) / "config.json"
    else:
        if not _has_available_home("~"):
            return False
        home = Path.home()
        if has_control_chars(str(home)):
            return False
        config_path = home / ".docker" / "config.json"

    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    return isinstance(config, dict) and config.get("currentContext") == "rootless"


def _ensure_docker_host_for_rootless_context(
    docker_config: Path | str | None = None,
    rootless_socket: Path | str | None = None,
) -> None:
    if os.environ.get("DOCKER_HOST"):
        return

    try:
        if rootless_socket is not None:
            resolved_socket = resolve_file_path(rootless_socket, label="rootless_socket")
        elif hasattr(os, "getuid"):
            resolved_socket = Path(f"/run/user/{os.getuid()}/docker.sock")
        else:
            return
        if not _rootless_context_selected(docker_config) or not resolved_socket.exists():
            return
    except (OSError, RuntimeError, ValueError):
        # The optional client config can be missing, unreadable or malformed.
        return

    os.environ["DOCKER_HOST"] = f"unix://{resolved_socket}"
    logger.info("EVAL_DOCKER_HOST_ROOTLESS docker_host=%s", os.environ["DOCKER_HOST"])


@contextmanager
def _evaluation_docker_context() -> Iterator[None]:
    """Keep the caller's Docker selection while the harness changes directories."""
    saved = {key: os.environ.get(key) for key in ("DOCKER_CONFIG", "DOCKER_CONTEXT", "DOCKER_HOST")}
    try:
        config_dir = saved["DOCKER_CONFIG"]
        if config_dir and not has_control_chars(config_dir):
            directory = Path(config_dir).absolute()
            os.environ["DOCKER_CONFIG"] = str(directory)
            # docker-py can fall back to ~/.docker when the selected directory
            # has no config.json. The CLI uses the default context in that case.
            if (
                not saved["DOCKER_CONTEXT"]
                and not saved["DOCKER_HOST"]
                and not os.path.exists(directory / "config.json")
            ):
                os.environ["DOCKER_CONTEXT"] = "default"
        _ensure_docker_host_for_rootless_context()
        yield
    finally:
        for key, previous in saved.items():
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous


@contextmanager
def _reserve_evaluation(output_dir: Path, run_id: str) -> Iterator[None]:
    """Keep another evaluator from changing this run after the resume checks."""
    # run.json and the dataset digest are shared across models and instances.
    # Keep the lock outside the run: an empty log directory has special meaning
    # to _check_local_dataset. Never unlink a lock another process may have open.
    locks = output_dir / ".evaluation-locks"
    try:
        locks.mkdir(parents=True, exist_ok=True)
        lock = (locks / run_id).open("a+b")
    except OSError as exc:
        raise PredictionInputError(f"Cannot open evaluation lock for run {run_id}: {exc}") from exc

    with lock:
        try:
            if sys.platform == "win32":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise PredictionInputError(
                    f"Evaluation run {run_id} is already active in {output_dir}. "
                    "Wait for it to finish or use a different --run-id."
                ) from exc
            raise PredictionInputError(f"Cannot lock evaluation run {run_id}: {exc}") from exc
        yield


def _harness_dataset_path(source: str) -> Path:
    """Mirror load_swebench_dataset's local lookup without rewriting run.json."""
    name = source.lower()
    if name in {"swe-bench", "swebench", "swe_bench"}:
        return Path(get_dataset_name("full"))
    if name in {"swe-bench-lite", "swebench-lite", "swe_bench_lite", "swe-bench_lite", "lite"}:
        return Path(get_dataset_name("lite"))
    return Path(source)


_PROCESS_EVALUATION_LOCK = threading.Lock()


@contextmanager
def evaluation_process(run_id: str) -> Iterator[None]:
    """Exclude other evaluations while relative paths and logging depend on the process cwd."""
    if not _PROCESS_EVALUATION_LOCK.acquire(blocking=False):
        raise PredictionInputError(
            f"Cannot start evaluation {run_id!r}: another evaluation is already active in this process. "
            "Wait for it to finish or run evaluations in separate processes."
        )
    try:
        yield
    finally:
        _PROCESS_EVALUATION_LOCK.release()


def run_evaluation(
    preds_path: Path | str,
    output_dir: Path | str,
    *,
    subset: str = "lite",
    split: str = "test",
    workers: int = 4,
    timeout: int = 1800,
    run_id: str = "eval",
    cache_level: str = "env",
    namespace: str | None = "swebench",
) -> None:
    with evaluation_process(run_id):
        _run_evaluation(
            preds_path,
            output_dir,
            subset=subset,
            split=split,
            workers=workers,
            timeout=timeout,
            run_id=run_id,
            cache_level=cache_level,
            namespace=namespace,
        )


def _run_evaluation(
    preds_path: Path | str,
    output_dir: Path | str,
    *,
    subset: str = "lite",
    split: str = "test",
    workers: int = 4,
    timeout: int = 1800,
    run_id: str = "eval",
    cache_level: str = "env",
    namespace: str | None = "swebench",
) -> None:
    # Validate options and predictions before importing the harness or probing
    # Docker. The same normalized predictions must be passed after validation.
    try:
        config = EvaluationConfig.model_validate(
            {
                "subset": subset,
                "split": split,
                "workers": workers,
                "timeout": timeout,
                "run_id": run_id,
                "cache_level": cache_level,
                "namespace": namespace,
            }
        )
    except ValidationError as exc:
        first = exc.errors(include_url=False)[0]
        field = str(first["loc"][-1]) if first.get("loc") else ""
        msg = str(first.get("msg", exc))
        raise ValueError(f"Invalid evaluation {field}: {msg}" if field else msg) from exc

    preds_path = resolve_file_path(preds_path, label="preds_path")
    output_dir = resolve_directory_path(output_dir, label="output_dir").resolve()

    try:
        predictions = _load_normalized_predictions(preds_path)
    except PredictionInputError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PredictionInputError(f"Could not read predictions from {preds_path}: {exc}") from exc
    except ValueError as exc:
        raise PredictionInputError(f"Invalid predictions in {preds_path}: {exc}") from exc
    if not predictions:
        raise PredictionInputError(f"No usable model_patch in {preds_path}. Generate predictions before evaluating.")
    _verify_grading_inputs(predictions)
    instance_ids = list(predictions)
    # Even serial workers reuse a report if the log volume folds case.
    owners: dict[str, str] = {}
    case_pair = None
    for instance_id in instance_ids:
        owner = owners.setdefault(instance_id.lower(), instance_id)
        if owner != instance_id:
            case_pair = (owner, instance_id)
            break
    if case_pair and config.workers > 1:
        raise PredictionInputError(
            f"Instances {case_pair[0]!r} and {case_pair[1]!r} share a SWE-bench container name. "
            "Use --workers 1 on a case-sensitive volume or evaluate them with separate run IDs."
        )

    # Share dataset resolution with run/dataset.py and anchor local paths
    # before the harness switches into output_dir.
    source = resolve_dataset_source(subset, anchor_local=True)
    # Explicit local sources are absolute by now. The harness looks for
    # local splits again after _pushd, before consulting the Hub.
    directory = _harness_dataset_path(source)
    if not directory.is_absolute() and (output_dir / directory).is_dir():
        raise PredictionInputError(
            f"A local directory under the evaluation output shadows Hub dataset {str(directory)!r}. "
            "Use a different --output or pass the local path explicitly with --subset."
        )
    # The harness also passes <directory>/<split>.parquet to a glob reader.
    # Escaping the directory itself would break its literal existence check.
    # Pin just these ambiguous splits to the single-file path below.
    if directory.is_absolute() and directory.is_dir():
        parquet = directory / f"{split}.parquet"
        if glob.escape(str(parquet)) != str(parquet) and parquet.is_file():
            source = str(parquet)
    # SWE-bench 4 writes in the working directory, 5 in report_dir. Both use this name.
    model = next(iter(predictions.values()))["model_name_or_path"]
    report = output_dir / f"{model.replace('/', '__')}.{run_id}.json"
    _verify_report_destination(report, preds_path)
    dataset = Path(source)
    if dataset.is_absolute() and dataset.is_file():
        _verify_dataset_destinations(report, [dataset])
    # Reject collisions before binding a local dataset, but only reserve a
    # new name after validating the dataset and any completed patches.
    _check_report_owner(report, model, run_id, reserve=False)
    # SWE-bench passes Parquet paths to Datasets as glob patterns and records
    # that argument in run.json. Hash the literal file, not the pattern.
    dataset_name = glob.escape(source) if source.endswith(".parquet") else source

    # SWE-bench checks for completed reports again during dispatch. Hold the
    # run through its final report so those checks see the patch we verified.
    with _reserve_evaluation(output_dir, run_id):
        if case_pair and _case_insensitive_logs(output_dir, run_id, model):
            raise PredictionInputError(
                f"Instances {case_pair[0]!r} and {case_pair[1]!r} share a SWE-bench report.json on this "
                "filesystem. Evaluate them with separate run IDs or use a case-sensitive volume."
            )
        _verify_run_dataset(output_dir, run_id, dataset_name, split)
        _verify_completed_patches(output_dir, run_id, predictions)
        # Encode before binding the run to a dataset. Only the bytes are needed
        # while reading the dataset, which may itself be a large JSON array.
        payload = _encode_normalized_predictions(predictions, preds_path)
        del predictions
        _check_local_dataset(report, run_id, source, split, set(instance_ids))
        _check_report_owner(report, model, run_id, reserve=True)

        from swebench import run_evaluation as swebench_run_evaluation

        with _patched_swebench_rootless_copy():
            normalized_path = _save_normalized_predictions(output_dir, payload)
            del payload
            logger.info("EVAL_PREDICTIONS_SNAPSHOT run_id=%s path=%s", run_id, normalized_path)
            _dispatch_evaluation(
                swebench_run_evaluation, config, output_dir, dataset_name, instance_ids, normalized_path
            )


class EvaluationError(RuntimeError):
    """SWE-bench could not grade any of the submitted patches."""


def _dispatch_evaluation(
    swebench_run_evaluation: Callable[..., Any],
    config: EvaluationConfig,
    output_dir: Path,
    dataset_name: str,
    instance_ids: list[str],
    normalized_path: Path,
) -> None:
    # swebench's entry point is not a stable API: 5.x dropped cache_level,
    # force_rebuild, clean and namespace, and passing any of them raises TypeError
    # before a single instance is evaluated. Filter against the installed signature
    # instead of pinning, and log what was dropped so a silently ignored knob shows
    # up in the run log rather than as an unexplained result difference.
    candidate_kwargs = {
        "dataset_name": dataset_name,
        "split": config.split,
        "instance_ids": instance_ids,
        "predictions_path": str(normalized_path),
        "max_workers": config.workers,
        "run_id": config.run_id,
        "timeout": config.timeout,
        "cache_level": config.cache_level,
        "force_rebuild": False,
        "clean": False,
        "open_file_limit": 4096,
        "namespace": config.namespace,
        "rewrite_reports": False,
        "modal": False,
        "report_dir": str(output_dir),
    }
    accepted = inspect.signature(swebench_run_evaluation).parameters
    if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in accepted.values()):
        dropped = sorted(set(candidate_kwargs) - set(accepted))
        if dropped:
            logger.warning(
                "EVAL_SWEBENCH_ARGS_DROPPED unsupported_by_installed_swebench=%s",
                ",".join(dropped),
            )
        missing = sorted(
            name
            for name, p in accepted.items()
            if p.default is inspect.Parameter.empty and name not in candidate_kwargs
        )
        if missing:
            raise RuntimeError(
                f"installed swebench requires arguments this runner does not supply: {', '.join(missing)}"
            )
        candidate_kwargs = {k: v for k, v in candidate_kwargs.items() if k in accepted}

    with _evaluation_docker_context(), _pushd(output_dir):
        report = swebench_run_evaluation(**candidate_kwargs)
        # SWE-bench 4 returns a relative path. Check it before restoring
        # the caller's directory. Never infer a filename from a previous run.
        if isinstance(report, Path):
            _check_evaluation_outcome(report.absolute(), instance_ids)


def _check_evaluation_outcome(report: Path, instance_ids: list[str]) -> None:
    """Distinguish an ungraded batch from a valid zero-resolution score."""
    data = _read_saved_json(report, f"Cannot read SWE-bench report {report}.")
    if not isinstance(data, dict):
        return
    expected = set(instance_ids)
    outcomes = ("resolved_ids", "unresolved_ids", "error_ids")
    seen: set[str] = set()
    for field in ("submitted_ids", *outcomes):
        if field not in data:
            continue
        # Older error-only reports can include failures outside this selection.
        if field == "error_ids" and not any(key in data for key in ("submitted_ids", "resolved_ids", "unresolved_ids")):
            continue
        values = data[field]
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            raise EvaluationError(f"SWE-bench report has an invalid {field} field. Check {report}.")
        ids = set(values)
        if len(ids) != len(values) or not ids <= expected:
            raise EvaluationError(f"SWE-bench report {field} has duplicate or out-of-batch IDs. Check {report}.")
        counter = field.removesuffix("_ids") + "_instances"
        if counter in data and (type(data[counter]) is not int or data[counter] != len(ids)):
            raise EvaluationError(f"SWE-bench report {counter} disagrees with {field}. Check {report}.")
        if field == "submitted_ids":
            if ids != expected:
                raise EvaluationError(f"SWE-bench report submitted_ids do not match this batch. Check {report}.")
            continue
        if seen.intersection(ids):
            raise EvaluationError(f"SWE-bench report {field} repeats an ID from another outcome. Check {report}.")
        seen.update(ids)
    if "submitted_ids" in data and all(field in data for field in outcomes) and seen != expected:
        raise EvaluationError(f"SWE-bench report is missing an outcome for a submitted patch. Check {report}.")
    if data.get("resolved_ids") or data.get("unresolved_ids"):
        return
    errors = data.get("error_ids")
    if not isinstance(errors, list) or not errors or not all(isinstance(case, str) for case in errors):
        return
    if set(errors) == expected:
        raise EvaluationError(
            f"SWE-bench returned no verdicts for this batch ({len(instance_ids)} submitted). Check {report}."
        )


# ---------------------------------------------------------------------------
# Report generation
# ---------------------------------------------------------------------------


def generate_report_text(report: EvalReport) -> str:
    table = Table(title="SWE-bench Evaluation Results")
    table.add_column("Instance ID", style="cyan")
    table.add_column("Patch Applied", justify="center")
    table.add_column("Resolution Status", justify="center")

    status_styles = {"RESOLVED_FULL": "green", "RESOLVED_PARTIAL": "yellow", "RESOLVED_NO": "red"}
    for result in report.instance_results:
        patch_str = "Yes" if result.patch_applied else "No"
        status = result.resolution_status
        table.add_row(Text(result.instance_id), patch_str, Text(status, style=status_styles.get(status, "")))

    buf = StringIO()
    console = Console(file=buf, force_terminal=True)
    console.print(table)
    console.print()
    console.print(f"Total: {report.total_instances}")
    console.print(f"Resolved (Full): {report.resolved_full}")
    console.print(f"Resolved (Partial): {report.resolved_partial}")
    console.print(f"Failed: {report.resolved_no}")
    console.print(f"Resolution Rate: {report.resolution_rate:.1%}")
    return buf.getvalue()


def save_report_json(report: EvalReport, output_dir: Path | str) -> Path:
    output_dir = resolve_directory_path(output_dir, label="output_dir")
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "eval_report.json"
    # A short write must not destroy the previous evaluation.
    with tempfile.TemporaryDirectory(dir=output_dir) as staging:
        pending = Path(staging) / report_path.name
        pending.write_text(report.model_dump_json(indent=2), encoding="utf-8")
        if report_path.is_file():
            pending.chmod(stat.S_IMODE(report_path.stat().st_mode))
        pending.replace(report_path)
    return report_path
