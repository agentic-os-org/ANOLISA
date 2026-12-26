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

"""Launch-error classification for the cosh adapter."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from swe_runner.agents import AgentNotFoundError
from swe_runner.agents.cosh.adapter import CoshAdapter
from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.common.models import AgentConfig, Settings, SWEInstance


def _helpers():
    from swe_runner.agents.cosh.adapter import _cosh_exists, _is_missing_work_dir

    return _cosh_exists, _is_missing_work_dir


def _deny(*args: object, **kwargs: object) -> bool:
    raise PermissionError(13, "Permission denied")


def _prepared(work_dir: Path) -> PreparedAgentRun:
    instance = SWEInstance(
        instance_id="launch-error-case", repo="example/repo", version="1",
        base_commit="abc123", problem_statement="Fix it", patch="", test_patch="",
    )
    settings = Settings(agent=AgentConfig(name="cosh", timeout=60, step_limit=0))
    return PreparedAgentRun(
        instance=instance, settings=settings, work_dir=work_dir, prompt="fix the bug", timeout=60, max_turns=0,
    )


def _work_dir_shapes(tmp_path: Path) -> list[Path]:
    file_path = tmp_path / "work-file"
    file_path.write_text("not a directory", encoding="utf-8")
    return [tmp_path / "missing-work-dir", file_path, file_path / "child"]


def test_run_missing_or_file_work_dir_reports_working_directory(tmp_path: Path) -> None:
    for work_dir in _work_dir_shapes(tmp_path):
        with pytest.raises(FileNotFoundError) as caught:
            CoshAdapter(cosh_path=sys.executable).run(_prepared(work_dir))
        assert not isinstance(caught.value, AgentNotFoundError)
        assert str(caught.value) == f"Agent working directory does not exist: {work_dir}"


def test_run_malformed_work_dir_keeps_validation_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must not contain control characters"):
        CoshAdapter(cosh_path=sys.executable).run(_prepared(tmp_path / "invalid\nname"))


def test_run_missing_or_unusable_cosh_reports_agent_not_found(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    non_executable = tmp_path / "cosh-file"
    non_executable.write_text("not executable", encoding="utf-8")
    cosh_dir = tmp_path / "cosh-dir"
    cosh_dir.mkdir()
    for cosh_path in (tmp_path / "missing-cosh", blocker / "cosh", non_executable, cosh_dir):
        with pytest.raises(AgentNotFoundError) as caught:
            CoshAdapter(cosh_path=str(cosh_path)).run(_prepared(work_dir))
        assert str(caught.value) == f"'{cosh_path}' not found in PATH"


def test_run_missing_cosh_does_not_raise_path_probe_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.setattr(Path, "is_file", _deny)
    monkeypatch.setattr("shutil.which", lambda path: None)
    with pytest.raises(AgentNotFoundError, match="not found in PATH"):
        CoshAdapter(cosh_path=str(tmp_path / "missing-cosh")).run(_prepared(work_dir))


def test_run_missing_work_dir_does_not_raise_path_probe_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "is_file", _deny)
    monkeypatch.setattr(Path, "is_dir", _deny)
    for work_dir in _work_dir_shapes(tmp_path):
        with pytest.raises(FileNotFoundError, match="working directory"):
            CoshAdapter(cosh_path=sys.executable).run(_prepared(work_dir))


def test_probe_errors_are_treated_as_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    cosh_exists, is_missing_work_dir = _helpers()
    assert cosh_exists("cosh\x00") is False

    monkeypatch.setattr(os.path, "isfile", _deny)
    monkeypatch.setattr(os.path, "isdir", _deny)
    monkeypatch.setattr("shutil.which", lambda path: None)
    assert cosh_exists("/missing/cosh") is False
    exc = FileNotFoundError(2, "No such file", "/tmp/work")
    assert is_missing_work_dir(exc, Path("/tmp/work"), "/missing/cosh") is True
    assert is_missing_work_dir(FileNotFoundError(2, "No such file", None), Path("/tmp/work"), "/missing/cosh") is False

    def raise_value_error(path: str) -> str:
        raise ValueError("embedded null")

    monkeypatch.setattr(os.path, "isfile", lambda path: False)
    monkeypatch.setattr("shutil.which", raise_value_error)
    assert cosh_exists("cosh") is False

    monkeypatch.setattr(os.path, "isfile", lambda path: True)
    monkeypatch.setattr(os.path, "isdir", _deny)
    assert is_missing_work_dir(FileNotFoundError(2, "No such file", None), Path("/tmp/work"), "/tmp/cosh") is True


def test_is_missing_work_dir_ignores_non_path_filenames(monkeypatch: pytest.MonkeyPatch) -> None:
    _, is_missing_work_dir = _helpers()
    monkeypatch.setattr(os.path, "isfile", lambda path: True)
    monkeypatch.setattr(os.path, "isdir", lambda path: False)
    for filename in (b"/tmp/work", 7):
        exc = FileNotFoundError(2, "No such file")
        exc.filename = filename
        assert is_missing_work_dir(exc, Path("/tmp/work"), "/tmp/cosh") is True


@pytest.mark.parametrize(
    ("exc", "cosh_exists", "work_dir_exists", "expected"),
    [
        (NotADirectoryError(20, "Not a directory", "/tmp/work"), True, False, True),
        (FileNotFoundError(2, "No such file", "/tmp/work"), True, False, True),
        (NotADirectoryError(20, "Not a directory", None), True, False, True),
        (FileNotFoundError(2, "No such file", "/tmp/cosh"), True, False, True),
        (FileNotFoundError(2, "No such file", "/tmp/cosh"), True, True, False),
        (FileNotFoundError(2, "No such file", "/tmp/cosh"), False, True, False),
        (FileNotFoundError(2, "No such file", "/tmp/work"), False, True, True),
        (FileNotFoundError(2, "No such file", None), False, False, False),
    ],
)
def test_is_missing_work_dir_classifies_launch_errors(
    exc: OSError,
    cosh_exists: bool,
    work_dir_exists: bool,
    expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, is_missing_work_dir = _helpers()
    monkeypatch.setattr(os.path, "isfile", lambda path: cosh_exists)
    monkeypatch.setattr(os.path, "isdir", lambda path: work_dir_exists)
    monkeypatch.setattr("shutil.which", lambda path: None)
    assert is_missing_work_dir(exc, Path("/tmp/work"), "/tmp/cosh") is expected


def test_is_missing_work_dir_probes_cosh_path(monkeypatch: pytest.MonkeyPatch) -> None:
    _, is_missing_work_dir = _helpers()
    seen: list[str] = []
    monkeypatch.setattr(os.path, "isfile", lambda path: seen.append(path) or path == "./cosh")
    monkeypatch.setattr(os.path, "isdir", lambda path: False)
    monkeypatch.setattr("shutil.which", lambda path: "/usr/local/bin/cosh" if path == "cosh" else None)
    exc = FileNotFoundError(2, "No such file", "/usr/local/bin/cosh")
    assert is_missing_work_dir(exc, Path("/tmp/work"), "cosh") is True
    assert is_missing_work_dir(FileNotFoundError(2, "No such file", None), Path("/tmp/work"), "./cosh") is True
    assert seen == ["cosh", "./cosh"]


def test_run_missing_work_dir_and_missing_cosh_precedence(tmp_path: Path) -> None:
    expected = AgentNotFoundError if os.name == "nt" else FileNotFoundError
    with pytest.raises(expected, match="not found in PATH|working directory"):
        CoshAdapter(cosh_path=str(tmp_path / "missing-cosh")).run(_prepared(tmp_path / "missing-work-dir"))
