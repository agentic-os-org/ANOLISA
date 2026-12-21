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

"""Exercise the patch bytes that actually leave the runner in preds.json."""

import json
import subprocess
from pathlib import Path

import pytest

from swe_runner.common.models import Prediction
from swe_runner.run.io.output_store import RunOutputStore
from swe_runner.run.workspace.patches import extract_patch


def git(repo: Path, *args: str, payload: bytes | None = None) -> bytes:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        input=payload,
        capture_output=True,
        check=True,
    )
    return completed.stdout


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "--quiet")
    git(repo, "config", "user.name", "Patch test")
    git(repo, "config", "user.email", "patch@example.org")
    git(repo, "config", "core.autocrlf", "false")
    # Mark the files as unnormalized text in every checkout of this revision.
    (repo / ".gitattributes").write_bytes(b"*.py -text\n")
    return repo


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"start\r\nold\r\nend\r\n", b"start\r\nnew\r\nend\r\n"),
        (b"start\nold\r\nend", b"start\nnew\r\nend"),
        (b"a\rb\nold\n", b"a\rb\nnew\n"),
        (b"old\n", b"new\n"),
        (b"one\ntwo\nthree\nfour\n", b"one\ntwo\ninserted\nthree\nfour\n"),
        (None, b"new\r\nmodule\r\n"),
    ],
    ids=["crlf", "mixed-without-final-newline", "literal-cr", "lf-control", "insert-in-middle", "new-crlf-file"],
)
@pytest.mark.parametrize("diff_context", [None, "0"], ids=["default", "zero-context"])
def test_saved_prediction_applies_byte_for_byte(
    repository: Path, tmp_path: Path, before: bytes | None, after: bytes, diff_context: str | None
) -> None:
    if diff_context is not None:
        git(repository, "config", "diff.context", diff_context)
    target = repository / "module.py"
    if before is not None:
        target.write_bytes(before)
    git(repository, "add", ".")
    git(repository, "commit", "--quiet", "-m", "base")
    base = git(repository, "rev-parse", "HEAD").decode().strip()

    target.write_bytes(after)
    (repository / "notes.md").write_bytes(b"local notes\r\n")
    patch = extract_patch(repository, instance_id="case-a", base_revision=base)
    assert patch is not None

    store = RunOutputStore(tmp_path / "output")
    store.write_prediction(Prediction(instance_id="case-a", model_name_or_path="demo", model_patch=patch))
    prediction = json.loads(store.predictions_path.read_bytes())["case-a"]
    submitted = prediction["model_patch"].encode("utf-8")

    checkout = tmp_path / "evaluation"
    git(repository, "worktree", "add", "--quiet", "--detach", str(checkout), base)
    git(checkout, "apply", "--whitespace=nowarn", "-", payload=submitted)
    assert (checkout / "module.py").read_bytes() == after
    assert not (checkout / "notes.md").exists()
