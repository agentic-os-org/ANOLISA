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

"""Parallel mock-service startup rejects negative port offsets before spawning."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from ce_runner import parallel


def _write_task(tmp_path: Path) -> Path:
    task_path = tmp_path / "tasks" / "T001" / "task.yaml"
    task_path.parent.mkdir(parents=True, exist_ok=True)
    task_path.write_text(
        yaml.safe_dump(
            {
                "task_id": "T001",
                "services": [
                    {
                        "name": "svc",
                        "port": 9100,
                        "command": "python server.py",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return task_path


@pytest.mark.parametrize("offset", [-1, -50])
def test_start_rejects_negative_port_offset_before_spawn(
    tmp_path: Path, offset: int
) -> None:
    path = _write_task(tmp_path)
    with patch("ce_runner.parallel.subprocess.Popen") as popen:
        with pytest.raises(ValueError, match="port_offset"):
            parallel.start_mock_services_with_offset(str(path), str(path.parent), offset)
    popen.assert_not_called()
