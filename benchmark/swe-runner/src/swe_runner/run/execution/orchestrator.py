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

"""Pipeline orchestration for SWE-bench instances."""

from __future__ import annotations

import logging
import threading
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from swe_runner.agents import AgentAdapter
from swe_runner.common.models import AgentConfig, InstanceResult, Settings, SWEInstance
from swe_runner.common.path_validation import resolve_directory_path
from swe_runner.run.execution.batch_progress import BatchProgressReporter, RichBatchProgress
from swe_runner.run.execution.instance_runner import run_instance
from swe_runner.run.io.output_store import RunOutputStore

logger = logging.getLogger(__name__)


class DuplicateInstanceError(ValueError):
    """Raised when selected cases share an ID or need incompatible result paths."""


def _check_result_paths(store: RunOutputStore, instance_ids: Iterable[str]) -> None:
    # Path collapses repeated separators and dot segments. Check parents
    # separately so a file/directory conflict is independent of batch order.
    owners: dict[Path, str] = {}
    for instance_id in instance_ids:
        path = store.result_path(instance_id)
        if path in owners:
            raise DuplicateInstanceError(f"Shared result path for {owners[path]!r} and {instance_id!r}: {path}")
        owners[path] = instance_id
    for path, instance_id in owners.items():
        for parent in path.parents:
            if parent == store.results_dir:
                break
            if parent in owners:
                raise DuplicateInstanceError(
                    f"Conflicting result paths for {owners[parent]!r} and {instance_id!r}: {parent} must be a directory"
                )


def select_batch(
    instances: list[SWEInstance],
    store: RunOutputStore,
    agent_name: str,
    *,
    redo: bool,
    retry_failed: bool,
) -> tuple[list[SWEInstance], list[str]]:
    """Return pending cases and skipped IDs in dataset order for both preview and execution."""
    if not instances:
        return [], []

    counts = Counter(instance.instance_id for instance in instances)
    duplicate_ids = sorted(instance_id for instance_id, count in counts.items() if count > 1)
    if duplicate_ids:
        raise DuplicateInstanceError(f"Duplicate instance IDs in selected batch: {', '.join(duplicate_ids)}")

    _check_result_paths(store, counts)
    # Even --redo retains predictions for cases outside the selected batch.
    attempted = store.check_resume(agent_name, successful_only=retry_failed, candidates=() if redo else instances)
    if redo or not attempted:
        return instances, []

    pending = []
    skipped = []
    for case in instances:
        if case.instance_id in attempted:
            skipped.append(case.instance_id)
        else:
            pending.append(case)
    return pending, skipped


class Orchestrator:
    """Orchestrates the SWE-bench evaluation pipeline."""

    def __init__(
        self,
        agent: AgentAdapter,
        settings: Settings | None = None,
        *,
        redo: bool = False,
        retry_failed: bool = False,
        progress_factory: Callable[[int], BatchProgressReporter] = RichBatchProgress,
        on_result: Callable[[InstanceResult], None] | None = None,
    ) -> None:
        if redo and retry_failed:
            raise ValueError("redo and retry_failed are mutually exclusive")
        self._agent = agent
        self._settings = settings or Settings(agent=AgentConfig(name=agent.name))
        self._redo = redo
        self._retry_failed = retry_failed
        self._progress_factory = progress_factory
        self._on_result = on_result

    def run_single(self, instance: SWEInstance, output_dir: Path | str) -> InstanceResult:
        """Run one instance through docker, agent, patch extraction, and output."""
        resolved_output_dir = resolve_directory_path(output_dir, label="output_dir")
        return run_instance(self._agent, self._settings, instance, resolved_output_dir)

    def run_batch(self, instances: list[SWEInstance], output_dir: Path | str) -> list[InstanceResult]:
        """Run instances sequentially or concurrently based on workers setting."""
        resolved_output_dir = resolve_directory_path(output_dir, label="output_dir")
        instances, skipped = select_batch(
            instances,
            RunOutputStore(resolved_output_dir),
            self._agent.name,
            redo=self._redo,
            retry_failed=self._retry_failed,
        )
        if skipped:
            logger.info(
                "SKIP_ATTEMPTED instance=global skipped=%s retry_failed=%s", len(skipped), self._retry_failed
            )
        if not instances:
            return []

        self._agent.prepare_batch(instances, self._settings)
        try:
            return self._run_prepared_batch(instances, resolved_output_dir)
        finally:
            self._agent.post_batch()

    def _run_prepared_batch(self, instances: list[SWEInstance], output_dir: Path) -> list[InstanceResult]:
        workers = self._settings.agent.workers
        logger.info(
            "BATCH_START instance=global total_instances=%s workers=%s redo=%s output_dir=%s agent=%s",
            len(instances),
            workers,
            self._redo,
            output_dir,
            self._agent.name,
        )

        results: list[InstanceResult] = []
        with self._progress_factory(len(instances)) as progress:
            stop_requested = threading.Event()
            result_lock = threading.Lock()

            def _process(instance: SWEInstance) -> InstanceResult | None:
                if stop_requested.is_set():
                    return None
                logger.info(
                    "BATCH_WORKER_PICK instance=%s workers=%s thread=%s",
                    instance.instance_id,
                    workers,
                    threading.current_thread().name,
                )
                try:
                    result = self.run_single(instance, output_dir)
                    # A saved result is resumable even if progress reporting fails
                    # or the main thread stops consuming futures during shutdown.
                    if self._on_result is not None:
                        with result_lock:
                            self._on_result(result)
                    progress.record_completion(result, workers=workers)
                    return result
                except BaseException:
                    stop_requested.set()
                    raise

            executor = ThreadPoolExecutor(max_workers=workers)
            aborted = False
            try:
                futures = []
                for instance in instances:
                    if stop_requested.is_set():
                        break
                    logger.info(
                        "BATCH_SUBMIT instance=%s workers=%s",
                        instance.instance_id,
                        workers,
                    )
                    futures.append(executor.submit(_process, instance))
                for future in as_completed(futures):
                    result = future.result()
                    if result is not None:
                        results.append(result)
            except BaseException:
                aborted = True
                stop_requested.set()
                raise
            finally:
                executor.shutdown(wait=True, cancel_futures=aborted)
        logger.info("BATCH_END instance=global completed_results=%s", len(results))
        return results
