"""Exercise the MySQL datadir helper client contract without a live server."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1] / "devops" / "mysql-admin"


def run_bash(code, *args, data=b"", **overrides):
    # Resolve Bash explicitly on Windows so CreateProcess doesn't pick wsl.exe.
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("Bash required for shell helpers")
    return subprocess.run(
        [bash, "--noprofile", "--norc", "-c", code, "bash", *args],
        input=data, capture_output=True, cwd=ROOT, timeout=20,
        env={**os.environ, **overrides},
    )


@pytest.fixture
def work(tmp_path):
    return tmp_path


def mysql(work, reply, *args, client="cat", lastpipe=False, strict=False):
    stub = work / "mysql"
    stub.write_bytes(("#!/usr/bin/env bash\n" + client + "\n").encode())
    stub.chmod(0o755)
    code = 'PATH="$1:$PATH"; shift; '
    if lastpipe:
        code += "shopt -s lastpipe; "
    if strict:
        code += "set -euo pipefail; shopt -s inherit_errexit 2>/dev/null || :; "
    return run_bash(code + 'source scripts/mysql_datadir.sh', str(work), *args, data=reply)


def test_mysql_defaults_first_and_raw_path_preserved(work):
    option = "--defaults-extra-file=dir with spaces/a'$*\\b.cnf"
    client = r"""
[[ $# == 6 && $1 == "--defaults-extra-file=dir with spaces/a'\$*\\b.cnf" &&
   $2 == --batch && $3 == --raw && $4 == -N && $5 == -e &&
   $6 == 'SELECT @@datadir;' ]] || exit 9
cat"""
    path = "/dir with spaces/数据/$*'\\n\t ".encode()
    result = mysql(work, path + b"\r\n", option, client=client)
    assert result.returncode == 0 and result.stdout == path + b"\n"


@pytest.mark.parametrize("args", [
    ["--defaults-extra-file="], ["--defaults-extra-file", "file"],
    ["--defaults-file=x"], ["--defaults-extra-file=x", "extra"],
])
def test_mysql_usage(work, args):
    result = mysql(work, b"/unused\n", *args, client="exit 9")
    assert result.returncode == 2 and not result.stdout and b"usage" in result.stderr


@pytest.mark.parametrize("reply", [
    b"", b"relative\n", b"/p\n\n", b"/p\n/q\n", b"/p\r",
    b"/a\0b\n", b"/a\n\0", b"/p\x1b\n", b"/p\xff\n", b"/p\xc2\x80\n",
])
def test_mysql_rejects_malformed_rows(work, reply):
    result = mysql(work, reply)
    assert result.returncode == 1 and not result.stdout and b"expected" in result.stderr


@pytest.mark.parametrize("lastpipe", [False, True])
@pytest.mark.parametrize("status", [0, 7])
def test_mysql_nul_does_not_mask_client_status(work, lastpipe, status):
    result = mysql(work, b"/path\0" + b"x" * 100000 + b"\n",
                   client=f"cat; exit {status}", lastpipe=lastpipe)
    assert result.returncode == (status or 1) and not result.stdout
    assert (b"mysql exit 7" if status else b"expected") in result.stderr


def test_mysql_stalled_client_never_publishes_partial_output(work):
    if run_bash("[[ $(timeout --help 2>/dev/null) == *-k* ]]").returncode:
        pytest.skip("Stall protection requires timeout with kill-after support")
    result = mysql(work, b"", client=r"printf '/partial\n'; exec sleep 11", strict=True)
    assert result.returncode == 124 and b"timed out" in result.stderr and not result.stdout


@pytest.mark.parametrize("incompatible", [False, True])
@pytest.mark.parametrize("status", [0, 7, 124])
def test_mysql_strict_without_usable_timeout(work, incompatible, status):
    client = work / "mysql"
    client.write_bytes((
        "#!/bin/bash\n"
        "[[ $1 == '--defaults-extra-file=a b' && $2 == --batch ]] || exit 9\n"
        "printf '/data dir\\n'\n"
        f"exit {status}\n"
    ).encode())
    client.chmod(0o755)
    if incompatible:
        other = work / "timeout"
        other.write_bytes(b"#!/bin/bash\nexit 125\n")
        other.chmod(0o755)
    result = run_bash(
        'set -euo pipefail; PATH="$1"; shift; source scripts/mysql_datadir.sh',
        str(work), "--defaults-extra-file=a b",
    )
    assert result.returncode == status
    assert result.stdout == (b"" if status else b"/data dir\n")
    if status:
        assert f"mysql exit {status}".encode() in result.stderr
    else:
        assert not result.stderr


def test_mysql_strict_shell_function():
    result = run_bash(
        r"""set -euo pipefail; mysql() { printf '/dir\n'; }; source scripts/mysql_datadir.sh"""
    )
    assert result.returncode == 0 and result.stdout == b"/dir\n" and not result.stderr


@pytest.mark.parametrize("reply,status,expected", [
    (b"/data\n", 0, 0), (b"/data\0suffix\n", 0, 1), (b"/data\n", 7, 7),
])
def test_mysql_strict_executable(work, reply, status, expected):
    result = mysql(work, reply, client=f"cat; exit {status}", lastpipe=True, strict=True)
    assert result.returncode == expected
    assert result.stdout == (b"" if expected else b"/data\n")
    assert bool(result.stderr) == bool(expected)


@pytest.mark.parametrize("status", [0, 7, 42])
def test_mysql_complete_row_still_requires_client_success(work, status):
    result = mysql(work, b"/data/.\n", client=f"cat; exit {status}", lastpipe=True)
    assert result.returncode == status
    assert result.stdout == (b"" if status else b"/data/.\n")
    if status:
        assert b"mysql exit" in result.stderr
