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
from pathlib import Path
from typing import TYPE_CHECKING

from swe_runner.agents import get_agent
from swe_runner.agents.env_checks import check_agent_environment
from swe_runner.agents.registry import requested_agent_run_options, validate_agent_run_options
from swe_runner.common.models import InstanceResult, Settings, SWEInstance, validate_docker_pull_registry
from swe_runner.common.path_validation import resolve_directory_path, resolve_file_path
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

        output_dir = resolve_directory_path(self._settings.output.output_dir, label="output_dir")
        skills_dir = (
            resolve_directory_path(agent_cfg.skills_dir, label="skills_dir") if agent_cfg.skills_dir is not None else None
        )
        prompts_dir = (
            resolve_directory_path(agent_cfg.prompts_dir, label="prompts_dir")
            if agent_cfg.prompts_dir is not None
            else None
        )
        base_config = (
            resolve_file_path(agent_cfg.base_config, label="base_config") if agent_cfg.base_config is not None else None
        )
        effective_settings = self._settings
        if (
            output_dir != self._settings.output.output_dir
            or skills_dir != agent_cfg.skills_dir
            or prompts_dir != agent_cfg.prompts_dir
            or base_config != agent_cfg.base_config
        ):
            effective_settings = self._settings.model_copy(
                update={
                    "agent": agent_cfg.model_copy(
                        update={"skills_dir": skills_dir, "prompts_dir": prompts_dir, "base_config": base_config}
                    ),
                    "output": self._settings.output.model_copy(update={"output_dir": output_dir}),
                }
            )

        logger.info("SESSION_ENV_CHECK agent=%s output_dir=%s", agent_name, output_dir)
        check_agent_environment(agent_name, disk_path=output_dir)

        instances = load_dataset(effective_settings.dataset)
        logger.info("SESSION_DATASET_READY instances=%s agent=%s", len(instances), agent_name)

        if not instances:
            return RunReport(succeeded=0, failed=0, total=0, instance_ids=[], metadata_path=None)

        completed: list[InstanceResult] = []
        orchestrator = Orchestrator(
            agent_instance, effective_settings, redo=self._redo, retry_failed=self._retry_failed, on_result=completed.append
        )
        started_at_ns = time.time_ns()
        results = self._run_batch(orchestrator, instances, output_dir, completed, started_at_ns)

        report = self._save_report(results, started_at_ns, output_dir=output_dir)
        logger.info(
            "SESSION_END agent=%s succeeded=%s failed=%s total=%s",
            agent_name,
            report.succeeded,
            report.failed,
            report.total,
        )
        return report

    def _run_batch(
        self,
        orchestrator: Orchestrator,
        instances: list[SWEInstance],
        output_dir: Path,
        completed: list[InstanceResult],
        started_at_ns: int,
    ) -> list[InstanceResult]:
        try:
            return orchestrator.run_batch(instances, output_dir)
        except BaseException:
            # Workers have drained. A resume skips these results, so it cannot
            # recover their session bindings or the original trace window.
            if completed:
                self._record_partial_metadata(completed, started_at_ns, output_dir)
            raise

    def _record_partial_metadata(
        self,
        completed: list[InstanceResult],
        started_at_ns: int,
        output_dir: Path,
    ) -> None:
        """Record completed attempts without replacing the batch error."""
        if not completed:
            return
        try:
            report = self._save_report(completed, started_at_ns, output_dir=output_dir)
        except BaseException:
            logger.exception("SESSION_PARTIAL_METADATA_FAILED output_dir=%s", output_dir)
            return
        logger.info(
            "SESSION_PARTIAL_METADATA_SAVED output_dir=%s succeeded=%s failed=%s total=%s",
            output_dir,
            report.succeeded,
            report.failed,
            report.total,
        )

    def _save_report(
        self,
        results: list[InstanceResult],
        started_at_ns: int,
        *,
        output_dir: Path | None = None,
    ) -> RunReport:
        from swe_runner.run.io.report import RunReport

        report = RunReport.from_results(results, started_at_ns=started_at_ns, ended_at_ns=time.time_ns())
        metadata_path = self._write_metadata(report, output_dir=output_dir)
        if metadata_path is None:
            return report
        return report.model_copy(update={"metadata_path": metadata_path})

    def _write_metadata(self, report: RunReport, *, output_dir: Path | None = None) -> Path | None:
        if not report.instance_ids:
            # A fully resumed batch made no attempts and must not extend the run window.
            return None
        target_output_dir = (
            resolve_directory_path(self._settings.output.output_dir, label="output_dir")
            if output_dir is None
            else output_dir
        )
        return RunOutputStore(target_output_dir).write_run_metadata(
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
