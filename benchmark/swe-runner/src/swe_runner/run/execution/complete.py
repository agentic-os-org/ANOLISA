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


def _build_default_output_store(output_dir: Path | str) -> RunOutputStore:
    """Validate output_dir before finalization and build its default store."""
    resolved_output_dir = resolve_directory_path(output_dir, label="output_dir")
    return RunOutputStore(resolved_output_dir)


def _select_output_store(
    output_dir: Path | str,
    output_store: RunOutputStore | None,
) -> RunOutputStore:
    """Use an injected store as-is and validate output_dir only for fallback."""
    if output_store is not None:
        return output_store
    return _build_default_output_store(output_dir)


def _finalize_instance_result_checked(
    *,
    agent_name: str,
    prepared: PreparedAgentRun,
    agent_result: AgentResult,
) -> InstanceResult:
    """Finalize a prepared run and require a result for persistence."""
    result = finalize_instance_result(
        agent_name=agent_name,
        prepared=prepared,
        agent_result=agent_result,
    )
    if result is None:
        raise RuntimeError("finalize_instance_result returned no result")
    return result


def _persist_instance_result(store: RunOutputStore, result: InstanceResult) -> None:
    """Persist a finalized result through the selected store."""
    save_instance_result = getattr(store, "save_instance_result", None)
    if not callable(save_instance_result):
        raise TypeError("output_store must provide a callable save_instance_result")
    save_instance_result(result)


def complete_instance_run(
    *,
    agent_name: str,
    prepared: PreparedAgentRun,
    agent_result: AgentResult,
    output_dir: Path | str,
    output_store: RunOutputStore | None = None,
) -> InstanceResult:
    """Extract the final patch, save outputs, and clean up prepared resources.

    An injected ``output_store`` is used as-is, so an unused ``output_dir`` is
    never resolved or validated. Without one, ``output_dir`` is validated
    before finalization begins.
    """
    store = _select_output_store(output_dir, output_store)
    result = _finalize_instance_result_checked(
        agent_name=agent_name,
        prepared=prepared,
        agent_result=agent_result,
    )
    _persist_instance_result(store, result)
    return result
