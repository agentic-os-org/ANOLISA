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
import os
import shutil
import stat
import tempfile
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, TextIO

from swe_runner.common.models import InstanceResult, Prediction, SWEInstance
from swe_runner.common.path_validation import resolve_directory_path, resolve_file_path
from swe_runner.run.io.input_manifest import dataset_row_digest, is_current_manifest
from swe_runner.run.io.instance_result_summary import build_instance_result_summary
from swe_runner.run.io.run_metadata import RunMetadataSnapshot, merge_run_metadata

logger = logging.getLogger(__name__)

_PREDICTIONS_FILE = "preds.json"
_RESULTS_DIR = "results"
_RUN_METADATA_FILE = "run_metadata.json"
_predictions_lock = threading.RLock()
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


def _read_predictions(source: TextIO) -> Any:
    """Keep the decoded map, buffering only a window of the escaped JSON."""
    duplicates = False

    def checked_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal duplicates
        fields = dict(pairs)
        if len(fields) != len(pairs):
            duplicates = True
        return fields

    decoder = json.JSONDecoder(object_pairs_hook=checked_fields)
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

    def value() -> Any:
        nonlocal buffer, pos
        peek()
        while True:
            try:
                item, end = decoder.raw_decode(buffer, pos)
            except json.JSONDecodeError:
                pass  # A key, escape or nested value may span chunks.
            else:
                # A number at the edge can still acquire a fraction or exponent.
                if end < len(buffer) and buffer[end] in " \t\r\n:,}":
                    pos = end
                    return item
            # Grow geometrically for a single large patch rather than decoding
            # it from the beginning after every fixed-size read.
            more = source.read(max(chunk_size, len(buffer) - pos))
            if not more:
                item, pos = decoder.raw_decode(buffer, pos)
                return item
            buffer, pos = buffer[pos:] + more, 0

    if peek() != "{":
        result = value()
    else:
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
                result[key] = value()
                if peek() != ",":
                    break
                pos += 1
        if peek() != "}":
            raise ValueError("Expected end of predictions object")
        pos += 1
    if peek():
        raise ValueError("Trailing data after predictions")
    # Finish parsing first so truncated files still follow the recovery path.
    if duplicates and isinstance(result, dict):
        raise RunResumeError(f"{_PREDICTIONS_FILE} has duplicate keys. Restore it or use a new --output directory.")
    return result


def _write_json_atomic(path: Path, payload: Any, *, stream: bool = False) -> None:
    """Replace *path* with *payload* without leaving a truncated or temp file behind."""
    serialized = None if stream else json.dumps(payload, indent=2)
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
                json.dump(payload, output, indent=2)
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


def _result_files(root: Path) -> Iterator[Path]:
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
                        yield path
        except OSError as exc:
            raise ResultScanError(f"Cannot scan saved results in {directory}: {exc}") from exc


class RunOutputStore:
    """Filesystem-backed store for one run output directory."""

    def __init__(self, output_dir: Path | str) -> None:
        resolved = resolve_directory_path(output_dir, label="output_dir")
        self.output_dir = resolved
        self.predictions_path = resolved / _PREDICTIONS_FILE
        self.results_dir = resolved / _RESULTS_DIR
        self.run_metadata_path = resolved / _RUN_METADATA_FILE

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

    def _load_predictions(self) -> dict[str, Any]:
        """Load ``preds.json``, ignoring a file a previous run left incomplete."""
        try:
            with self.predictions_path.open(encoding="utf-8-sig") as source:
                loaded = _read_predictions(source)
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

    def write_instance_result_file(self, result: InstanceResult) -> None:
        """Write a per-instance result summary under ``results/<instance_id>.json``."""
        self.results_dir.mkdir(parents=True, exist_ok=True)
        summary = build_instance_result_summary(result)
        # A later attempt can overwrite the manifest before publishing its result.
        summary["row_sha256"] = dataset_row_digest(result.instance)
        result_file = self.results_dir / f"{result.instance.instance_id}.json"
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
            with _predictions_lock:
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
        predictions = self._load_predictions()
        for prediction in predictions.values():
            if isinstance(prediction, dict):
                _check_agent(prediction.get("model_name_or_path"), agent_name, self.predictions_path)
        selected = {case.instance_id: case for case in candidates}
        manifests: dict[str, dict[str, Any]] = {}
        for path in self.output_dir.glob("input-manifests/*/input_manifest.json"):
            try:
                manifest = json.loads(path.read_text(encoding="utf-8-sig"))
            except ValueError:
                logger.warning("OUTPUT_LOAD_MANIFEST_SKIP file=%s", path)
                continue
            if isinstance(manifest, dict):
                _check_agent(manifest.get("agent_name"), agent_name, path)
                instance_id = manifest.get("instance_id")
                dataset = manifest.get("dataset")
                if (
                    isinstance(instance_id, str)
                    and instance_id in selected
                    and isinstance(dataset, dict)
                    and is_current_manifest(self.output_dir, path, instance_id)
                ):
                    manifests[instance_id] = dataset

        attempted: set[str] = set()
        for instance_id, result in self._attempted_results(successful_only, agent_name, predictions=predictions):
            if instance_id in selected:
                self._check_row(selected[instance_id], result, manifests.get(instance_id, {}))
            attempted.add(instance_id)
        return attempted

    @staticmethod
    def _check_row(instance: SWEInstance, result: dict[str, Any], dataset: dict[str, Any]) -> None:
        digest = dataset_row_digest(instance)
        saved = dataset.get("row_sha256")
        if "row_sha256" not in result and dataset.get("result_requires_row_sha256") is True:
            reason = "the result lacks the row hash required by the current input manifest"
        elif "row_sha256" in result and result["row_sha256"] != digest:
            reason = "the dataset row differs from the saved result"
        elif isinstance(saved, str) and saved and saved != digest:
            reason = "the dataset row differs from the saved input manifest"
        else:
            return
        raise RunResumeError(
            f"Cannot reuse {instance.instance_id!r}: {reason}. "
            "Use a separate --output directory or --redo to rerun the selected cases."
        )

    def load_attempted_instance_ids(self, *, successful_only: bool = False, agent_name: str | None = None) -> set[str]:
        """Load saved result IDs, optionally restricted to explicitly successful runs."""
        with _predictions_lock:
            ids = {instance_id for instance_id, _ in self._attempted_results(successful_only, agent_name)}
        logger.info("OUTPUT_LOAD_ATTEMPTED_IDS instance=global count=%s results_dir=%s", len(ids), self.results_dir)
        return ids

    def _attempted_results(
        self, successful_only: bool, agent_name: str | None, *, predictions: dict[str, Any] | None = None
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        for result_file in _result_files(self.results_dir):
            try:
                data = json.loads(result_file.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    continue
                instance_id = data.get("instance_id")
                if not isinstance(instance_id, str) or not instance_id:
                    continue
                # Namespaced IDs are written under their own subdirectories.
                # Only count nested files at the exact path the writer uses.
                if result_file.parent != self.results_dir and result_file != self.results_dir / f"{instance_id}.json":
                    continue
                if agent_name is not None:
                    _check_agent(data.get("agent_name"), agent_name, result_file)
                if successful_only and data.get("success") is not True:
                    continue
            except (json.JSONDecodeError, OSError, UnicodeDecodeError):
                # UnicodeDecodeError keeps the read strict: a results/*.json
                # file that is not valid UTF-8 is skipped (and left byte-for-
                # byte unchanged) like any other unreadable file, instead of
                # aborting the whole batch resume.
                logger.warning("OUTPUT_LOAD_ATTEMPTED_IDS_SKIP file=%s", result_file)
                continue

            # Older runs could leave a successful summary without its prediction.
            if data.get("success") is True and data.get("patch_produced") is True:
                if predictions is None:
                    predictions = self._load_predictions()
                if not isinstance(predictions.get(instance_id), dict):
                    logger.warning("OUTPUT_RESUME_MISSING_PREDICTION instance=%s", instance_id)
                    continue
            yield instance_id, data

    def save_instance_result(self, result: InstanceResult) -> None:
        """Persist one instance result and its prediction when present."""
        logger.info(
            "OUTPUT_SAVE_START instance=%s success=%s has_prediction=%s output_dir=%s",
            result.instance.instance_id,
            result.success,
            result.prediction is not None,
            self.output_dir,
        )
        with _predictions_lock, self._prediction_backup() as backup:
            if result.prediction:
                self.write_prediction(result.prediction)
                prediction_changed = True
            else:
                prediction_changed = self._remove_prediction(result.instance.instance_id)
            try:
                self.write_instance_result_file(result)
            except BaseException:
                if prediction_changed:
                    try:
                        if backup is None:
                            self.predictions_path.unlink(missing_ok=True)
                        else:
                            os.replace(backup, self.predictions_path)
                    except BaseException:
                        # Resume must not trust a summary whose prediction could not be restored.
                        marker = self.results_dir / f"{result.instance.instance_id}.json"
                        marker.unlink(missing_ok=True)
                        raise
                raise
        logger.info("OUTPUT_SAVE_END instance=%s", result.instance.instance_id)

    @contextmanager
    def _prediction_backup(self) -> Iterator[Path | None]:
        try:
            self.predictions_path.lstat()
        except FileNotFoundError:
            yield None
            return

        with tempfile.TemporaryDirectory(prefix=".prediction-rollback-", dir=self.output_dir) as directory:
            backup = Path(directory) / self.predictions_path.name
            try:
                # Prediction writes replace the inode; linking avoids buffering a large patch map.
                os.link(self.predictions_path, backup, follow_symlinks=False)
            except (OSError, NotImplementedError):
                shutil.copy2(self.predictions_path, backup, follow_symlinks=False)
            yield backup

    def _remove_prediction(self, instance_id: str) -> bool:
        """Remove an obsolete prediction when the latest saved attempt has none."""
        with _predictions_lock:
            predictions = self._load_predictions()
            if instance_id not in predictions:
                return False
            del predictions[instance_id]
            _write_json_atomic(self.predictions_path, predictions, stream=True)
        logger.info("OUTPUT_REMOVE_PREDICTION instance=%s preds_file=%s", instance_id, self.predictions_path)
        return True

    def _load_existing_run_metadata(self) -> dict[str, Any] | None:
        try:
            payload = load_run_metadata(self.run_metadata_path)
        except FileNotFoundError:
            return None
        except ValueError as exc:
            logger.warning("RUN_METADATA_LOAD_EXISTING_FAILED file=%s error=%s", self.run_metadata_path, exc)
            return None
        return payload


def load_run_metadata(path: Path | str) -> dict[str, Any]:
    """Load run metadata JSON from disk."""
    resolved = resolve_file_path(path, label="run_metadata")
    payload = json.loads(resolved.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError(f"Run metadata must be a JSON object: {resolved}")
    return payload
