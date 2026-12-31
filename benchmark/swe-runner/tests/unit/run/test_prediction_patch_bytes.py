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
import os
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from swe_runner.agents import PreparedAgentRun
from swe_runner.common.models import AgentResult, Prediction, Settings, SWEInstance
from swe_runner.run.execution.finalization import finalize_instance_result
from swe_runner.run.io.output_store import RunOutputStore
from swe_runner.run.workspace.git import get_git_revision, get_git_status_porcelain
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

    checkout = _apply_saved_prediction(repository, tmp_path, base, patch)
    assert (checkout / "module.py").read_bytes() == after
    assert not (checkout / "notes.md").exists()


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("GIT_LITERAL_PATHSPECS", "1"),
        ("GIT_ICASE_PATHSPECS", "1"),
        ("GIT_DIFF_OPTS", "--unified=0"),
    ],
)
def test_saved_prediction_ignores_git_overrides(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    source = Path("pkg/Build/plan.py")
    (repository / source.parent).mkdir(parents=True)
    (repository / source).write_bytes(b"one\ntwo\nthree\nfour\n")
    (repository / "tests").mkdir()
    (repository / "tests/check.py").write_bytes(b"original\n")
    git(repository, "add", ".")
    git(repository, "commit", "--quiet", "-m", "base")
    base = git(repository, "rev-parse", "HEAD").decode().strip()

    after = b"one\ntwo\ninserted\nthree\nfour\n"
    (repository / source).write_bytes(after)
    (repository / "tests/check.py").write_bytes(b"modified\n")
    (repository / "pkg/notes.md").write_bytes(b"notes\n")
    with monkeypatch.context() as environment:
        environment.setenv(variable, value)
        patch = extract_patch(repository, instance_id="case-a", base_revision=base)
        assert os.environ[variable] == value

    assert patch is not None
    checkout = _apply_saved_prediction(repository, tmp_path, base, patch)
    assert (checkout / source).read_bytes() == after
    assert (checkout / "tests/check.py").read_bytes() == b"original\n"
    assert not (checkout / "pkg/notes.md").exists()


@pytest.mark.parametrize("override", ["repository", "worktree", "index"])
def test_saved_prediction_uses_the_selected_worktree(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: str
) -> None:
    (repository / "module.py").write_bytes(b"old\n")
    git(repository, "add", ".")
    git(repository, "commit", "--quiet", "-m", "base")
    base = git(repository, "rev-parse", "HEAD").decode().strip()
    workspace = tmp_path / "task"
    git(repository, "worktree", "add", "--quiet", "--detach", str(workspace), base)
    (workspace / "module.py").write_bytes(b"task edit\n")

    # The caller has its own HEAD, staged content and an unstaged change.
    git(repository, "commit", "--quiet", "--allow-empty", "-m", "caller")
    (repository / "caller.py").write_bytes(b"staged\n")
    git(repository, "add", "caller.py")
    (repository / "module.py").write_bytes(b"caller edit\n")
    index = repository / ".git" / "index"
    original = index.read_bytes()
    overrides = {
        "repository": {"GIT_DIR": repository / ".git", "GIT_WORK_TREE": repository},
        "worktree": {"GIT_WORK_TREE": repository},
        "index": {"GIT_INDEX_FILE": index},
    }[override]
    with monkeypatch.context() as environment:
        for key, path in overrides.items():
            environment.setenv(key, str(path))
        revision = get_git_revision(workspace)
        status = get_git_status_porcelain(workspace)
        patch = extract_patch(workspace, instance_id="case-a", base_revision=revision)
        assert all(os.environ[key] == str(path) for key, path in overrides.items())

    assert index.read_bytes() == original
    assert revision == base
    assert status == " M module.py"
    assert patch is not None
    checkout = _apply_saved_prediction(repository, tmp_path, base, patch)
    assert (checkout / "module.py").read_bytes() == b"task edit\n"
    assert not (checkout / "caller.py").exists()


def _apply_saved_prediction(repository: Path, tmp_path: Path, base: str, patch: str) -> Path:
    store = RunOutputStore(tmp_path / "output")
    store.write_prediction(Prediction(instance_id="case-a", model_name_or_path="demo", model_patch=patch))
    prediction = json.loads(store.predictions_path.read_bytes())["case-a"]
    submitted = prediction["model_patch"].encode("utf-8")

    checkout = tmp_path / "evaluation"
    git(repository, "worktree", "add", "--quiet", "--detach", str(checkout), base)
    git(checkout, "apply", "--whitespace=nowarn", "-", payload=submitted)
    return checkout


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (None, b"# coding: latin-1\nname = 'caf\xe9'\n"),
        (b"name = 'old'\n", b"name = 'caf\xe9'\n"),
        (b"name = 'caf\xe9'\n", b"name = 'new'\n"),
    ],
    ids=["new-file", "invalid-addition", "invalid-removal"],
)
def test_non_utf8_diff_fails_the_whole_prediction(
    repository: Path, sample_instance: SWEInstance, before: bytes | None, after: bytes
) -> None:
    target = repository / "module.py"
    if before is not None:
        target.write_bytes(before)
    git(repository, "add", ".")
    git(repository, "commit", "--quiet", "-m", "base")
    target.write_bytes(after)
    (repository / "other.py").write_bytes(b"valid = True\n")
    cleanup = Mock()
    prepared = PreparedAgentRun(
        instance=sample_instance,
        settings=Settings(),
        work_dir=repository,
        prompt="Fix it",
        timeout=1200,
        max_turns=0,
        base_revision="HEAD",
        cleanup_callbacks=[cleanup],
    )
    result = finalize_instance_result(
        agent_name="demo",
        prepared=prepared,
        agent_result=AgentResult(raw_output="ok", patch=None, success=True, duration_seconds=1.0),
    )

    assert not result.success
    assert result.prediction is None
    assert result.agent_result.patch is None
    assert "non-UTF-8 bytes in Git diff at line" in (result.agent_result.error or "")
    cleanup.assert_called_once_with()


def test_filtered_bytes_do_not_reject_a_literal_replacement_character(repository: Path) -> None:
    git(repository, "add", ".")
    git(repository, "commit", "--quiet", "-m", "base")
    (repository / "repro.py").write_bytes(b"# caf\xe9\n")
    (repository / "image.bin").write_bytes(b"\x00\xff")
    (repository / "module.py").write_bytes("name = '\ufffd'\r\n".encode())

    patch = extract_patch(repository, base_revision="HEAD")

    assert patch is not None
    assert "+name = '\ufffd'\r\n" in patch
    assert "repro.py" not in patch
    assert "image.bin" not in patch
