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

"""Regression tests for CWD-independent default --config and --report paths."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import run_integration_test as integration  # noqa: E402


def _enter_outside_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    outside = tmp_path / "outside_caller"
    outside.mkdir()
    monkeypatch.chdir(outside)
    return outside


def test_omitted_config_anchors_to_claw_eval_dir_from_outside_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = _enter_outside_dir(tmp_path, monkeypatch)
    # Decoy config under caller CWD must not be picked when --config is omitted.
    (outside / "claw-eval").mkdir()
    (outside / "claw-eval" / "config.yaml").write_text("decoy: true\n", encoding="utf-8")

    monkeypatch.setattr(integration, "_discover_tasks", lambda kind: ["T001"])
    captured: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        integration, "run_native_batch",
        lambda **kw: captured.append(("native", kw["config"])) or {},
    )
    monkeypatch.setattr(
        integration, "run_ce_runner_batch",
        lambda **kw: captured.append(("ce-runner", kw["config"])) or {},
    )
    monkeypatch.setattr(
        sys, "argv", ["integration", "--mode", "both", "--tasks-string", "T001", "--no-pytest"]
    )
    with pytest.raises(SystemExit):
        integration.main()

    expected = str((integration.CLAW_EVAL_DIR / "config.yaml").resolve())
    assert captured == [("native", expected), ("ce-runner", expected)]
    assert expected != str((outside / "claw-eval" / "config.yaml").resolve())


def test_omitted_config_ignores_file_named_claw_eval_in_outside_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = _enter_outside_dir(tmp_path, monkeypatch)
    (outside / "claw-eval").write_text("not a directory\n", encoding="utf-8")
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["integration", "--pytest-only"])

    with pytest.raises(SystemExit) as error:
        integration.main()
    assert error.value.code == 0 and run.call_count == 1


@pytest.mark.parametrize("rel_config", ["custom.yaml", "claw-eval/config.yaml"])
def test_explicit_relative_config_resolves_from_caller_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rel_config: str
) -> None:
    outside = _enter_outside_dir(tmp_path, monkeypatch)
    cfg = outside / rel_config
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("model: custom\n", encoding="utf-8")

    monkeypatch.setattr(integration, "_discover_tasks", lambda kind: ["T001"])
    captured: list[str | None] = []
    monkeypatch.setattr(
        integration, "run_ce_runner_batch",
        lambda **kw: captured.append(kw["config"]) or {},
    )
    monkeypatch.setattr(
        sys, "argv",
        ["integration", "--mode", "ce-runner", "--tasks-string", "T001", "--no-pytest", "--config", rel_config],
    )
    with pytest.raises(SystemExit):
        integration.main()
    assert captured == [str(cfg.resolve())]


def test_cli_relative_report_anchors_to_caller_cwd_before_repo_root_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = _enter_outside_dir(tmp_path, monkeypatch)
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["integration", "--pytest-only", "--report", "./out/pytest.json"])

    with pytest.raises(SystemExit) as error:
        integration.main()
    assert error.value.code == 0 and run.call_count == 1
    cmd = run.call_args.args[0]
    assert run.call_args.kwargs["cwd"] == str(integration._REPO_ROOT)
    assert "--json-report" in cmd
    assert f"--json-report-file={outside / 'out' / 'pytest.json'}" in cmd


def test_run_pytest_direct_anchors_relative_report_and_handles_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = _enter_outside_dir(tmp_path, monkeypatch)
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)

    assert integration._run_pytest(verbose=False, report_file="./out/direct.json") is True
    assert run.call_args.kwargs["cwd"] == str(integration._REPO_ROOT)
    assert f"--json-report-file={outside / 'out' / 'direct.json'}" in run.call_args.args[0]

    run.reset_mock()
    assert integration._run_pytest(verbose=True, report_file=None) is True
    assert not any(arg.startswith("--json-report") for arg in run.call_args.args[0])


@pytest.mark.parametrize(
    "bad_args", [["--config", ""], ["--config", "   "], ["--report", "./out/"], ["--report", "."]]
)
def test_blank_config_and_directory_report_rejected_with_exit_code_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_args: list[str],
) -> None:
    outside = _enter_outside_dir(tmp_path, monkeypatch)
    (outside / "out").mkdir()
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["integration", "--pytest-only", *bad_args])

    with pytest.raises(SystemExit) as error:
        integration.main()
    assert error.value.code == 2 and run.call_count == 0
    assert capsys.readouterr().err


def test_run_pytest_direct_rejects_blank_or_directory_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = _enter_outside_dir(tmp_path, monkeypatch)
    (outside / "out").mkdir()
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)

    for bad_report in ("", "   ", "./out/"):
        with pytest.raises(ValueError, match="--report"):
            integration._run_pytest(verbose=False, report_file=bad_report)
    run.assert_not_called()


def test_relative_report_collision_guard_uses_caller_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    caller = repo / "caller"
    caller.mkdir(parents=True)
    monkeypatch.setattr(integration, "_REPO_ROOT", repo)
    monkeypatch.chdir(caller)

    repo_cfg = repo / "config.yaml"
    repo_cfg.write_text("repo: true\n", encoding="utf-8")
    caller_cfg = caller / "custom.yaml"
    caller_cfg.write_text("caller: true\n", encoding="utf-8")

    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)

    # Same-directory relative --config and --report collide in caller CWD.
    monkeypatch.setattr(
        sys, "argv", ["integration", "--pytest-only", "--config", "custom.yaml", "--report", "custom.yaml"]
    )
    with pytest.raises(SystemExit) as error:
        integration.main()
    assert error.value.code == 2 and run.call_count == 0
    assert "--report" in capsys.readouterr().err

    # Same basename in caller CWD is distinct from repo/config.yaml and anchors to caller CWD.
    monkeypatch.setattr(
        sys, "argv", ["integration", "--pytest-only", "--config", str(repo_cfg), "--report", "config.yaml"]
    )
    with pytest.raises(SystemExit) as error:
        integration.main()
    assert error.value.code == 0 and run.call_count == 1
    assert f"--json-report-file={caller / 'config.yaml'}" in run.call_args.args[0]
    assert repo_cfg.read_text(encoding="utf-8") == "repo: true\n"
