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

"""Finalize prepared instance runs into persisted result models."""

from __future__ import annotations

import logging

import swe_runner.run.workspace.patches as patches
from swe_runner.agents import PreparedAgentRun
from swe_runner.common.models import AgentResult, InstanceResult, Prediction

logger = logging.getLogger(__name__)


def finalize_instance_result(
    *,
    agent_name: str,
    prepared: PreparedAgentRun,
    agent_result: AgentResult,
) -> InstanceResult:
    """Extract the final patch, build the prediction/result, and clean up prepared resources."""
    completed = False
    aborted = False
    try:
        patch = patches.extract_patch(
            prepared.work_dir,
            instance_id=prepared.instance.instance_id,
            base_revision=prepared.base_revision,
        )
        success = agent_result.success and bool(patch)
        if agent_result.success and not patch:
            agent_result = agent_result.model_copy(
                update={
                    "patch": patch,
                    "success": False,
                    "error": agent_result.error or "No patch produced",
                }
            )
        else:
            agent_result = agent_result.model_copy(update={"patch": patch})
        prediction = (
            Prediction(
                instance_id=prepared.instance.instance_id,
                model_name_or_path=agent_name,
                model_patch=patch,
            )
            if success
            else None
        )
        result = InstanceResult(
            instance=prepared.instance,
            prediction=prediction,
            agent_result=agent_result,
            success=success,
            agent_name=agent_name,
        )
        completed = True
        return result
    except Exception as exc:
        logger.exception("INSTANCE_POST_FAILED instance=%s agent=%s", prepared.instance.instance_id, agent_name)
        error_msg = (
            f"{agent_result.error}; Post-processing error: {exc}"
            if agent_result.error
            else f"Post-processing error: {exc}"
        )
        return InstanceResult(
            instance=prepared.instance,
            prediction=None,
            agent_result=AgentResult(
                raw_output=agent_result.raw_output,
                patch=None,
                success=False,
                duration_seconds=agent_result.duration_seconds,
                error=error_msg,
                metadata=agent_result.metadata,
            ),
            success=False,
            agent_name=agent_name,
        )
    except BaseException:
        aborted = True
        raise
    finally:
        if completed and not aborted:
            _cleanup_after_result(prepared)
        else:
            prepared.cleanup_after_abort()


def _cleanup_after_result(prepared: PreparedAgentRun) -> None:
    """Run normal cleanup without letting a cleanup error replace the result."""
    try:
        prepared.cleanup()
    except Exception:
        logger.exception("INSTANCE_CLEANUP_FAILED instance=%s", prepared.instance.instance_id)
