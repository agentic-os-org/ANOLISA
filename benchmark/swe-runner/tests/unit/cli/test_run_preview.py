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

"""Exercise the run preview through the same filters and saved data as a batch."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app


def _preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ids: list[str], *args: str, status: int = 0) -> str:
    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("a preview must stop before logging or agent initialization")

    monkeypatch.setattr("swe_runner.cli_commands.setup_logging", unexpected)
    monkeypatch.setattr("swe_runner.run.session.get_agent", unexpected)
    monkeypatch.setattr("swe_runner.run.session.check_agent_environment", unexpected)
    rows = [
        {
            "instance_id": key,
            "repo": "org/project",
            "version": "1",
            "base_commit": "a" * 40,
            "problem_statement": "problem",
            "patch": "",
            "test_patch": "",
        }
        for key in ids
    ]
    monkeypatch.setattr("swe_runner.run.dataset._load_split", lambda path, split: rows)
    output = tmp_path / "out"
    result = CliRunner().invoke(app, ["run", "-a", "cosh", "--dry-run", "-o", str(output), *args])
    assert result.exit_code == status, (result.output, result.exception)
    return result.stdout


def _save(tmp_path: Path, key: str, **extra: object) -> Path:
    target = tmp_path / "out" / "run" / "results" / f"{key}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"instance_id": key, "agent_name": "cosh", **extra}), encoding="utf-8")
    return target


@pytest.mark.parametrize(
    ("args", "pending", "skipped"),
    [
        ([], ["new"], ["done", "fail"]),
        (["--retry-failed"], ["new", "fail"], ["done"]),
        (["--redo"], ["done", "new", "fail"], []),
    ],
)
def test_preview_filters_before_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], pending: list[str], skipped: list[str]
) -> None:
    _save(tmp_path, "done", success=True)
    _save(tmp_path, "fail", success=False)
    _save(tmp_path, "other", success=True)
    ids = ["ignored", "first", "done", "new", "fail", "last"]
    selected = tmp_path / "selection.txt"
    selected.write_text("fail\nnew\ndone\nfirst\nignored\n", encoding="utf-8")
    files = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    output = _preview(
        tmp_path, monkeypatch, ids, "--instances-file", str(selected), "--filter", "^[^i]", "--slice", "1:", *args
    )
    assert json.loads(output) == {"selected_count": 3, "pending_ids": pending, "skipped_ids": skipped}
    assert files == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


def test_preview_keeps_literal_ids_and_creates_no_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = ["group/case", "[bold]样例:star:" + "x" * 100]
    assert json.loads(_preview(tmp_path, monkeypatch, ids))["pending_ids"] == ids
    assert not (tmp_path / "out").exists()


def test_preview_distinguishes_no_matches_from_all_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _save(tmp_path, "done", success=True)
    empty = json.loads(_preview(tmp_path, monkeypatch, ["done"], "--filter", "absent"))
    assert empty == {"selected_count": 0, "pending_ids": [], "skipped_ids": []}
    assert json.loads(_preview(tmp_path, monkeypatch, ["done"])) == {
        "selected_count": 1,
        "pending_ids": [],
        "skipped_ids": ["done"],
    }


def test_preview_checks_reuse_and_agent_even_on_redo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _save(tmp_path, "old", success=True, row_sha256="stale")
    assert "dataset row differs" in _preview(tmp_path, monkeypatch, ["old"], status=1)
    assert json.loads(_preview(tmp_path, monkeypatch, ["old"], "--redo"))["pending_ids"] == ["old"]
    _save(tmp_path, "other", success=True, agent_name="openclaw")
    assert "openclaw" in _preview(tmp_path, monkeypatch, ["old"], "--redo", status=1)


def test_preview_rejects_ambiguous_batches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "Duplicate instance IDs" in _preview(tmp_path, monkeypatch, ["a", "a"], status=1)
    assert "Conflicting result paths" in _preview(tmp_path, monkeypatch, ["a", "a.json/b"], status=1)
    assert "mutually exclusive" in _preview(tmp_path, monkeypatch, ["a"], "--redo", "--retry-failed", status=1)
    assert not (tmp_path / "out").exists()
