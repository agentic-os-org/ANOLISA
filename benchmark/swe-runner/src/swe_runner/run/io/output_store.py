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

import errno
import json
import logging
import os
import stat
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any

from swe_runner.common.models import InstanceResult, Prediction
from swe_runner.common.path_validation import resolve_directory_path, resolve_file_path
from swe_runner.run.io.instance_result_summary import build_instance_result_summary
from swe_runner.run.io.run_metadata import RunMetadataSnapshot, merge_run_metadata

logger = logging.getLogger(__name__)

_PREDICTIONS_FILE = "preds.json"
_RESULTS_DIR = "results"
_RUN_METADATA_FILE = "run_metadata.json"
_predictions_lock = threading.Lock()
_run_metadata_lock = threading.Lock()


class RunResumeError(ValueError):
    """Saved run artifacts cannot be safely reused for this batch."""


def _check_agent(saved: object, requested: str, path: Path) -> None:
    if isinstance(saved, str) and saved.strip() and saved != requested:
        raise RunResumeError(
            f"{path.name} records agent {saved!r}, but this run uses {requested!r}. "
            "Use a separate --output directory for each agent."
        )


def _write_json_atomic(path: Path, payload: Any) -> None:
    """Replace *path* with *payload* without leaving a truncated or temp file behind."""
    serialized = json.dumps(payload, indent=2)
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
        # Keep Path.write_text() so tests patching Path.write_text still intercept staging writes.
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
            _write_json_atomic(self.predictions_path, predictions)

        logger.info(
            "OUTPUT_WRITE_PREDICTION_END instance=%s total_predictions=%s",
            prediction.instance_id,
            len(predictions),
        )

    def _load_predictions(self) -> dict[str, Any]:
        """Load ``preds.json``, ignoring a file a previous run left incomplete."""
        try:
            loaded = json.loads(self.predictions_path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return {}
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
        result_file = self.results_dir / f"{result.instance.instance_id}.json"
        _write_json_atomic(result_file, summary)

        logger.info(
            "OUTPUT_WRITE_INSTANCE_RESULT instance=%s success=%s patch_produced=%s file=%s",
            summary["instance_id"],
            summary["success"],
            summary["patch_produced"],
            result_file,
        )

    @contextmanager
    def reserve_run(self, agent_name: str) -> Iterator[None]:
        """Hold one CLI writer from log setup through final metadata publication."""
        lock_path = self.output_dir / ".swe-run.lock"
        # Do not add a sidecar to incompatible output from an older runner.
        # The authoritative check below also sees a run that finished meanwhile.
        if self.output_dir.exists() and not lock_path.exists():
            self.check_resume(agent_name)
        with ExitStack() as stack:
            try:
                self.output_dir.mkdir(parents=True, exist_ok=True)
                # Keep the file in place. Unlinking it lets a later owner
                # lock a different inode while another process still holds it.
                lock = stack.enter_context(lock_path.open("a+b"))
            except OSError as exc:
                raise RunResumeError(f"Cannot open run lock in {self.output_dir}: {exc}") from exc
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
                    raise RunResumeError(
                        f"Another run is using {self.output_dir}. Wait for it to finish or choose another --output."
                    ) from exc
                raise RunResumeError(f"Cannot lock run directory {self.output_dir}: {exc}") from exc

            self.check_resume(agent_name)
            yield

    def check_resume(self, agent_name: str, *, successful_only: bool = False) -> set[str]:
        """Check the entire run for conflicting agents and return the IDs to skip."""
        try:
            return self._check_resume(agent_name, successful_only=successful_only)
        except ResultScanError:
            raise
        except OSError as exc:
            raise RunResumeError(f"Cannot check saved run in {self.output_dir}: {exc}") from exc

    def _check_resume(self, agent_name: str, *, successful_only: bool) -> set[str]:
        metadata = self._load_existing_run_metadata() or {}
        _check_agent(metadata.get("agent_name"), agent_name, self.run_metadata_path)
        history = metadata.get("agent_names")
        if isinstance(history, list):
            for previous in history:
                _check_agent(previous, agent_name, self.run_metadata_path)

        # An interrupted attempt can leave a manifest or prediction without a result.
        for prediction in self._load_predictions().values():
            if isinstance(prediction, dict):
                _check_agent(prediction.get("model_name_or_path"), agent_name, self.predictions_path)
        for path in self.output_dir.glob("input-manifests/*/input_manifest.json"):
            try:
                manifest = json.loads(path.read_text(encoding="utf-8-sig"))
            except ValueError:
                logger.warning("OUTPUT_LOAD_MANIFEST_SKIP file=%s", path)
                continue
            if isinstance(manifest, dict):
                _check_agent(manifest.get("agent_name"), agent_name, path)

        return self.load_attempted_instance_ids(successful_only=successful_only, agent_name=agent_name)

    def load_attempted_instance_ids(self, *, successful_only: bool = False, agent_name: str | None = None) -> set[str]:
        """Load saved result IDs, optionally restricted to explicitly successful runs."""
        ids: set[str] = set()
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
                ids.add(instance_id)
            except (json.JSONDecodeError, OSError, UnicodeDecodeError):
                # UnicodeDecodeError keeps the read strict: a results/*.json
                # file that is not valid UTF-8 is skipped (and left byte-for-
                # byte unchanged) like any other unreadable file, instead of
                # aborting the whole batch resume.
                logger.warning("OUTPUT_LOAD_ATTEMPTED_IDS_SKIP file=%s", result_file)

        logger.info("OUTPUT_LOAD_ATTEMPTED_IDS instance=global count=%s results_dir=%s", len(ids), self.results_dir)
        return ids

    def save_instance_result(self, result: InstanceResult) -> None:
        """Persist one instance result and its prediction when present."""
        logger.info(
            "OUTPUT_SAVE_START instance=%s success=%s has_prediction=%s output_dir=%s",
            result.instance.instance_id,
            result.success,
            result.prediction is not None,
            self.output_dir,
        )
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
            _write_json_atomic(self.predictions_path, predictions)
        logger.info("OUTPUT_REMOVE_PREDICTION instance=%s preds_file=%s", instance_id, self.predictions_path)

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
