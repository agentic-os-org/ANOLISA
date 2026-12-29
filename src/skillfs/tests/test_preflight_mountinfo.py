"""Exercise SkillFS preflight residual-mount detection with escaped mountinfo paths."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_PREFLIGHT = Path(__file__).resolve().parents[1] / "container" / "preflight.sh"


@pytest.fixture
def preflight_command() -> list[str]:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is unavailable")
    return [bash, "--noprofile", "--norc", _PREFLIGHT.as_posix()]


def run_preflight(
    tmp_path: Path,
    preflight_command: list[str],
    mountpoint: str,
    mountinfo_lines: list[str],
    *,
    residual_unmount: str = "0",
) -> subprocess.CompletedProcess[str]:
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_bytes(("\n".join(mountinfo_lines) + "\n").encode("ascii"))
    shim = tmp_path / "preflight-fixture.sh"
    shim.write_bytes(
        b"""\
awk() {
    [[ "${@: -1}" == /proc/self/mountinfo ]] || return 97
    command awk "${@:1:$#-1}" "$TEST_MOUNTINFO"
}
"""
    )
    return subprocess.run(
        [*preflight_command, "--cleanup-only"],
        env={
            **os.environ,
            "BASH_ENV": shim.as_posix(),
            "TEST_MOUNTINFO": mountinfo.as_posix(),
            "SKILLFS_SOURCE": "/tmp/source",
            "SKILLFS_MOUNTPOINT": mountpoint,
            "SKILLFS_RESIDUAL_UNMOUNT": residual_unmount,
            "LC_ALL": "C",
            "LANG": "C",
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
    )


@pytest.mark.parametrize(
    ("mountpoint", "escaped"),
    [
        ("/mnt/a", "/mnt/a"),
        ("/mnt/a b", r"/mnt/a\040b"),
        ("/mnt/a\tb", r"/mnt/a\011b"),
        (r"/mnt/a\040b", r"/mnt/a\134040b"),
        ("/mnt/a\nb", r"/mnt/a\012b"),
    ],
)
def test_detects_residual_fuse_mount_at_escaped_mountpoint(
    mountpoint: str,
    escaped: str,
    tmp_path: Path,
    preflight_command: list[str],
) -> None:
    proc = run_preflight(
        tmp_path,
        preflight_command,
        mountpoint,
        [
            "24 1 0:7 / /mnt/unrelated rw - ext4 fs rw",
            f"25 1 0:8 / {escaped} rw shared:1 - fuse.skillfs fs rw",
        ],
    )
    assert proc.returncode == 16, proc.stderr
    assert "residual mount detected" in proc.stderr
    assert "fstype='fuse.skillfs'" in proc.stderr
    assert "FAIL(16)" in proc.stderr


def test_refuses_non_fuse_filesystem_at_escaped_mountpoint(
    tmp_path: Path, preflight_command: list[str]
) -> None:
    proc = run_preflight(
        tmp_path,
        preflight_command,
        "/mnt/a b",
        [
            "24 1 0:7 / /mnt/unrelated rw - ext4 fs rw",
            r"25 1 0:8 / /mnt/a\040b rw shared:1 - ext4 /dev/sdb1 rw",
        ],
    )
    assert proc.returncode == 16, proc.stderr
    assert "refusing to unmount" in proc.stderr
    assert "ext4" in proc.stderr


def test_no_residual_mount_still_succeeds(
    tmp_path: Path, preflight_command: list[str]
) -> None:
    proc = run_preflight(
        tmp_path,
        preflight_command,
        "/mnt/a b",
        ["24 1 0:7 / /mnt/unrelated rw - ext4 fs rw"],
    )
    assert proc.returncode == 0, proc.stderr
    assert "residual-mount cleanup complete" in proc.stderr
