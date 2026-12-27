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

"""Path validation regression tests for evaluation and run I/O APIs."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents import PreparedAgentRun
from swe_runner.common.models import AgentConfig, Settings, SWEInstance
from swe_runner.common.path_validation import resolve_file_path, resolve_io_path
from swe_runner.evaluation import EvalReport, run_evaluation, save_report_json
from swe_runner.evaluation.service import _ensure_docker_host_for_rootless_context
from swe_runner.run.io.input_manifest import write_input_manifest
from swe_runner.run.io.manifest_records import directory_tree_record, file_record, redacted_json_file
from swe_runner.run.io.output_store import RunOutputStore, load_run_metadata

_INVALID_PATHS: tuple[str, ...] = ("", "   ", "bad\x00p", "bad\np", "bad\x7fp", "bad\u0085p")


def _set_home_env(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    for key in ("USERPROFILE", "HOMEPATH") if os.name == "nt" else ("HOME",):
        monkeypatch.setenv(key, value)


def _sample_report() -> EvalReport:
    return EvalReport(
        total_instances=0, resolved_full=0, resolved_partial=0, resolved_no=0,
        patch_failed=0, error_count=0, resolution_rate=0.0, instance_results=[],
        run_id="eval-path-test", dataset_name="sample", evaluated_at="2026-12-25T00:00:00Z",
    )


def test_run_evaluation_validates_paths_before_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_home_env(monkeypatch, "   ")
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    preds = tmp_path / "preds.json"
    preds.write_text(json.dumps({"i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "d"}}))
    out_dir = tmp_path / "never-created"

    bad_preds: tuple[Path | str, ...] = (*_INVALID_PATHS, "~/preds.json", tmp_path, blocker / "preds.json")
    bad_outputs: tuple[Path | str, ...] = (*_INVALID_PATHS, "~/eval-out", blocker, blocker / "nested")
    with patch("swe_runner.evaluation.service._load_normalized_predictions") as load_mock:
        for bad in bad_preds:
            with pytest.raises(ValueError):
                run_evaluation(bad, out_dir)
        for bad in bad_outputs:
            with pytest.raises(ValueError):
                run_evaluation(preds, bad)
        load_mock.assert_not_called()
    assert not out_dir.exists()


def test_rootless_probe_and_report_path_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "   ")
    (tmp_path / ".docker").mkdir()
    (tmp_path / ".docker" / "config.json").write_text(json.dumps({"currentContext": "rootless"}), encoding="utf-8")
    sock = tmp_path / "docker.sock"
    sock.touch()

    _ensure_docker_host_for_rootless_context(rootless_socket=sock)
    _ensure_docker_host_for_rootless_context(docker_config="~/config.json", rootless_socket=sock)
    _ensure_docker_host_for_rootless_context(docker_config="bad\u0085.json", rootless_socket=sock)
    assert "DOCKER_HOST" not in os.environ

    blocker = tmp_path / "file.txt"
    blocker.write_text("x", encoding="utf-8")
    bad_dirs: tuple[Path | str, ...] = (*_INVALID_PATHS, "~/reports", blocker, blocker / "child")
    for bad in bad_dirs:
        with pytest.raises(ValueError):
            save_report_json(_sample_report(), bad)

    anchored = save_report_json(_sample_report(), "./~/reports")
    assert anchored == tmp_path / "~" / "reports" / "eval_report.json" and anchored.is_file()
    assert str(resolve_io_path(" dir with spaces ", label="output_dir")) == " dir with spaces "

    monkeypatch.setattr("swe_runner.common.path_validation.os.sep", "/")
    monkeypatch.setattr("swe_runner.common.path_validation.os.altsep", None)
    with pytest.raises(ValueError, match="file path"):
        resolve_file_path("preds.json/", label="preds_path")
    literal_bs = resolve_file_path("preds.json\\", label="preds_path")
    assert literal_bs == Path("preds.json\\")
    if os.name != "nt":
        assert str(literal_bs) == "preds.json\\"


def test_run_io_apis_validate_paths_before_disk_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "")
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    prepared = PreparedAgentRun(
        instance=SWEInstance(
            instance_id="demo__1", repo="o/r", version="1", base_commit="a",
            problem_statement="p", patch="", test_patch="",
        ),
        settings=Settings(agent=AgentConfig(name="cosh")), work_dir=tmp_path,
        base_revision="a", prompt="p", timeout=60, max_turns=1,
    )

    bad_dirs: tuple[Path | str, ...] = (*_INVALID_PATHS, "~/run-out", blocker, blocker / "child")
    for bad in bad_dirs:
        with pytest.raises(ValueError):
            RunOutputStore(bad)
        with patch("swe_runner.run.io.input_manifest.build_input_manifest") as build_mock:
            with pytest.raises(ValueError):
                write_input_manifest(bad, agent_name="cosh", prepared=prepared)
            build_mock.assert_not_called()

    bad_files: tuple[Path | str, ...] = (*_INVALID_PATHS, "~/meta.json", tmp_path, blocker / "meta.json")
    for bad_file in bad_files:
        with pytest.raises(ValueError):
            load_run_metadata(bad_file)
    for bad_record in (*_INVALID_PATHS, "~/file.json"):
        for fn in (file_record, directory_tree_record, redacted_json_file):
            with pytest.raises(ValueError):
                fn(bad_record)

    assert RunOutputStore("./~/run-out").output_dir == tmp_path / "~" / "run-out"
    assert file_record(None) == {"path": None, "exists": False}
    assert directory_tree_record(None) == {"path": None, "exists": False}
    assert redacted_json_file(None) is None
