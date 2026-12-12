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

"""Resume must not combine predictions from different adapters."""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.common.models import SWEInstance
from swe_runner.run.execution.orchestrator import Orchestrator


@pytest.mark.parametrize(
    ("file", "data"),
    [
        ("results/A.json", {"instance_id": "A", "agent_name": "cosh"}),
        ("preds.json", {"A": {"model_name_or_path": "cosh"}}),
        ("run_metadata.json", {"agent_name": "cosh"}),
        ("run_metadata.json", {"agent_name": "openclaw", "agent_names": ["openclaw", "cosh"]}),
        ("input-manifests/instance-A--abc/input_manifest.json", {"instance_id": "A", "agent_name": "cosh"}),
    ],
)
@pytest.mark.parametrize("redo", [False, True])
def test_batch_rejects_foreign_output_before_preparation(
    tmp_path: Path, sample_instance: SWEInstance, file: str, data: dict[str, object], redo: bool
) -> None:
    artifact = tmp_path / file
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text(json.dumps(data), encoding="utf-8")
    agent = Mock()
    agent.name = "openclaw"
    agent.prepare_batch.side_effect = AssertionError("unexpected agent preparation")
    cases = [sample_instance.model_copy(update={"instance_id": key}) for key in ("A", "B")]

    with pytest.raises(ValueError, match="--output"):
        Orchestrator(agent, redo=redo).run_batch(cases, tmp_path)

    agent.prepare_batch.assert_not_called()
    assert json.loads(artifact.read_text(encoding="utf-8")) == data


@pytest.mark.parametrize("selection", ["A,B", "B"])
def test_cli_rejects_mixed_output_before_opening_log(tmp_path: Path, selection: str) -> None:
    output = tmp_path / "run"
    output.mkdir()
    (output / "preds.json").write_text('{"A": {"model_name_or_path": "cosh"}}', encoding="utf-8")
    (output / "run_metadata.json").write_text('{"agent_name": "openclaw"}', encoding="utf-8")
    with (
        patch("swe_runner.cli_commands.setup_logging") as setup,
        patch("swe_runner.cli_commands.RunSession") as session,
    ):
        result = CliRunner().invoke(
            app, ["run", "--agent", "openclaw", "--instance-id", selection, "--output", str(tmp_path)]
        )

    assert result.exit_code == 1
    assert "--output" in result.output
    setup.assert_not_called()
    session.assert_not_called()


def test_legacy_result_without_agent_still_counts_as_attempted(tmp_path: Path, sample_instance: SWEInstance) -> None:
    results = tmp_path / "results"
    results.mkdir()
    (results / "A.json").write_text('{"instance_id": "A"}', encoding="utf-8")
    agent = Mock()
    agent.name = "openclaw"
    case = sample_instance.model_copy(update={"instance_id": "A"})

    assert Orchestrator(agent).run_batch([case], tmp_path) == []
    agent.prepare_batch.assert_not_called()
