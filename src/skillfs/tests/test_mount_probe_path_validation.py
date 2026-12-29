"""Validate the SkillFS probe file path contract before it reaches FUSE."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_PROBE = Path(__file__).resolve().parents[1] / "container" / "mount-probe.sh"


@pytest.fixture
def probe_command() -> list[str]:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is unavailable")
    return [bash, "--noprofile", "--norc", _PROBE.as_posix()]


@pytest.mark.parametrize(
    "probe_file",
    [
        "../secret.txt",
        "/../secret.txt",
        "skills/../../secret.txt",
        "..",
        "skills/..",
        "skills/./../../secret.txt",
    ],
)
def test_probe_file_rejects_parent_directory_components(
    probe_file: str, probe_command: list[str]
) -> None:
    proc = subprocess.run(
        [
            *probe_command,
            "--mountpoint",
            "/mnt/skillfs",
            "--file",
            probe_file,
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode == 1
    assert "path must stay within the mountpoint" in proc.stderr


@pytest.mark.parametrize(
    "probe_file",
    [
        "\n/../../secret.txt",
        "skills/demo\n/../../../secret.txt",
    ],
)
def test_probe_file_rejects_parent_components_after_newline(
    probe_file: str, probe_command: list[str]
) -> None:
    proc = subprocess.run(
        probe_command,
        env={
            **os.environ,
            "SKILLFS_MOUNTPOINT": "/mnt/skillfs",
            "SKILLFS_PROBE_FILE": probe_file,
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode == 1
    assert "path must stay within the mountpoint" in proc.stderr


def test_probe_file_rejects_empty_normalized_path(probe_command: list[str]) -> None:
    proc = subprocess.run(
        [*probe_command, "--mountpoint", "/mnt/skillfs", "--file", "/"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode == 1
    assert "expected a path relative to the mountpoint" in proc.stderr


@pytest.mark.parametrize(
    ("mountpoint", "expected_mountpoint", "probe_file", "expected_path"),
    [
        (
            "/mnt/skillfs",
            "/mnt/skillfs",
            "skills/demo/SKILL.md",
            "/mnt/skillfs/skills/demo/SKILL.md",
        ),
        (
            "/mnt/skillfs/",
            "/mnt/skillfs",
            "/skills/demo/SKILL.md",
            "/mnt/skillfs/skills/demo/SKILL.md",
        ),
        (
            "/mnt/skillfs///",
            "/mnt/skillfs",
            "skills/demo/SKILL.md",
            "/mnt/skillfs/skills/demo/SKILL.md",
        ),
        (
            "/",
            "/",
            "skills/demo/SKILL.md",
            "/skills/demo/SKILL.md",
        ),
    ],
)
def test_valid_probe_file_stays_under_mountpoint(
    mountpoint: str,
    expected_mountpoint: str,
    probe_file: str,
    expected_path: str,
    tmp_path: Path,
    probe_command: list[str],
) -> None:
    probe_file_path = tmp_path / "probe.txt"
    probe_file_path.write_bytes(b"ready")
    shim = tmp_path / "probe-fixture.sh"
    shim.write_bytes(
        b"""\
awk() {
    [[ "${@: -1}" == /proc/self/mountinfo ]] || return 97
    [[ "$MOUNTPOINT" == "$TEST_EXPECTED_MOUNTPOINT" ]] || return 97
    printf 'fuse.skillfs\\n'
}
timeout() {
    [[ "$1" =~ ^[0-9]+$ ]] || return 97
    [[ "${@: -2:1}" == -- && "${@: -1}" == "$TEST_EXPECTED_PATH" ]] || return 97
    shift
    "${@:1:$#-1}" "$TEST_PROBE_FILE"
}
"""
    )
    proc = subprocess.run(
        [
            *probe_command,
            "--mountpoint",
            mountpoint,
            "--file",
            probe_file,
        ],
        env={
            **os.environ,
            "BASH_ENV": shim.as_posix(),
            "TEST_EXPECTED_MOUNTPOINT": expected_mountpoint,
            "TEST_EXPECTED_PATH": expected_path,
            "TEST_PROBE_FILE": probe_file_path.as_posix(),
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode == 0, proc.stderr
    assert f"ok: fuse.skillfs on {expected_mountpoint}, read 5 bytes from {expected_path}" in proc.stderr
