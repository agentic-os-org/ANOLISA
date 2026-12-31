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

"""Repository coverage and round trips through the runner's ID file format."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.cli_commands import _read_instance_list
from swe_runner.common.models import DatasetConfig
from swe_runner.run.dataset import load_dataset


def _row(case: str, repo: str) -> dict[str, str]:
    return dict(
        instance_id=case,
        repo=repo,
        version="1",
        base_commit="a" * 40,
        problem_statement="example",
        patch="",
        test_patch="",
    )


def _sample(tmp_path: Path, rows: list[dict[str, str]], count: int, name: str, seed: int = 0) -> list[str]:
    dataset = tmp_path / f"{name}.json"
    dataset.write_text(json.dumps(rows), encoding="utf-8")
    output = tmp_path / f"{name}.txt"
    result = CliRunner().invoke(
        app,
        ["sample-cases", "--subset", str(dataset), "--count", str(count), "--seed", str(seed), "--output", str(output)],
    )
    assert result.exit_code == 0, result.output
    ids = _read_instance_list(output)
    assert output.read_bytes() == "".join(f"{case}\n" for case in ids).encode()
    selected = load_dataset(DatasetConfig(subset=str(dataset), split="test", instance_ids=ids))
    assert [case.instance_id for case in selected] == [row["instance_id"] for row in rows if row["instance_id"] in ids]
    return ids


def test_sample_rotates_by_repo_and_skips_exhausted_groups(tmp_path: Path) -> None:
    rows = [_row(f"case-{i}", repo) for i, repo in enumerate("aaaaaaabbbc")]
    rows.append(_row("team/例,12", "a"))
    repos = {row["instance_id"]: row["repo"] for row in rows}
    full = _sample(tmp_path, rows, 12, "all")
    assert set(full) == set(repos)
    assert {repos[case] for case in full[:3]} == {"a", "b", "c"}
    for start in (3, 5):
        assert {repos[case] for case in full[start : start + 2]} == {"a", "b"}
    assert all(repos[case] == "a" for case in full[7:])
    assert _sample(tmp_path, rows[::-1], 5, "smoke") == full[:5]
    assert _sample(tmp_path, rows, 2, "tiny") == full[:2]
    assert _sample(tmp_path, rows, 12, "other", seed=42) != full


@pytest.mark.parametrize(
    ("rows", "count", "error"),
    [
        ([_row("case", "a")], 2, "available"),
        ([_row("case", "a"), _row("case", "b")], 1, "Duplicate"),
        ([_row("case", " ")], 1, "repo"),
        ([_row("#ignored", "a")], 1, "--instances-file"),
        ([_row("\ufeffbom", "a")], 1, "--instances-file"),
        ([_row("wrapped\u2028id", "a")], 1, "--instances-file"),
        ([_row(" padded", "a")], 1, "instance_id"),
    ],
)
def test_bad_sample_does_not_publish_a_list(tmp_path: Path, rows: list[dict[str, str]], count: int, error: str) -> None:
    dataset = tmp_path / "cases.jsonl"
    dataset.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    output = tmp_path / "cases.txt"
    result = CliRunner().invoke(
        app, ["sample-cases", "--subset", str(dataset), "--count", str(count), "--output", str(output)]
    )
    assert result.exit_code == 1, result.output
    assert error in result.output
    assert not output.exists()


def test_sample_never_overwrites_dataset_or_list(tmp_path: Path) -> None:
    dataset = tmp_path / "cases.json"
    dataset.write_text(json.dumps([_row("one", "a")]), encoding="utf-8")
    previous = tmp_path / "previous.txt"
    previous.write_bytes(b"prior\n")
    for path in (dataset, previous):
        original = path.read_bytes()
        result = CliRunner().invoke(
            app, ["sample-cases", "--subset", str(dataset), "--count", "1", "--output", str(path)]
        )
        assert result.exit_code == 1, result.output
        assert path.read_bytes() == original
