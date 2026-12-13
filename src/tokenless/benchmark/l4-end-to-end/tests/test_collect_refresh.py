# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1] / "assets" / "scripts"
pytestmark = pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync required")


def collect(workspace: Path, remote: Path, fail: str = "") -> subprocess.CompletedProcess:
    source = Path(os.environ.get("L4_COLLECT_TEST_SOURCE", SCRIPTS / "remote_fleet.sh")).read_text()
    start = source.index("collect_one() (") if "collect_one() (" in source else source.index("phase_collect() {")
    end = source.index("\n# ---------------------------------------------------------------------------", start)
    harness = r'''HOSTS=(fixture); SSH_PW=(); SSH_OPTS=()
say() { echo "$*"; }
rsh() {
    case "$*" in
        *'if test -d'*) if [ -d "$L4_REMOTE_WORK/eval" ]; then echo present; else echo absent; fi ;;
        *) [ -d "$L4_REMOTE_WORK/eval" ] ;;
    esac
}
scp() { return 1; }
rsync() {
    local args=() arg source=""
    for arg in "$@"; do
        case "$arg" in fixture@fixture:*) arg="${arg#fixture@fixture:}"; source="$arg" ;; esac
        args+=("$arg")
    done
    command rsync "${args[@]}" || return $?
    case "$source" in */"$FAIL_PATH"/) [ -z "$FAIL_PATH" ] || return 23 ;; esac
}
'''
    return subprocess.run(
        ["bash", "-c", harness + source[start:end] + "\nphase_collect"],
        env=dict(os.environ, WORKSPACE=str(workspace), L4_REMOTE_WORK=str(remote),
                 L4_SSH_USER="fixture", FAIL_PATH=fail),
        capture_output=True, text=True, check=False,
    )


def write_result(remote: Path, name: str, success: bool) -> None:
    results = remote / "out/repeat-1/arm-a/run/results"
    results.mkdir(parents=True, exist_ok=True)
    (results / f"{name}.json").write_text(json.dumps({
        "instance_id": name, "success": success, "patch_produced": success,
        "openclaw_returncode": 0,
    }))


def test_repeated_collect_refreshes_analysis_and_preserves_unmanaged_files(tmp_path: Path) -> None:
    remote = tmp_path / "remote"
    (remote / "logs").mkdir(parents=True)
    (remote / "eval").mkdir()
    (remote / "eval/old.json").write_text("old evaluation")
    write_result(remote, "old", True)
    (remote / "out/repeat-1/sweep-summary.txt").write_text(
        "[sweep] sweep repeat=1 arms=a instances=1\n"
        "[sweep] all arms produced evidence-backed results\n"
    )
    (remote / "out/repeat-1/arm-a/report.json").write_text('{"instances": {}}')
    assert collect(tmp_path, remote).returncode == 0
    host = tmp_path / "runs/host1-fixture"
    (host / "operator-notes").write_text("keep")
    excluded = host / "out/repeat-1/arm-a/openclaw-profiles"
    excluded.mkdir()
    (excluded / "local").write_text("keep profile")
    old = remote / "out/repeat-1/arm-a/run/results/old.json"
    old.unlink()
    shutil.rmtree(remote / "eval")
    write_result(remote, "new", False)
    result = collect(tmp_path, remote)
    assert result.returncode == 0, result.stderr
    assert (host / "operator-notes").read_text() == "keep"
    assert (excluded / "local").read_text() == "keep profile"
    assert not (host / "out/repeat-1/arm-a/run/results/old.json").exists()
    assert not (host / "eval").exists()
    report = tmp_path / "report.json"
    result = subprocess.run([sys.executable, str(SCRIPTS / "analyze_runs.py"), "--runs",
                             str(tmp_path / "runs"), "--out", str(report)],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    counts = json.loads(report.read_text())["agent_self_report_only_not_solve_rate"]["a"]
    assert counts == {"instances": 1, "success_self_report": 0, "patch_produced_self_report": 0}


@pytest.mark.parametrize("fail", ["out", "eval", "logs"])
def test_transfer_failure_keeps_previous_collection(tmp_path: Path, fail: str) -> None:
    remote = tmp_path / "remote"
    (remote / "logs").mkdir(parents=True)
    (remote / "eval").mkdir()
    (remote / "eval/result").write_text("old")
    write_result(remote, "old", True)
    assert collect(tmp_path, remote).returncode == 0
    host = tmp_path / "runs/host1-fixture"
    (remote / "eval/result").write_text("new")
    (remote / "out/repeat-1/arm-a/run/results/old.json").unlink()
    write_result(remote, "new", False)
    result = collect(tmp_path, remote, fail)
    assert result.returncode != 0
    assert (host / "eval/result").read_text() == "old"
    assert (host / "out/repeat-1/arm-a/run/results/old.json").exists()
    assert not (host / "out/repeat-1/arm-a/run/results/new.json").exists()


def test_existing_collection_lock_preserves_result(tmp_path: Path) -> None:
    remote = tmp_path / "remote"
    (remote / "logs").mkdir(parents=True)
    write_result(remote, "old", True)
    assert collect(tmp_path, remote).returncode == 0
    (tmp_path / ".l4-collect-lock-host1-fixture").mkdir()
    write_result(remote, "new", False)
    result = collect(tmp_path, remote)
    assert result.returncode != 0
    assert "lock exists" in result.stdout
    assert not (tmp_path / "runs/host1-fixture/out/repeat-1/arm-a/run/results/new.json").exists()
