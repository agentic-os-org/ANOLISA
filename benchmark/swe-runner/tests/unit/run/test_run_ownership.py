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

"""Exercise competing run commands at the prediction publication boundary."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.common.models import AgentResult, InstanceResult, Prediction, SWEInstance
from swe_runner.run.execution.orchestrator import Orchestrator
from swe_runner.run.io.output_store import RunOutputStore
from swe_runner.run.io.run_metadata import RunMetadataSnapshot


def _run(output: Path, name: str, *flags: str) -> tuple[int, str]:
    """Use the real CLI, resume scan, worker pool and result files without Docker."""
    case = SWEInstance(
        instance_id=name,
        repo="owner/project",
        version="1",
        base_commit="abc123",
        problem_statement="Fix it",
        patch="",
        test_patch="",
    )
    agent = Mock()
    agent.name = "cosh"

    def save(instance: SWEInstance, directory: Path) -> InstanceResult:
        diff = f"change for {instance.instance_id}"
        result = InstanceResult(
            instance=instance,
            success=True,
            prediction=Prediction(instance_id=name, model_name_or_path="cosh", model_patch=diff),
            agent_result=AgentResult(success=True, raw_output="ok", patch=diff, duration_seconds=1),
        )
        RunOutputStore(directory).save_instance_result(result)
        return result

    with (
        patch("swe_runner.run.session.get_agent", return_value=agent),
        patch("swe_runner.run.session.check_agent_environment"),
        patch("swe_runner.run.session.load_dataset", return_value=[case]),
        patch.object(Orchestrator, "run_single", side_effect=save),
    ):
        result = CliRunner().invoke(
            app, ["run", "--agent", "cosh", "--output", str(output), *flags], catch_exceptions=False
        )
    return result.exit_code, result.output


def _other_process(root: Path, *flags: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(sys.path)
    return subprocess.run(
        [sys.executable, __file__, str(root), *flags], capture_output=True, text=True, timeout=30, env=env
    )


if __name__ == "__main__":
    code, message = _run(Path(sys.argv[1]), "second", *sys.argv[2:])
    print(message)
    raise SystemExit(code)


@pytest.mark.parametrize("flags", [(), ("--redo",), ("--retry-failed",)])
def test_second_process_cannot_lose_a_saved_patch(tmp_path: Path, flags: tuple[str, ...]) -> None:
    run = tmp_path / "run"
    predictions = run / "preds.json"
    real_replace = os.replace
    other = []
    log = run / "swe-runner.run.log"

    def compete(src: Path, dst: Path) -> None:
        if dst == predictions:
            # A has already loaded predictions. B can still see an empty run.
            log.write_text("first run", encoding="utf-8")
            other.append(_other_process(tmp_path, *flags))
        real_replace(src, dst)

    with (
        patch("swe_runner.cli_commands.setup_logging"),
        patch("swe_runner.run.io.output_store.os.replace", side_effect=compete),
    ):
        assert _run(tmp_path, "first")[0] == 0
    assert len(other) == 1
    saved = json.loads(predictions.read_bytes())
    results = {p.stem for p in (run / "results").glob("*.json")}
    assert set(saved) == results == {"first"}
    assert other[0].returncode == 1 and "--output" in other[0].stdout
    assert log.read_text(encoding="utf-8") == "first run"
    assert json.loads((run / "run_metadata.json").read_bytes())["instance_ids"] == ["first"]

    # The same CLI can resume once the first session has published its report.
    resumed = _other_process(tmp_path, *flags)
    assert resumed.returncode == 0, resumed.stderr
    merged = json.loads(predictions.read_bytes())
    assert set(merged) == {"first", "second"}
    assert merged["first"] == saved["first"]
    assert merged["second"]["model_patch"] == "change for second"


@pytest.mark.parametrize("stage", ["setup_logging", "execute", "report"])
def test_owner_released_on_abort(tmp_path: Path, stage: str) -> None:
    target = {
        "setup_logging": "swe_runner.cli_commands.setup_logging",
        "execute": "swe_runner.run.session.RunSession.execute",
        "report": "swe_runner.run.io.output_store.RunOutputStore.write_run_metadata",
    }[stage]
    with (
        patch("swe_runner.cli_commands.setup_logging"),
        patch(target, side_effect=OSError("interrupted")),
        pytest.raises(OSError, match="interrupted"),
    ):
        _run(tmp_path, "first")
    with patch("swe_runner.cli_commands.setup_logging"):
        assert _run(tmp_path, "second")[0] == 0


def test_final_metadata_is_covered_and_other_outputs_can_run(tmp_path: Path) -> None:
    publish = RunOutputStore.write_run_metadata

    def before_report(store: RunOutputStore, snapshot: RunMetadataSnapshot) -> Path:
        busy = _other_process(tmp_path)
        assert busy.returncode == 1 and "--output" in busy.stdout
        independent = _other_process(tmp_path / "separate")
        assert independent.returncode == 0, independent.stderr
        return publish(store, snapshot)

    with (
        patch("swe_runner.cli_commands.setup_logging"),
        patch.object(RunOutputStore, "write_run_metadata", before_report),
    ):
        assert _run(tmp_path, "first")[0] == 0
    assert (tmp_path / "separate/run/results/second.json").is_file()


def test_competing_run_cannot_log_through_alias(tmp_path: Path) -> None:
    root = tmp_path / "out"
    alias = tmp_path / "alias"
    root.mkdir()
    try:
        alias.symlink_to(root, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")

    def start_logging(*args: object, **kwargs: object) -> None:
        rival = _other_process(alias)
        assert rival.returncode == 1 and "--output" in rival.stdout

    with patch("swe_runner.cli_commands.setup_logging", side_effect=start_logging):
        assert _run(root, "first")[0] == 0
    assert not (root / "run/results/second.json").exists()
