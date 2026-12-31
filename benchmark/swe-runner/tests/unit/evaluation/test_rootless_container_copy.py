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

"""Regression tests for rootless Docker container copy hardening in evaluation."""

from __future__ import annotations

import json
import os
import sys
import tarfile
import types
from collections import namedtuple
from io import BytesIO
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from swe_runner.evaluation import service
from swe_runner.evaluation.service import (
    _copy_to_container_normalized_owner,
    _install_swebench_rootless_copy_patch,
)

_DockerExecResult = namedtuple("ExecResult", ["exit_code", "output"])


class _CustomExecResult:
    """Non-tuple ExecResult double with .exit_code and .output attributes."""

    __slots__ = ("exit_code", "output")

    def __init__(self, exit_code: Any, output: Any = b"") -> None:
        self.exit_code = exit_code
        self.output = output


class _CustomPathLike:
    """Minimal os.PathLike[str] wrapper for testing non-Path callers."""

    def __init__(self, raw: str) -> None:
        self._raw = raw

    def __fspath__(self) -> str:
        return self._raw


class _RecordingContainer:
    """In-memory container double recording exec_run and put_archive calls."""

    def __init__(
        self,
        *,
        exec_result: Any = (0, b""),
        put_result: Any = True,
    ) -> None:
        self.exec_calls: list[Any] = []
        self.put_calls: list[tuple[str, bytes]] = []
        self._exec_result = exec_result
        self._put_result = put_result

    def exec_run(self, cmd: Any) -> Any:
        self.exec_calls.append(cmd)
        return self._exec_result

    def put_archive(self, path: str, data: bytes) -> Any:
        self.put_calls.append((path, data))
        return self._put_result


def _install_fake_swebench_modules(
    monkeypatch: pytest.MonkeyPatch,
    *,
    run_eval_callback: Any | None = None,
    docker_copy: Any | None = None,
    eval_copy: Any | None = None,
    include_eval_attr: bool = True,
) -> tuple[types.ModuleType, types.ModuleType]:
    orig_docker_copy = docker_copy if docker_copy is not None else object()
    orig_eval_copy = eval_copy if eval_copy is not None else object()

    fake_swebench = types.ModuleType("swebench")
    fake_swebench.__path__ = []
    if run_eval_callback is not None:
        fake_swebench.run_evaluation = run_eval_callback

    fake_harness = types.ModuleType("swebench.harness")
    fake_harness.__path__ = []

    fake_docker_utils = types.ModuleType("swebench.harness.docker_utils")
    fake_docker_utils.copy_to_container = orig_docker_copy

    fake_run_eval = types.ModuleType("swebench.harness.run_evaluation")
    if include_eval_attr:
        fake_run_eval.copy_to_container = orig_eval_copy

    fake_constants = types.ModuleType("swebench.harness.constants")
    fake_constants.RUN_EVALUATION_LOG_DIR = Path("logs/run_evaluation")
    fake_constants.LOG_REPORT = "report.json"
    fake_constants.LOG_INSTANCE = "run_instance.log"
    fake_constants.LOG_TEST_OUTPUT = "test_output.txt"

    fake_harness.docker_utils = fake_docker_utils
    fake_harness.run_evaluation = fake_run_eval
    fake_harness.constants = fake_constants
    fake_swebench.harness = fake_harness

    monkeypatch.setitem(sys.modules, "swebench", fake_swebench)
    monkeypatch.setitem(sys.modules, "swebench.harness", fake_harness)
    monkeypatch.setitem(sys.modules, "swebench.harness.docker_utils", fake_docker_utils)
    monkeypatch.setitem(sys.modules, "swebench.harness.run_evaluation", fake_run_eval)
    monkeypatch.setitem(sys.modules, "swebench.harness.constants", fake_constants)
    return fake_docker_utils, fake_run_eval


@pytest.mark.parametrize(
    "dst_factory",
    [
        lambda: "/tmp/patch.diff",
        lambda: PurePosixPath("/tmp/patch.diff"),
        lambda: _CustomPathLike("/tmp/patch.diff"),
    ],
    ids=["str", "PurePosixPath", "PathLike"],
)
def test_accepts_str_and_pathlike_dst(tmp_path: Path, dst_factory: Any) -> None:
    source = tmp_path / "patch.diff"
    source.write_bytes(b"diff --git a/a.py b/a.py\n")
    container = _RecordingContainer()

    _copy_to_container_normalized_owner(container, source, dst_factory())

    assert container.exec_calls == [["mkdir", "-p", "--", "/tmp"]]
    assert len(container.put_calls) == 1
    destination, archive_bytes = container.put_calls[0]
    assert destination == "/tmp"
    with tarfile.open(fileobj=BytesIO(archive_bytes)) as archive:
        members = archive.getmembers()
        assert [m.name for m in members] == ["patch.diff"]
        assert (members[0].uid, members[0].gid, members[0].uname, members[0].gname) == (0, 0, "root", "root")
        extracted = archive.extractfile("patch.diff")
        assert extracted is not None
        assert extracted.read() == b"diff --git a/a.py b/a.py\n"


@pytest.mark.parametrize("dst", ["/eval.sh", PurePosixPath("/eval.sh")], ids=["str", "PurePosixPath"])
def test_accepts_root_level_destination_file(tmp_path: Path, dst: Any) -> None:
    source = tmp_path / "eval.sh"
    source.write_bytes(b"#!/bin/sh\npytest\n")
    container = _RecordingContainer()

    _copy_to_container_normalized_owner(container, source, dst)

    assert container.exec_calls == [["mkdir", "-p", "--", "/"]]
    destination, archive_bytes = container.put_calls[0]
    assert destination == "/"
    with tarfile.open(fileobj=BytesIO(archive_bytes)) as archive:
        members = archive.getmembers()
        assert [m.name for m in members] == ["eval.sh"]
        assert (members[0].uid, members[0].gid, members[0].uname, members[0].gname) == (0, 0, "root", "root")


@pytest.mark.parametrize(
    ("dst", "expected_parent", "expected_name"),
    [
        ("/tmp/dir with spaces/patch with spaces.diff", "/tmp/dir with spaces", "patch with spaces.diff"),
        ("/tmp/-leading-dash/-patch.diff", "/tmp/-leading-dash", "-patch.diff"),
        ("/-dash-root/sub dir/eval.sh", "/-dash-root/sub dir", "eval.sh"),
        ("/tmp/a'b\"c; $(id)/patch.diff", "/tmp/a'b\"c; $(id)", "patch.diff"),
        ("/tmp/glob[1]*?/file.diff", "/tmp/glob[1]*?", "file.diff"),
        ("/tmp/.hidden/a..b", "/tmp/.hidden", "a..b"),
        (PurePosixPath("/testbed/my workspace/-flag/out.diff"), "/testbed/my workspace/-flag", "out.diff"),
    ],
)
def test_dst_with_spaces_leading_dash_and_shell_metacharacters(
    tmp_path: Path,
    dst: str | PurePosixPath,
    expected_parent: str,
    expected_name: str,
) -> None:
    source = tmp_path / "source.diff"
    source.write_bytes(b"payload\n")
    container = _RecordingContainer()

    _copy_to_container_normalized_owner(container, source, dst)

    assert container.exec_calls == [["mkdir", "-p", "--", expected_parent]]
    destination, archive_bytes = container.put_calls[0]
    assert destination == expected_parent
    with tarfile.open(fileobj=BytesIO(archive_bytes)) as archive:
        members = archive.getmembers()
        assert [m.name for m in members] == [expected_name]
        assert (members[0].uid, members[0].gid, members[0].uname, members[0].gname) == (0, 0, "root", "root")
        extracted = archive.extractfile(expected_name)
        assert extracted is not None
        assert extracted.read() == b"payload\n"


def test_uses_posix_semantics_independent_of_host_os_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "patch.diff"
    source.write_bytes(b"diff\n")
    container = _RecordingContainer()

    def _forbid_host_dirname(_path: Any) -> str:
        raise AssertionError("must use PurePosixPath semantics instead of host os.path.dirname")

    monkeypatch.setattr(os.path, "dirname", _forbid_host_dirname)

    _copy_to_container_normalized_owner(container, source, "/tmp/nested/patch.diff")

    assert container.exec_calls == [["mkdir", "-p", "--", "/tmp/nested"]]
    assert container.put_calls[0][0] == "/tmp/nested"


@pytest.mark.parametrize(
    "bad_dst",
    [
        "",
        "   ",
        "patch.diff",
        "tmp/patch.diff",
        "./patch.diff",
        "../patch.diff",
        ".",
        "..",
        PurePosixPath("relative/patch.diff"),
        "/",
        "//",
        "///",
        PurePosixPath("/"),
        "/tmp/patch.diff/",
        "/.",
        "/..",
        "/tmp/.",
        "/tmp/..",
        "/tmp/./patch.diff",
        "/tmp/../etc/passwd",
        PurePosixPath("/tmp/../etc/passwd"),
        "/tmp/patch\x00.diff",
        "/tmp/patch\n.diff",
        "/tmp/patch\r.diff",
        "/tmp/\t/patch.diff",
        "/tmp/\x1b/patch.diff",
        "/tmp/\x7f/patch.diff",
        "/tmp/\u0085/patch.diff",
        b"/tmp/patch.diff",
    ],
)
def test_rejects_invalid_dst_paths_before_container_calls(tmp_path: Path, bad_dst: Any) -> None:
    source = tmp_path / "patch.diff"
    source.write_bytes(b"diff\n")
    container = MagicMock()

    with pytest.raises(ValueError):
        _copy_to_container_normalized_owner(container, source, bad_dst)

    container.exec_run.assert_not_called()
    container.put_archive.assert_not_called()


def test_rejects_missing_src_before_container_calls(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.diff"
    broken_link = tmp_path / "broken.diff"
    broken_link.symlink_to(missing)
    container = MagicMock()

    for bad_src in (missing, str(missing), broken_link):
        with pytest.raises(FileNotFoundError):
            _copy_to_container_normalized_owner(container, bad_src, PurePosixPath("/tmp/patch.diff"))

    container.exec_run.assert_not_called()
    container.put_archive.assert_not_called()


@pytest.mark.parametrize("bad_src", ["", "   ", "bad\x00file", "bad\nfile", "bad\u0085file", b"/tmp/file"])
def test_rejects_empty_and_control_char_src_before_container_calls(bad_src: Any) -> None:
    container = MagicMock()

    with pytest.raises(ValueError):
        _copy_to_container_normalized_owner(container, bad_src, PurePosixPath("/tmp/patch.diff"))

    container.exec_run.assert_not_called()
    container.put_archive.assert_not_called()


@pytest.mark.parametrize(
    ("exec_result", "expected_code", "expected_snippet"),
    [
        ((1, b"mkdir: cannot create directory '/ro': Read-only file system\n"), 1, "Read-only file system"),
        ((126, "permission denied\n"), 126, "permission denied"),
        ((2, b"\xff\xfebad utf8"), 2, "bad utf8"),
        ((1, b""), 1, None),
        ((1, None), 1, None),
        ((1, (b"", b"demux stderr failure\n")), 1, "demux stderr failure"),
    ],
)
def test_exec_run_nonzero_tuple_raises_runtime_error(
    tmp_path: Path,
    exec_result: Any,
    expected_code: int,
    expected_snippet: str | None,
) -> None:
    source = tmp_path / "patch.diff"
    source.write_bytes(b"diff\n")
    container = _RecordingContainer(exec_result=exec_result)

    with pytest.raises(RuntimeError) as exc_info:
        _copy_to_container_normalized_owner(container, source, "/ro/sub/patch.diff")

    message = str(exc_info.value)
    assert f"exit code {expected_code}" in message
    assert "/ro/sub" in message
    if expected_snippet is not None:
        assert expected_snippet in message
    assert container.put_calls == []


@pytest.mark.parametrize(
    ("exec_result", "expected_code", "expected_snippet"),
    [
        (_DockerExecResult(1, b"mkdir: permission denied\n"), 1, "permission denied"),
        (_CustomExecResult(127, b"mkdir: not found\n"), 127, "mkdir: not found"),
        (SimpleNamespace(exit_code=2, output="cannot create directory"), 2, "cannot create directory"),
        (SimpleNamespace(exit_code=3), 3, None),
        (MagicMock(exit_code=4), 4, None),
    ],
    ids=[
        "namedtuple-ExecResult",
        "custom-ExecResult",
        "SimpleNamespace-output",
        "SimpleNamespace-no-output",
        "MagicMock-code",
    ],
)
def test_exec_run_nonzero_exec_result_object_raises_runtime_error(
    tmp_path: Path,
    exec_result: Any,
    expected_code: int,
    expected_snippet: str | None,
) -> None:
    source = tmp_path / "patch.diff"
    source.write_bytes(b"diff\n")
    container = _RecordingContainer(exec_result=exec_result)

    with pytest.raises(RuntimeError) as exc_info:
        _copy_to_container_normalized_owner(container, source, PurePosixPath("/testbed/sub/patch.diff"))

    message = str(exc_info.value)
    assert f"exit code {expected_code}" in message
    assert "/testbed/sub" in message
    assert "MagicMock" not in message
    if expected_snippet is not None:
        assert expected_snippet in message
    assert container.put_calls == []


@pytest.mark.parametrize(
    "exec_result",
    [
        (0, b""),
        _DockerExecResult(0, b""),
        _CustomExecResult(0, b""),
        SimpleNamespace(exit_code=0, output=b""),
        (True, b"bool is not an int exit code"),
        SimpleNamespace(exit_code=True, output=b"bool is not an int exit code"),
        None,
        MagicMock(),
    ],
    ids=["tuple-0", "namedtuple-0", "custom-0", "namespace-0", "tuple-bool", "namespace-bool", "none", "magicmock"],
)
def test_exec_run_zero_bool_none_and_magicmock_succeed(tmp_path: Path, exec_result: Any) -> None:
    source = tmp_path / "patch.diff"
    source.write_bytes(b"diff\n")
    container = _RecordingContainer(exec_result=exec_result)

    _copy_to_container_normalized_owner(container, source, "/tmp/patch.diff")

    assert container.exec_calls == [["mkdir", "-p", "--", "/tmp"]]
    assert len(container.put_calls) == 1


def test_put_archive_false_raises_runtime_error(tmp_path: Path) -> None:
    source = tmp_path / "patch.diff"
    source.write_bytes(b"diff\n")
    container = _RecordingContainer(put_result=False)

    with pytest.raises(RuntimeError, match="/tmp/patch.diff"):
        _copy_to_container_normalized_owner(container, source, PurePosixPath("/tmp/patch.diff"))

    assert container.exec_calls == [["mkdir", "-p", "--", "/tmp"]]
    assert len(container.put_calls) == 1


@pytest.mark.parametrize("put_result", [True, None, MagicMock()], ids=["True", "None", "MagicMock"])
def test_put_archive_truthy_none_and_magicmock_succeed(tmp_path: Path, put_result: Any) -> None:
    source = tmp_path / "patch.diff"
    source.write_bytes(b"diff\n")
    container = _RecordingContainer(put_result=put_result)

    _copy_to_container_normalized_owner(container, source, "/tmp/patch.diff")

    assert len(container.put_calls) == 1


def test_file_and_nested_directory_archive_owner_normalization_with_str_src(tmp_path: Path) -> None:
    src_dir = tmp_path / "tree with spaces"
    (src_dir / "nested dir").mkdir(parents=True)
    script = src_dir / "nested dir" / "-run.sh"
    script.write_bytes(b"#!/bin/sh\necho ok\n")
    script.chmod(0o755)
    (src_dir / "data.txt").write_bytes(b"hello world\n")

    container = _RecordingContainer()

    _copy_to_container_normalized_owner(container, str(src_dir), "/testbed/dir with spaces/-copied")

    assert container.exec_calls == [["mkdir", "-p", "--", "/testbed/dir with spaces"]]
    destination, archive_bytes = container.put_calls[0]
    assert destination == "/testbed/dir with spaces"
    with tarfile.open(fileobj=BytesIO(archive_bytes)) as archive:
        members = archive.getmembers()
        assert {member.name for member in members} == {
            "-copied",
            "-copied/data.txt",
            "-copied/nested dir",
            "-copied/nested dir/-run.sh",
        }
        assert all((member.uid, member.gid, member.uname, member.gname) == (0, 0, "root", "root") for member in members)
        extracted_script = archive.extractfile("-copied/nested dir/-run.sh")
        assert extracted_script is not None
        assert extracted_script.read() == b"#!/bin/sh\necho ok\n"
        extracted_data = archive.extractfile("-copied/data.txt")
        assert extracted_data is not None
        assert extracted_data.read() == b"hello world\n"
    assert not (tmp_path / "tree with spaces.tar").exists()


def test_patched_swebench_rootless_copy_restores_originals_on_normal_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_docker_copy = object()
    orig_eval_copy = object()
    fake_docker_utils, fake_run_eval = _install_fake_swebench_modules(
        monkeypatch, docker_copy=orig_docker_copy, eval_copy=orig_eval_copy
    )

    with service._patched_swebench_rootless_copy():
        assert fake_docker_utils.copy_to_container is _copy_to_container_normalized_owner
        assert fake_run_eval.copy_to_container is _copy_to_container_normalized_owner

    assert fake_docker_utils.copy_to_container is orig_docker_copy
    assert fake_run_eval.copy_to_container is orig_eval_copy


def test_patched_swebench_rootless_copy_restores_originals_on_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_docker_copy = object()
    orig_eval_copy = object()
    fake_docker_utils, fake_run_eval = _install_fake_swebench_modules(
        monkeypatch, docker_copy=orig_docker_copy, eval_copy=orig_eval_copy
    )

    with pytest.raises(RuntimeError, match="evaluation boom"), service._patched_swebench_rootless_copy():
        assert fake_docker_utils.copy_to_container is _copy_to_container_normalized_owner
        assert fake_run_eval.copy_to_container is _copy_to_container_normalized_owner
        raise RuntimeError("evaluation boom")

    assert fake_docker_utils.copy_to_container is orig_docker_copy
    assert fake_run_eval.copy_to_container is orig_eval_copy


def test_patched_swebench_rootless_copy_removes_added_attribute_when_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_docker_copy = object()
    fake_docker_utils, fake_run_eval = _install_fake_swebench_modules(
        monkeypatch, docker_copy=orig_docker_copy, include_eval_attr=False
    )
    assert not hasattr(fake_run_eval, "copy_to_container")

    with service._patched_swebench_rootless_copy():
        assert fake_docker_utils.copy_to_container is _copy_to_container_normalized_owner
        assert fake_run_eval.copy_to_container is _copy_to_container_normalized_owner

    assert fake_docker_utils.copy_to_container is orig_docker_copy
    assert not hasattr(fake_run_eval, "copy_to_container")


def test_partial_import_failure_leaves_docker_utils_unmodified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_docker_copy = object()
    fake_docker_utils, _ = _install_fake_swebench_modules(monkeypatch, docker_copy=orig_docker_copy)
    monkeypatch.setitem(sys.modules, "swebench.harness.run_evaluation", None)  # type: ignore[arg-type]

    with pytest.raises(ModuleNotFoundError):
        _install_swebench_rootless_copy_patch()
    assert fake_docker_utils.copy_to_container is orig_docker_copy

    with pytest.raises(ModuleNotFoundError), service._patched_swebench_rootless_copy():
        pass
    assert fake_docker_utils.copy_to_container is orig_docker_copy


def test_partial_assignment_failure_rolls_back_docker_utils(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ReadOnlyEvalModule(types.ModuleType):
        def __setattr__(self, name: str, value: Any) -> None:
            if name == "copy_to_container":
                raise AttributeError("read-only copy_to_container")
            super().__setattr__(name, value)

    orig_docker_copy = object()
    fake_docker_utils, _ = _install_fake_swebench_modules(monkeypatch, docker_copy=orig_docker_copy)
    readonly_eval = _ReadOnlyEvalModule("swebench.harness.run_evaluation")
    monkeypatch.setitem(sys.modules, "swebench.harness.run_evaluation", readonly_eval)
    sys.modules["swebench.harness"].run_evaluation = readonly_eval  # type: ignore[attr-defined]

    with pytest.raises(AttributeError, match="read-only copy_to_container"):
        _install_swebench_rootless_copy_patch()
    assert fake_docker_utils.copy_to_container is orig_docker_copy

    with pytest.raises(AttributeError, match="read-only copy_to_container"), service._patched_swebench_rootless_copy():
        pass
    assert fake_docker_utils.copy_to_container is orig_docker_copy


def test_nested_patched_swebench_rootless_copy_restores_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_docker_copy = object()
    orig_eval_copy = object()
    fake_docker_utils, fake_run_eval = _install_fake_swebench_modules(
        monkeypatch, docker_copy=orig_docker_copy, eval_copy=orig_eval_copy
    )

    with service._patched_swebench_rootless_copy():
        with service._patched_swebench_rootless_copy():
            assert fake_docker_utils.copy_to_container is _copy_to_container_normalized_owner
            assert fake_run_eval.copy_to_container is _copy_to_container_normalized_owner
        assert fake_docker_utils.copy_to_container is _copy_to_container_normalized_owner
        assert fake_run_eval.copy_to_container is _copy_to_container_normalized_owner

    assert fake_docker_utils.copy_to_container is orig_docker_copy
    assert fake_run_eval.copy_to_container is orig_eval_copy


@pytest.mark.parametrize("fail", [False, True], ids=["success", "error"])
def test_run_evaluation_scopes_swebench_copy_patch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail: bool) -> None:
    preds = tmp_path / "preds.json"
    preds.write_text(
        json.dumps({"i1": {"instance_id": "i1", "model_name_or_path": "demo", "model_patch": "diff"}}),
        encoding="utf-8",
    )
    orig_docker_copy = object()
    orig_eval_copy = object()
    observed: list[tuple[Any, Any]] = []

    def fake_run_eval(**_kwargs: Any) -> None:
        observed.append((fake_docker_utils.copy_to_container, fake_run_eval_mod.copy_to_container))
        if fail:
            raise RuntimeError("harness crashed")

    fake_docker_utils, fake_run_eval_mod = _install_fake_swebench_modules(
        monkeypatch,
        run_eval_callback=fake_run_eval,
        docker_copy=orig_docker_copy,
        eval_copy=orig_eval_copy,
    )
    monkeypatch.setattr(service, "_ensure_docker_host_for_rootless_context", lambda: None)

    if fail:
        with pytest.raises(RuntimeError, match="harness crashed"):
            service.run_evaluation(preds, tmp_path / "output", run_id="scope-fail")
    else:
        service.run_evaluation(preds, tmp_path / "output", run_id="scope-ok")

    assert observed == [(_copy_to_container_normalized_owner, _copy_to_container_normalized_owner)]
    assert fake_docker_utils.copy_to_container is orig_docker_copy
    assert fake_run_eval_mod.copy_to_container is orig_eval_copy


def test_install_swebench_rootless_copy_patch_direct_call_still_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_docker_copy = object()
    orig_eval_copy = object()
    fake_docker_utils, fake_run_eval = _install_fake_swebench_modules(
        monkeypatch, docker_copy=orig_docker_copy, eval_copy=orig_eval_copy
    )

    _install_swebench_rootless_copy_patch()

    assert fake_docker_utils.copy_to_container is _copy_to_container_normalized_owner
    assert fake_run_eval.copy_to_container is _copy_to_container_normalized_owner
