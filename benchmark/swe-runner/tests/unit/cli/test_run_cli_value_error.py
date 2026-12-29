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

from typer.testing import CliRunner

from swe_runner.cli import app


def test_run_cli_handles_value_error_on_broken_subset_symlink(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.symlink_to(tmp_path / "missing.json")
    out_dir = tmp_path / "out"
    runner = CliRunner()
    with patch("swe_runner.run.session.check_agent_environment", return_value=None):
        result = runner.invoke(
            app,
            ["run", "--agent", "cosh", "--subset", str(broken), "--output", str(out_dir)],
        )
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Error: " in result.output
    assert "broken symlink" in result.output
