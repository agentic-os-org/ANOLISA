"""Exercise the SkillFS probe with Linux mountinfo records and a local probe file."""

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


@pytest.mark.parametrize("flag", ["--mode", "--timeout", "--mountpoint", "--file"])
def test_missing_option_value_exits_config_error_without_hanging(
    flag: str, probe_command: list[str]
) -> None:
    proc = subprocess.run(
        [*probe_command, flag],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode == 1
    assert f"missing value for '{flag}'" in proc.stderr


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
def test_probe_matches_escaped_mountpoints(
    mountpoint: str, escaped: str, tmp_path: Path, probe_command: list[str]
) -> None:
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_bytes(
        (
            "24 1 0:7 / /mnt/unrelated rw - ext4 fs rw\n"
            f"25 1 0:8 / {escaped} rw shared:1 - fuse.skillfs fs rw\n"
        ).encode("ascii")
    )
    probe_file = tmp_path / "probe.txt"
    probe_file.write_bytes(b"ready")
    shim = tmp_path / "probe-fixture.sh"
    # Let the probe run its own awk, cat and wc using fixture paths. The
    # logical mount may contain characters forbidden in Windows filenames.
    shim.write_bytes(
        b"""\
awk() {
    [[ "${@: -1}" == /proc/self/mountinfo ]] || return 97
    command awk "${@:1:$#-1}" "$TEST_MOUNTINFO"
}
timeout() {
    [[ "$1" =~ ^[0-9]+$ ]] || return 97
    [[ "${@: -2:1}" == -- && "${@: -1}" == "$SKILLFS_MOUNTPOINT/probe.txt" ]] || return 97
    shift
    "${@:1:$#-1}" "$TEST_PROBE_FILE"
}
"""
    )
    proc = subprocess.run(
        [*probe_command, "--timeout", "2", "--file", probe_file.name],
        env={
            **os.environ,
            "BASH_ENV": shim.as_posix(),
            "TEST_MOUNTINFO": mountinfo.as_posix(),
            "TEST_PROBE_FILE": probe_file.as_posix(),
            "SKILLFS_MOUNTPOINT": mountpoint,
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode == 0, proc.stderr
    assert f"ok: fuse.skillfs on {mountpoint}, read 5 bytes" in proc.stderr


def test_probe_and_preflight_agree_on_escaped_mountpoints(
    tmp_path: Path, probe_command: list[str]
) -> None:
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_bytes(
        b"25 1 0:8 / /mnt/a\\040b rw shared:1 - fuse.skillfs fs rw\n"
    )
    probe_file = tmp_path / "probe.txt"
    probe_file.write_bytes(b"ready")
    shim = tmp_path / "probe-fixture.sh"
    shim.write_bytes(
        b"""\
awk() {
    [[ "${@: -1}" == /proc/self/mountinfo ]] || return 97
    command awk "${@:1:$#-1}" "$TEST_MOUNTINFO"
}
timeout() {
    [[ "$1" =~ ^[0-9]+$ ]] || return 97
    [[ "${@: -2:1}" == -- && "${@: -1}" == "$SKILLFS_MOUNTPOINT/probe.txt" ]] || return 97
    shift
    "${@:1:$#-1}" "$TEST_PROBE_FILE"
}
"""
    )
    env = {
        **os.environ,
        "BASH_ENV": shim.as_posix(),
        "TEST_MOUNTINFO": mountinfo.as_posix(),
        "TEST_PROBE_FILE": probe_file.as_posix(),
        "SKILLFS_MOUNTPOINT": "/mnt/a b",
        "SKILLFS_SOURCE": "/tmp/source",
        "SKILLFS_RESIDUAL_UNMOUNT": "0",
    }
    probe = subprocess.run(
        [*probe_command, "--timeout", "2", "--file", probe_file.name],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert probe.returncode == 0, probe.stderr
    preflight = Path(__file__).resolve().parents[1] / "container" / "preflight.sh"
    preflight_proc = subprocess.run(
        [probe_command[0], "--noprofile", "--norc", preflight.as_posix(), "--cleanup-only"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
    )
    assert preflight_proc.returncode == 16, preflight_proc.stderr
    assert "residual mount detected" in preflight_proc.stderr
