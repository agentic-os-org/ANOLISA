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

"""Single-instance execution finalization."""

from __future__ import annotations

from pathlib import Path

from swe_runner.agents import PreparedAgentRun
from swe_runner.common.models import AgentResult, InstanceResult
from swe_runner.common.path_validation import resolve_directory_path
from swe_runner.run.execution.finalization import finalize_instance_result
from swe_runner.run.io.output_store import RunOutputStore


def _resolve_output_store(
    output_dir: Path | str,
    output_store: RunOutputStore | None,
) -> RunOutputStore:
    """Select the output store for a completed run.

    An injected store is used as-is; its output directory was validated when
    the store was constructed. Otherwise ``output_dir`` is validated before
    finalization so an invalid path cannot destroy the prepared run.
    ``InstanceRunLifecycle`` still validates ``output_dir`` because it uses
    that path for input manifests and logging even when a store is injected.
    """
    if output_store is not None:
        return output_store
    resolved_output_dir = resolve_directory_path(output_dir, label="output_dir")
    return RunOutputStore(resolved_output_dir)


def complete_instance_run(
    *,
    agent_name: str,
    prepared: PreparedAgentRun,
    agent_result: AgentResult,
    output_dir: Path | str,
    output_store: RunOutputStore | None = None,
) -> InstanceResult:
    """Extract the final patch, save outputs, and clean up prepared resources.

    ``output_dir`` is validated only when ``output_store`` is omitted; an
    injected store is used as-is and the unused path is ignored. Default-store
    callers keep the existing validation-before-finalization behavior.
    """
    store = _resolve_output_store(output_dir, output_store)
    result = finalize_instance_result(agent_name=agent_name, prepared=prepared, agent_result=agent_result)
    store.save_instance_result(result)
    return result
