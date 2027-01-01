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

"""Docker-safe run IDs for valid task IDs outside [A-Za-z0-9_.-]."""

from __future__ import annotations

import hashlib
import re

import pytest

from ce_runner.sandbox_helpers import _RUN_ID_RE, sandbox_run_id

DOCKER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]+$")


def test_safe_task_ids_keep_existing_readable_run_ids() -> None:
    assert sandbox_run_id("T001zh_email_triage", suffix="-t1-1700000000") == (
        "T001zh_email_triage-t1-1700000000"
    )
    assert sandbox_run_id("M084_v2.1-alpha", prefix="debug-", suffix="-1") == (
        "debug-M084_v2.1-alpha-1"
    )


@pytest.mark.parametrize(
    "task_id",
    ["T001 demo", "T001@home", "T001+plus", "任务001", "T002zh_邮件", "T001(zh)"],
)
def test_unsafe_task_ids_map_to_docker_safe_deterministic_run_ids(task_id: str) -> None:
    run_id = sandbox_run_id(task_id, prefix="debug-", suffix="-t1-1700000000")
    assert _RUN_ID_RE.fullmatch(run_id)
    assert DOCKER_NAME_RE.fullmatch(f"claw-agent-{run_id}")
    assert run_id == sandbox_run_id(task_id, prefix="debug-", suffix="-t1-1700000000")
    assert run_id != sandbox_run_id(task_id + "x", prefix="debug-", suffix="-t1-1700000000")


def test_unsafe_task_ids_keep_distinct_identities_and_stable_hash() -> None:
    digest = hashlib.sha256("T001 demo".encode("utf-8")).hexdigest()[:16]
    assert sandbox_run_id("T001 demo", suffix="-t1") == f"T001-demo-{digest}-t1"
    assert sandbox_run_id("T001 demo", suffix="-t1") != sandbox_run_id(
        "T001-demo", suffix="-t1"
    )
    assert sandbox_run_id("T001@home", suffix="-1") != sandbox_run_id(
        "T001-home", suffix="-1"
    )
    assert sandbox_run_id("任务", prefix="prompt-", suffix="-1").startswith("prompt-task-")


def test_invalid_task_ids_and_bad_affixes_are_rejected() -> None:
    for bad in (None, 42, "", "   ", "T001\n", "T001\x85x"):
        with pytest.raises(ValueError):
            sandbox_run_id(bad)
    with pytest.raises(ValueError):
        sandbox_run_id("T001", prefix="bad prefix")
    with pytest.raises(ValueError):
        sandbox_run_id("T001", suffix="\n")
    with pytest.raises(ValueError):
        sandbox_run_id("T001", prefix=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        sandbox_run_id("T001", suffix=1)  # type: ignore[arg-type]
