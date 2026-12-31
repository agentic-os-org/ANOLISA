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

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from ce_runner import agent


@pytest.mark.parametrize(
    "payload",
    [
        {"task_id": "t1", "prompt": None},
        {"task_id": "t2", "prompt": {"text": None, "attachments": None}},
    ],
)
def test_run_agent_handles_null_prompt_and_attachments(
    tmp_path: Path, payload: dict
) -> None:
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text(yaml.safe_dump(payload), encoding="utf-8")

    with patch.object(agent, "_clear_agent_error", side_effect=RuntimeError("stop")):
        with pytest.raises(RuntimeError, match="stop"):
            agent.run_agent("sess-1", str(task_yaml), timeout=10)
