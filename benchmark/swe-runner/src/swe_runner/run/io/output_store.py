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

"""Persistent output storage for runner results."""

from __future__ import annotations

import json as _json
import logging
import math
import os
import stat
import tempfile
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import suppress
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, TextIO

from swe_runner.common.models import InstanceResult, Prediction, SWEInstance
from swe_runner.common.path_validation import resolve_directory_path, resolve_file_path
from swe_runner.run.io.input_manifest import dataset_row_digest, selected_manifest_paths
from swe_runner.run.io.instance_result_summary import build_instance_result_summary
from swe_runner.run.io.run_metadata import RunMetadataSnapshot, merge_run_metadata
from swe_runner.run.prompting.prompt_resources import validate_instance_id

logger = logging.getLogger(__name__)

_PREDICTIONS_FILE = "preds.json"
_RESULTS_DIR = "results"
_RUN_METADATA_FILE = "run_metadata.json"
_predictions_lock = threading.Lock()
_run_metadata_lock = threading.Lock()


class _DuplicateJSONField(_json.JSONDecodeError):
    """A saved JSON object repeats a field, so its meaning depends on key order."""

    def __init__(self, message: str) -> None:
        super().__init__(message, "", 0)


def _unique_json_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key, value in pairs:
        if key in fields:
            raise _DuplicateJSONField(f"duplicate field {key!r} in saved JSON")
        fields[key] = value
    return fields


class _StrictJSON:
    """``json`` facade that rejects duplicate object fields when loading saved artifacts."""

    JSONDecodeError = _json.JSONDecodeError

    @staticmethod
    def loads(text: str | bytes | bytearray, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("object_pairs_hook", _unique_json_fields)
        return _json.loads(text, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(_json, name)


json = _StrictJSON()


class RunResumeError(ValueError):
    """Saved run artifacts cannot be safely reused for this batch."""


def _check_agent(saved: object, requested: str, path: Path) -> None:
    if isinstance(saved, str) and saved.strip() and saved != requested:
        raise RunResumeError(
            f"{path.name} records agent {saved!r}, but this run uses {requested!r}. "
            "Use a separate --output directory for each agent."
        )


def _read_predictions(source: TextIO, *, identities_only: bool = False) -> Any:
    """Decode one prediction at a time, retaining full rows only for updates."""
    duplicates = False

    def checked_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal duplicates
        fields = dict(pairs)
        if len(fields) != len(pairs):
            duplicates = True
        return fields

    nonfinite = lossy = False

    def checked_number(raw: str) -> float:
        nonlocal nonfinite, lossy
        number = float(raw)
        if not math.isfinite(number):
            nonfinite = True
        else:
            # Compare the decimal value json.dump would emit. Decimal(number)
            # would reject ordinary round trips such as 0.1.
            try:
                if Decimal(raw) != Decimal(repr(number)):
                    lossy = True
            except InvalidOperation:
                # Exponents outside Decimal's range can still decode to float zero.
                lossy = True
        return number

    decoder = json.JSONDecoder(
        object_pairs_hook=checked_fields, parse_float=checked_number, parse_constant=checked_number
    )
    chunk_size = 64 * 1024
    buffer = ""
    pos = 0

    def peek() -> str:
        """Look past JSON whitespace, including across chunk boundaries."""
        nonlocal buffer, pos
        while True:
            while pos < len(buffer) and buffer[pos] in " \t\r\n":
                pos += 1
            if pos < len(buffer):
                return buffer[pos]
            buffer, pos = source.read(chunk_size), 0
            if not buffer:
                return ""

    def decode() -> tuple[Any, int]:
        nonlocal nonfinite, lossy
        # A partial mantissa may still acquire an exponent on the next read.
        nonfinite = lossy = False
        try:
            return decoder.raw_decode(buffer, pos)
        except json.JSONDecodeError:
            raise  # A partial token may need another chunk.
        except (ValueError, RecursionError) as exc:
            # A conversion limit says nothing about whether the file was
            # truncated. Never recover by replacing a complete prediction map.
            raise RunResumeError(
                f"{_PREDICTIONS_FILE} exceeds a JSON decoder limit. "
                "Check large integers and nesting or use a new --output directory."
            ) from exc

    def value() -> Any:
        nonlocal buffer, pos
        peek()
        while True:
            try:
                item, end = decode()
            except json.JSONDecodeError:
                pass  # A key, escape or nested value may span chunks.
            else:
                # A number at the edge can still acquire a fraction or exponent.
                if end < len(buffer) and buffer[end] in " \t\r\n:,}]":
                    pos = end
                    break
            # Grow geometrically for a single large patch rather than decoding
            # it from the beginning after every fixed-size read.
            more = source.read(max(chunk_size, len(buffer) - pos))
            if not more:
                item, pos = decode()
                break
            buffer, pos = buffer[pos:] + more, 0
        return item

    def check_numbers(nonfinite: bool, lossy: bool) -> None:
        if nonfinite:
            raise RunResumeError(
                f"{_PREDICTIONS_FILE} contains a non-finite number. Restore it or use a new --output directory."
            )
        if lossy:
            raise RunResumeError(
                f"{_PREDICTIONS_FILE} would lose numeric precision on update. "
                "Check saved decimal values or use a new --output directory."
            )

    def retain(row: Any) -> Any:
        if not identities_only:
            return row
        if not isinstance(row, dict):
            return None
        # Keep a missing ID distinct from an explicitly invalid one. The
        # latter must still fail the map key or array identity check below.
        return {
            key: row[key] if isinstance(row[key], str) else None
            for key in ("instance_id", "model_name_or_path")
            if key in row
        }

    opening = peek()
    result: Any
    if opening == "[":
        pos += 1
        result = []
        # Arrays used to be decoded as a single value. A truncated array
        # must still follow recovery before we report any numeric errors.
        any_nonfinite = any_lossy = False
        if peek() != "]":
            while True:
                result.append(retain(value()))
                any_nonfinite |= nonfinite
                any_lossy |= lossy
                if peek() != ",":
                    break
                pos += 1
        if peek() != "]":
            raise ValueError("Expected end of predictions array")
        pos += 1
        check_numbers(any_nonfinite, any_lossy)
    elif opening == "{":
        pos += 1
        result = {}
        if peek() != "}":
            while True:
                if peek() != '"':
                    raise ValueError("Expected a prediction key")
                key = value()
                if peek() != ":":
                    raise ValueError("Expected ':' after prediction key")
                pos += 1
                # The outer map is streamed, outside the decoder's object hook.
                if key in result:
                    duplicates = True
                result[key] = retain(value())
                check_numbers(nonfinite, lossy)
                if peek() != ",":
                    break
                pos += 1
        if peek() != "}":
            raise ValueError("Expected end of predictions object")
        pos += 1
    else:
        result = value()
        check_numbers(nonfinite, lossy)
    if peek():
        raise ValueError("Trailing data after predictions")
    # Finish parsing first so truncated files still follow the recovery path.
    if duplicates and isinstance(result, (dict, list)):
        raise RunResumeError(f"{_PREDICTIONS_FILE} has duplicate keys. Restore it or use a new --output directory.")
    # Evaluation also accepts a list of prediction records. Never recover
    # from that shape by discarding every other case on the next write.
    if isinstance(result, list) and any(isinstance(row, dict) for row in result):
        indexed = {}
        for number, row in enumerate(result, 1):
            iid = row.get("instance_id") if isinstance(row, dict) else None
            if not isinstance(iid, str) or not iid.strip():
                raise RunResumeError(
                    f"{_PREDICTIONS_FILE} item {number} needs an instance_id. Restore it or use a new --output directory."
                )
            if iid in indexed:
                raise RunResumeError(
                    f"{_PREDICTIONS_FILE} has duplicate instance_id {iid!r}. Restore it or use a new --output directory."
                )
            indexed[iid] = row
        return indexed
    if isinstance(result, dict):
        for key, row in result.items():
            if isinstance(row, dict) and "instance_id" in row and row["instance_id"] != key:
                raise RunResumeError(
                    f"{_PREDICTIONS_FILE} has a conflicting instance_id for {key!r}. "
                    "Restore it or use a new --output directory."
                )
    return result


def _write_json_atomic(path: Path, payload: Any, *, stream: bool = False) -> None:
    """Replace *path* with *payload* without leaving a truncated or temp file behind."""
    serialized = None if stream else json.dumps(payload, indent=2, allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    previous_mode: int | None = None
    with suppress(OSError):
        previous_mode = stat.S_IMODE(path.stat().st_mode)
    fd, raw_tmp = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    fd_closed = False
    try:
        tmp_path = Path(raw_tmp)
        os.close(fd)
        fd_closed = True
        if serialized is None:
            with tmp_path.open("w", encoding="utf-8") as output:
                json.dump(payload, output, indent=2, allow_nan=False)
        else:
            tmp_path.write_text(serialized, encoding="utf-8")
        if previous_mode is not None:
            os.chmod(tmp_path, previous_mode)
        os.replace(tmp_path, path)
    except BaseException:
        if not fd_closed:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            os.unlink(raw_tmp)
        raise


class ResultScanError(OSError):
    """The resume scan could not establish which instances already ran."""


def _manifest_paths(root: Path) -> Iterator[Path]:
    # A glob can hide an unreadable directory. After an interrupted batch,
    # a manifest may be the only record of the previous agent or dataset.
    try:
        entries = os.scandir(root)
    except FileNotFoundError:
        return  # A first run has no manifests yet.
    with entries:
        for entry in entries:
            if entry.is_dir():
                yield Path(entry.path) / "input_manifest.json"


def _result_files(root: Path, check_result_path: Callable[[Path], None] | None = None) -> Iterator[Path]:
    """Do not let a failed directory listing turn a saved case into a new one."""
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            try:
                entries = os.scandir(directory)
            except FileNotFoundError:
                if directory == root:
                    return  # First run, before the results directory exists.
                raise
            with entries:
                for entry in entries:
                    path = Path(entry.path)
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                    elif path.match("*.json"):
                        if check_result_path is not None:
                            check_result_path(path)
                        yield path
                    elif check_result_path is not None and path.suffix.lower() == ".json":
                        # The writer's .json path can name an existing .JSON file on a case-insensitive volume.
                        check_result_path(path.with_suffix(".json"))
        except OSError as exc:
            raise ResultScanError(f"Cannot scan saved results in {directory}: {exc}") from exc


class RunOutputStore:
    """Filesystem-backed store for one run output directory."""

    def __init__(self, output_dir: Path | str, *, check_result_path: Callable[[Path], None] | None = None) -> None:
        resolved = resolve_directory_path(output_dir, label="output_dir")
        self.output_dir = resolved
        self.predictions_path = resolved / _PREDICTIONS_FILE
        self.results_dir = resolved / _RESULTS_DIR
        self.run_metadata_path = resolved / _RUN_METADATA_FILE
        self._check_result_path = check_result_path

    def write_prediction(self, prediction: Prediction) -> None:
        """Write or replace one SWE-bench prediction in ``preds.json``."""
        self.output_dir.mkdir(parents=True, exist_ok=True)
        logger.info(
            "OUTPUT_WRITE_PREDICTION_START instance=%s preds_file=%s",
            prediction.instance_id,
            self.predictions_path,
        )

        with _predictions_lock:
            predictions = self._load_predictions()
            predictions[prediction.instance_id] = prediction.model_dump()
            _write_json_atomic(self.predictions_path, predictions, stream=True)

        logger.info(
            "OUTPUT_WRITE_PREDICTION_END instance=%s total_predictions=%s",
            prediction.instance_id,
            len(predictions),
        )

    def _load_predictions(self, *, identities_only: bool = False) -> dict[str, Any]:
        """Load ``preds.json``, ignoring a file a previous run left incomplete."""
        try:
            with self.predictions_path.open(encoding="utf-8-sig") as source:
                loaded = _read_predictions(source, identities_only=identities_only)
        except FileNotFoundError:
            return {}
        except RunResumeError:
            # Rebuilding from an empty map would discard completed predictions.
            raise
        except ValueError as exc:
            logger.warning("OUTPUT_LOAD_PREDICTIONS_FAILED file=%s error=%s", self.predictions_path, exc)
            return {}
        if not isinstance(loaded, dict):
            logger.warning(
                "OUTPUT_LOAD_PREDICTIONS_NOT_OBJECT file=%s type=%s",
                self.predictions_path,
                type(loaded).__name__,
            )
            return {}
        return loaded

    def write_run_metadata(self, snapshot: RunMetadataSnapshot) -> Path:
        """Write batch-level run timing metadata for later trace export."""
        self.output_dir.mkdir(parents=True, exist_ok=True)
        with _run_metadata_lock:
            payload = merge_run_metadata(self._load_existing_run_metadata(), snapshot.to_payload())
            _write_json_atomic(self.run_metadata_path, payload)
        logger.info(
            "OUTPUT_WRITE_RUN_METADATA file=%s started_at_ns=%s ended_at_ns=%s instances=%s runs=%s",
            self.run_metadata_path,
            snapshot.started_at_ns,
            snapshot.ended_at_ns,
            len(snapshot.instance_ids),
            payload.get("run_count"),
        )
        return self.run_metadata_path

    def result_path(self, instance_id: str) -> Path:
        """Return the result file, preserving namespaces in the instance ID."""
        return self.results_dir / f"{instance_id}.json"

    def _expected_result_file(self, instance_id: str) -> Path:
        validate_instance_id(instance_id)
        parts = instance_id.split("/")
        return self.results_dir.joinpath(*parts[:-1], f"{parts[-1]}.json")

    def check_existing_result_paths(self, instances: Sequence[SWEInstance]) -> None:
        """Detect conflicts with an earlier selection before starting any workers."""
        if not self.results_dir.exists():
            return
        try:
            for instance in instances:
                self._resolve_result_file_path(instance.instance_id)
        except RunResumeError:
            raise
        except (ValueError, OSError) as exc:
            raise RunResumeError(f"Cannot check saved results in {self.results_dir}: {exc}") from exc

    def _resolve_result_file_path(self, instance_id: str) -> Path:
        result_file = self._expected_result_file(instance_id)
        candidates = [self.results_dir]
        current = self.results_dir
        for part in instance_id.split("/")[:-1]:
            current = current / part
            candidates.append(current)
        candidates.append(result_file)
        for target in candidates:
            if target.is_symlink() or target.is_junction():
                raise ValueError(
                    f"Refusing to write instance result for {instance_id!r} through symlink path: {target}"
                )
            try:
                mode = target.stat().st_mode
            except FileNotFoundError:
                continue
            if target == result_file and not stat.S_ISREG(mode):
                raise RunResumeError(f"Result for {instance_id!r} needs a regular file at {target}. Use a new --output.")
            if target != result_file and not stat.S_ISDIR(mode):
                raise RunResumeError(f"Result for {instance_id!r} needs a directory at {target}. Use a new --output.")
        try:
            expected_root = self.output_dir.resolve() / _RESULTS_DIR
            resolved_result = result_file.resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"Cannot resolve result path for {instance_id!r}: {exc}") from exc
        if not resolved_result.is_relative_to(expected_root) or resolved_result == expected_root:
            raise ValueError(f"Instance result path for {instance_id!r} escapes results directory {self.results_dir}")
        return result_file

    def write_instance_result_file(self, result: InstanceResult) -> None:
        """Write a per-instance result summary under ``results/<instance_id>.json``."""
        result_file = self._resolve_result_file_path(result.instance.instance_id)
        summary = build_instance_result_summary(result)
        # A later attempt can overwrite the manifest before publishing its result.
        summary["row_sha256"] = dataset_row_digest(result.instance)
        self.results_dir.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(result_file, summary)

        logger.info(
            "OUTPUT_WRITE_INSTANCE_RESULT instance=%s success=%s patch_produced=%s file=%s",
            summary["instance_id"],
            summary["success"],
            summary["patch_produced"],
            result_file,
        )

    def check_resume(
        self, agent_name: str, *, successful_only: bool = False, candidates: Sequence[SWEInstance] = ()
    ) -> set[str]:
        """Check the agent across the run and the dataset rows selected for reuse."""
        try:
            return self._check_resume(agent_name, successful_only=successful_only, candidates=candidates)
        except ResultScanError:
            raise
        except OSError as exc:
            raise RunResumeError(f"Cannot check saved run in {self.output_dir}: {exc}") from exc

    def _check_resume(self, agent_name: str, *, successful_only: bool, candidates: Sequence[SWEInstance]) -> set[str]:
        metadata = self._load_existing_run_metadata() or {}
        _check_agent(metadata.get("agent_name"), agent_name, self.run_metadata_path)
        history = metadata.get("agent_names")
        if isinstance(history, list):
            for previous in history:
                _check_agent(previous, agent_name, self.run_metadata_path)

        # An interrupted attempt can leave a manifest or prediction without a result.
        for prediction in self._load_predictions(identities_only=True).values():
            if isinstance(prediction, dict):
                _check_agent(prediction.get("model_name_or_path"), agent_name, self.predictions_path)
        selected = {case.instance_id: case for case in candidates}
        expected = selected_manifest_paths(self.output_dir, selected)
        manifests: dict[str, dict[str, Any]] = {}
        for path in _manifest_paths(self.output_dir / "input-manifests"):
            try:
                manifest = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(manifest, dict):
                    raise ValueError("expected a JSON object")
            except FileNotFoundError:
                continue  # An unfinished instance may not have a manifest yet.
            except (ValueError, RecursionError) as exc:
                # For older results this can be the only record of the dataset row.
                raise RunResumeError(
                    f"Cannot verify {path}: {exc}. Restore the manifest or use a new --output directory."
                ) from exc
            _check_agent(manifest.get("agent_name"), agent_name, path)
            if path in expected:
                # Keep only row evidence. A failed attempt being retried need not match.
                manifests[expected[path]] = {
                    "instance_id": manifest.get("instance_id"),
                    "dataset": manifest.get("dataset", {}),
                }

        attempted: set[str] = set()
        for instance_id, result in self._attempted_results(successful_only, agent_name):
            if instance_id in selected:
                self._check_row(selected[instance_id], result, manifests.get(instance_id))
            attempted.add(instance_id)
        return attempted

    @staticmethod
    def _check_row(instance: SWEInstance, result: dict[str, Any], manifest: dict[str, Any] | None) -> None:
        digest = dataset_row_digest(instance)
        dataset = manifest["dataset"] if manifest is not None else {}
        if manifest is not None and manifest["instance_id"] != instance.instance_id:
            reason = "the input manifest identifies a different instance"
        elif not isinstance(dataset, dict) or not isinstance(dataset.get("result_requires_row_sha256", False), bool):
            reason = "the input manifest has invalid dataset metadata"
        elif "row_sha256" not in result and dataset.get("result_requires_row_sha256") is True:
            reason = "the result lacks the row hash required by the current input manifest"
        elif "row_sha256" in result and result["row_sha256"] != digest:
            reason = "the dataset row differs from the saved result"
        elif "row_sha256" in dataset and dataset["row_sha256"] != digest:
            reason = "the dataset row differs from the saved input manifest"
        else:
            return
        raise RunResumeError(
            f"Cannot reuse {instance.instance_id!r}: {reason}. "
            "Use a separate --output directory or --redo to rerun the selected cases."
        )

    def load_attempted_instance_ids(self, *, successful_only: bool = False, agent_name: str | None = None) -> set[str]:
        """Load saved result IDs, optionally restricted to explicitly successful runs."""
        ids = {instance_id for instance_id, _ in self._attempted_results(successful_only, agent_name)}
        logger.info("OUTPUT_LOAD_ATTEMPTED_IDS instance=global count=%s results_dir=%s", len(ids), self.results_dir)
        return ids

    def _attempted_results(self, successful_only: bool, agent_name: str | None) -> Iterator[tuple[str, dict[str, Any]]]:
        current_ids: set[str] = set()
        damaged: set[Path] = set()
        legacy: list[tuple[str, dict[str, Any], Path]] = []
        for result_file in _result_files(self.results_dir, self._check_result_path):
            try:
                text = result_file.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError):
                logger.warning("OUTPUT_LOAD_ATTEMPTED_IDS_SKIP file=%s", result_file)
                damaged.add(result_file)
                continue
            try:
                data = json.loads(text)
            except (ValueError, RecursionError):
                # Decoder limits can raise plain ValueError or RecursionError.
                # Keep agent validation outside this guard: RunResumeError is a ValueError.
                logger.warning("OUTPUT_LOAD_ATTEMPTED_IDS_SKIP file=%s", result_file)
                damaged.add(result_file)
                continue
            instance_id = data.get("instance_id") if isinstance(data, dict) else None
            if not isinstance(instance_id, str) or not instance_id:
                damaged.add(result_file)
                continue
            # Namespaced IDs are written under their own subdirectories.
            # Only count nested files at the exact path the writer uses.
            try:
                expected_file: Path | None = self._expected_result_file(instance_id)
            except ValueError:
                expected_file = None
            current = result_file == expected_file
            if not current and result_file.parent != self.results_dir:
                damaged.add(result_file)
                continue
            if agent_name is not None:
                _check_agent(data.get("agent_name"), agent_name, result_file)
            if expected_file is None:
                # A top-level copy still records its agent, but needs a valid ID to resume.
                damaged.add(result_file)
                continue
            # A failed redo supersedes a legacy success even when we only
            # return successes. Check the agent on both files first.
            if current:
                current_ids.add(instance_id)
            if successful_only and data.get("success") is not True:
                continue
            if current:
                yield instance_id, data
            else:
                # Directory order is unspecified. Retain only the row check
                # until we know whether the writer's path supplied a result.
                row = {"row_sha256": data["row_sha256"]} if "row_sha256" in data else {}
                legacy.append((instance_id, row, expected_file))

        for instance_id, row, expected_file in legacy:
            # A damaged summary cannot supply its ID, but its path still
            # distinguishes a broken current attempt from a legacy-only run.
            if instance_id not in current_ids and expected_file not in damaged:
                yield instance_id, row

    def save_instance_result(self, result: InstanceResult) -> None:
        """Persist one instance result and its prediction when present."""
        # Predictions and resume markers are keyed independently.
        if result.prediction is not None and result.prediction.instance_id != result.instance.instance_id:
            raise ValueError(
                f"Prediction for {result.prediction.instance_id!r} does not match instance {result.instance.instance_id!r}."
            )
        logger.info(
            "OUTPUT_SAVE_START instance=%s success=%s has_prediction=%s output_dir=%s",
            result.instance.instance_id,
            result.success,
            result.prediction is not None,
            self.output_dir,
        )
        self._resolve_result_file_path(result.instance.instance_id)
        if result.prediction:
            self.write_prediction(result.prediction)
        else:
            self._remove_prediction(result.instance.instance_id)
        self.write_instance_result_file(result)
        logger.info("OUTPUT_SAVE_END instance=%s", result.instance.instance_id)

    def _remove_prediction(self, instance_id: str) -> None:
        """Remove an obsolete prediction when the latest saved attempt has none."""
        with _predictions_lock:
            predictions = self._load_predictions()
            if instance_id not in predictions:
                return
            del predictions[instance_id]
            _write_json_atomic(self.predictions_path, predictions, stream=True)
        logger.info("OUTPUT_REMOVE_PREDICTION instance=%s preds_file=%s", instance_id, self.predictions_path)

    def _load_existing_run_metadata(self) -> dict[str, Any] | None:
        try:
            payload = load_run_metadata(self.run_metadata_path)
        except FileNotFoundError:
            return None
        except _DuplicateJSONField as exc:
            # Treating this file as absent would discard every earlier run on the next merge.
            raise RunResumeError(
                f"{_RUN_METADATA_FILE} has duplicate keys. Restore it or use a new --output directory."
            ) from exc
        except RunResumeError:
            raise
        except ValueError as exc:
            logger.warning("RUN_METADATA_LOAD_EXISTING_FAILED file=%s error=%s", self.run_metadata_path, exc)
            return None
        return payload


def load_run_metadata(path: Path | str) -> dict[str, Any]:
    """Load run metadata JSON from disk."""
    resolved = resolve_file_path(path, label="run_metadata")
    text = resolved.read_text(encoding="utf-8-sig")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        raise
    except (ValueError, RecursionError) as exc:
        raise RunResumeError(
            f"JSON decoder limit reached in {resolved}. Restore the metadata or use a new --output directory."
        ) from exc
    if not isinstance(payload, dict):
        raise ValueError(f"Run metadata must be a JSON object: {resolved}")
    return payload
