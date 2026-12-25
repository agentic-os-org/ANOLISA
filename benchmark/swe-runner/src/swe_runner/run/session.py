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

"""Run session: encapsulates the full run lifecycle from settings to report."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from swe_runner.agents import get_agent
from swe_runner.agents.env_checks import check_agent_environment
from swe_runner.agents.registry import requested_agent_run_options, validate_agent_run_options
from swe_runner.common.models import InstanceResult, Settings, validate_docker_pull_registry
from swe_runner.run.dataset import load_dataset
from swe_runner.run.execution.orchestrator import Orchestrator
from swe_runner.run.io.output_store import RunOutputStore
from swe_runner.run.io.run_metadata import RunMetadataSnapshot

if TYPE_CHECKING:
    from swe_runner.run.io.report import RunReport

logger = logging.getLogger(__name__)


class RunSession:
    """Encapsulates the full run lifecycle: agent → env check → dataset → batch → metadata."""

    def __init__(self, settings: Settings, *, redo: bool = False, retry_failed: bool = False) -> None:
        if redo and retry_failed:
            raise ValueError("redo and retry_failed are mutually exclusive")
        self._settings = settings
        self._redo = redo
        self._retry_failed = retry_failed

    def execute(self) -> RunReport:
        """Execute the run session and return an aggregated report.

        Raises:
            KeyError: if the agent name is not recognized.
            ValueError: if the selected agent does not support a requested run option
                or ``docker_pull_registry`` is invalid.
            AgentEnvironmentError: if the agent environment check fails.
        """
        from swe_runner.run.io.report import RunReport

        agent_cfg = self._settings.agent
        agent_name = agent_cfg.name
        output_dir = self._settings.output.output_dir

        logger.info("SESSION_AGENT_RESOLVE agent=%s", agent_name)
        validate_agent_run_options(
            agent_name,
            requested_agent_run_options(
                tokenless=agent_cfg.tokenless,
                headroom=agent_cfg.headroom,
                base_config=agent_cfg.base_config,
                temperature=agent_cfg.temperature,
                seed=agent_cfg.seed,
            ),
        )
        validate_docker_pull_registry(agent_cfg.docker_pull_registry)
        agent_instance = get_agent(agent_name)

        logger.info("SESSION_ENV_CHECK agent=%s output_dir=%s", agent_name, output_dir)
        check_agent_environment(agent_name, disk_path=output_dir)

        instances = load_dataset(self._settings.dataset)
        logger.info("SESSION_DATASET_READY instances=%s agent=%s", len(instances), agent_name)

        if not instances:
            return RunReport(succeeded=0, failed=0, total=0, instance_ids=[], metadata_path=None)

        completed: list[InstanceResult] = []
        orchestrator = Orchestrator(
            agent_instance, self._settings, redo=self._redo, retry_failed=self._retry_failed, on_result=completed.append
        )
        started_at_ns = time.time_ns()
        try:
            results = orchestrator.run_batch(instances, output_dir)
        except BaseException:
            # Workers have drained. A resume skips these results, so it cannot
            # recover their session bindings or the original trace window.
            if completed:
                try:
                    self._save_report(completed, started_at_ns)
                except Exception:
                    logger.exception("SESSION_PARTIAL_METADATA_FAILED output_dir=%s", output_dir)
            raise

        report = self._save_report(results, started_at_ns)
        logger.info(
            "SESSION_END agent=%s succeeded=%s failed=%s total=%s",
            agent_name,
            report.succeeded,
            report.failed,
            report.total,
        )
        return report

    def _save_report(self, results: list[InstanceResult], started_at_ns: int) -> RunReport:
        from swe_runner.run.io.report import RunReport

        report = RunReport.from_results(results, started_at_ns=started_at_ns, ended_at_ns=time.time_ns())
        if not results:
            # A fully resumed batch made no attempts and must not extend the run window.
            return report

        metadata_path = RunOutputStore(self._settings.output.output_dir).write_run_metadata(
            RunMetadataSnapshot(
                started_at_ns=report.started_at_ns,
                ended_at_ns=report.ended_at_ns,
                agent_name=self._settings.agent.name,
                workers=self._settings.agent.workers,
                instance_ids=report.instance_ids,
                succeeded=report.succeeded,
                metadata_mappings=report.metadata_mappings,
            )
        )
        return report.model_copy(update={"metadata_path": metadata_path})
