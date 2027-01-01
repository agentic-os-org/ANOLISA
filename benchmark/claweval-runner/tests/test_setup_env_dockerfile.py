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

"""Publication and recovery checks for the ClawEval Dockerfile patch."""

from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup_env.py"
ORIGINAL = (
    b"FROM local\r\nRUN pip install \\\r\n"
    b"  -i https://pypi.tuna.tsinghua.edu.cn/simple \\\r\n"
    b"  --trusted-host pypi.tuna.tsinghua.edu.cn \\\r\n"
    b"  package"
)
PATCHED = b"FROM local\r\nRUN pip install \\\r\n  package"


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("setup_env", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "CLAW_EVAL_DIR", tmp_path)
    return module


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux file size limits")
@pytest.mark.parametrize("saved", [None, b"earlier snapshot"])
def test_short_write_leaves_no_partial_file_and_retry_works(
    tmp_path: Path, setup: ModuleType, saved: bytes | None
) -> None:
    dockerfile = tmp_path / "Dockerfile.agent"
    backup = tmp_path / "Dockerfile.agent.bak"
    dockerfile.write_bytes(ORIGINAL)
    if saved is not None:
        backup.write_bytes(saved)

    # Restrict only the child. Both the backup and the patched text exceed 16 bytes.
    code = """
import errno, resource, sys
from pathlib import Path
import setup_env

setup_env.CLAW_EVAL_DIR = Path(sys.argv[1])
resource.setrlimit(resource.RLIMIT_FSIZE, (16, 16))
try:
    setup_env.patch_dockerfile_remove_tuna_mirror()
except OSError as exc:
    if exc.errno != errno.EFBIG:
        raise
else:
    raise AssertionError("expected a short write")
"""
    # RLIMIT_FSIZE also applies to pytest's capture files. Use pipes so
    # the existing-backup log cannot trigger EFBIG before the edit.
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(tmp_path)],
        cwd=SCRIPT.parent,
        check=False,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert dockerfile.read_bytes() == ORIGINAL
    assert (backup.read_bytes() if backup.exists() else None) == saved
    assert set(tmp_path.iterdir()) == ({dockerfile} if saved is None else {dockerfile, backup})

    setup.patch_dockerfile_remove_tuna_mirror()
    assert dockerfile.read_bytes() == PATCHED
    assert backup.read_bytes() == (ORIGINAL if saved is None else saved)


def test_patch_keeps_backup_mode_and_line_endings(tmp_path: Path, setup: ModuleType) -> None:
    dockerfile = tmp_path / "Dockerfile.agent"
    backup = tmp_path / "Dockerfile.agent.bak"
    dockerfile.write_bytes(ORIGINAL)
    dockerfile.chmod(0o640)
    mode = stat.S_IMODE(dockerfile.stat().st_mode)
    setup.patch_dockerfile_remove_tuna_mirror()
    setup.patch_dockerfile_remove_tuna_mirror()
    assert dockerfile.read_bytes() == PATCHED
    assert backup.read_bytes() == ORIGINAL
    assert stat.S_IMODE(dockerfile.stat().st_mode) == mode
    assert set(tmp_path.iterdir()) == {dockerfile, backup}


def test_failed_replace_keeps_original_and_removes_stage(
    tmp_path: Path, setup: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    dockerfile = tmp_path / "Dockerfile.agent"
    backup = tmp_path / "Dockerfile.agent.bak"
    dockerfile.write_bytes(ORIGINAL)

    def fail_replace(source: Path, destination: Path) -> None:
        assert source.read_bytes() == PATCHED
        assert destination == dockerfile
        raise OSError("cannot publish Dockerfile")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="cannot publish Dockerfile"):
        setup.patch_dockerfile_remove_tuna_mirror()
    assert dockerfile.read_bytes() == backup.read_bytes() == ORIGINAL
    assert set(tmp_path.iterdir()) == {dockerfile, backup}


def test_backup_created_during_staging_is_preserved(
    tmp_path: Path, setup: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    dockerfile = tmp_path / "Dockerfile.agent"
    backup = tmp_path / "Dockerfile.agent.bak"
    dockerfile.write_bytes(ORIGINAL)
    sync = os.fsync

    def publish_first(fd: int) -> None:
        sync(fd)
        with backup.open("xb") as other:
            other.write(b"other install")

    monkeypatch.setattr(os, "fsync", publish_first)
    with pytest.raises(FileExistsError):
        setup.patch_dockerfile_remove_tuna_mirror()
    assert backup.read_bytes() == b"other install"
    assert dockerfile.read_bytes() == ORIGINAL
    assert set(tmp_path.iterdir()) == {dockerfile, backup}


@pytest.mark.skipif(os.name == "nt", reason="requires unprivileged symlinks")
@pytest.mark.parametrize("link_is_backup", [False, True])
def test_backup_cannot_resolve_to_the_file_being_replaced(
    tmp_path: Path, setup: ModuleType, link_is_backup: bool
) -> None:
    dockerfile = tmp_path / "Dockerfile.agent"
    backup = tmp_path / "Dockerfile.agent.bak"
    target, link = (dockerfile, backup) if link_is_backup else (backup, dockerfile)
    target.write_bytes(ORIGINAL)
    link.symlink_to(target)
    with pytest.raises(OSError, match="backup"):
        setup.patch_dockerfile_remove_tuna_mirror()
    assert link.is_symlink()
    assert target.read_bytes() == ORIGINAL


def test_edit_while_staging_is_not_overwritten(
    tmp_path: Path, setup: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    dockerfile = tmp_path / "Dockerfile.agent"
    backup = tmp_path / "Dockerfile.agent.bak"
    dockerfile.write_bytes(ORIGINAL)
    backup.write_bytes(b"saved")
    sync = os.fsync

    def edit_original(fd: int) -> None:
        sync(fd)
        dockerfile.write_bytes(b"newer edit")

    monkeypatch.setattr(os, "fsync", edit_original)
    with pytest.raises(OSError, match="changed"):
        setup.patch_dockerfile_remove_tuna_mirror()
    assert dockerfile.read_bytes() == b"newer edit"
    assert backup.read_bytes() == b"saved"
    assert set(tmp_path.iterdir()) == {dockerfile, backup}
