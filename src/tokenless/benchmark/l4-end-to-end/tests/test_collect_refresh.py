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


def collect(workspace: Path, remote: Path, fail: str = "", *, fail_publish: bool = False,
            fail_restore: bool = False, fail_lock: bool = False) -> subprocess.CompletedProcess:
    source = Path(os.environ.get("L4_COLLECT_TEST_SOURCE", SCRIPTS / "remote_fleet.sh")).read_text()
    start = source.index("collect_one() (") if "collect_one() (" in source else source.index("phase_collect() {")
    end = source.index("\n# ---------------------------------------------------------------------------", start)
    harness = r'''HOSTS=(fixture); SSH_PW=(); SSH_OPTS=()
say() { echo "$*"; }
rsh() {
    case "$*" in
        *'if test -d'*)
            if [ "$LEGACY_PROBE" = 1 ]; then
                if [ -d "$L4_REMOTE_WORK/eval" ]; then echo present; else echo absent; fi
            else
                echo 'login banner'; bash -c "$2"
            fi ;;
        *) [ -d "$L4_REMOTE_WORK/eval" ] ;;
    esac
}
scp() { return 1; }
mkdir() {
    case "$*" in *'.l4-collect-lock-'*) if [ "$FAIL_LOCK" = 1 ]; then echo 'simulated disk full' >&2; return 1; fi ;; esac
    command mkdir "$@"
}
mv() {
    case "$2" in
        */.l4-collect.*) if [ "$FAIL_PUBLISH" = 1 ]; then echo 'simulated publish failure' >&2; return 1; fi ;;
        */.l4-collect-backup.*) if [ "$FAIL_RESTORE" = 1 ]; then echo 'simulated restore failure' >&2; return 1; fi ;;
    esac
    command mv "$@"
}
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
                 L4_SSH_USER="fixture", FAIL_PATH=fail,
                 FAIL_PUBLISH=str(int(fail_publish)), FAIL_RESTORE=str(int(fail_restore)),
                 FAIL_LOCK=str(int(fail_lock)),
                 LEGACY_PROBE=str(int("echo L4_EVAL_PRESENT" not in source))),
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
    assert not list(tmp_path.glob(".l4-collect*"))
    assert collect(tmp_path, remote).returncode == 0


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


def test_lock_creation_error_is_not_reported_as_existing_lock(tmp_path: Path) -> None:
    remote = tmp_path / "remote"
    remote.mkdir()
    result = collect(tmp_path, remote, fail_lock=True)
    assert result.returncode != 0
    assert "cannot create lock" in result.stdout and "lock exists" not in result.stdout
    assert "simulated disk full" in result.stderr


@pytest.mark.parametrize("fail_restore", [False, True])
def test_publish_failure_reports_and_recovers_backup(tmp_path: Path, fail_restore: bool) -> None:
    remote = tmp_path / "remote"
    (remote / "logs").mkdir(parents=True)
    write_result(remote, "old", True)
    assert collect(tmp_path, remote).returncode == 0
    host = tmp_path / "runs/host1-fixture"
    (host / "operator-notes").write_text("keep")
    excluded = host / "out/openclaw-profiles"
    excluded.mkdir()
    (excluded / "local").write_text("keep profile")
    write_result(remote, "new", False)
    result = collect(tmp_path, remote, fail_publish=True, fail_restore=fail_restore)
    assert result.returncode != 0
    assert "cannot publish" in result.stdout
    assert not (tmp_path / ".l4-collect-lock-host1-fixture").exists()
    assert not list(tmp_path.glob(".l4-collect.*"))
    backups = list(tmp_path.glob(".l4-collect-backup.*"))
    if fail_restore:
        assert len(backups) == 1 and str(backups[0]) in result.stdout
        assert "restore FAILED" in result.stdout
        restored = backups[0]
    else:
        assert not backups
        assert "previous collection restored" in result.stdout
        restored = host
    assert (restored / "operator-notes").read_text() == "keep"
    assert (restored / "out/openclaw-profiles/local").read_text() == "keep profile"
    assert (restored / "out/repeat-1/arm-a/run/results/old.json").exists()
    assert not (restored / "out/repeat-1/arm-a/run/results/new.json").exists()


def test_host_directory_mode_is_preserved(tmp_path: Path) -> None:
    remote = tmp_path / "remote"
    (remote / "logs").mkdir(parents=True)
    write_result(remote, "old", True)
    assert collect(tmp_path, remote).returncode == 0
    host = tmp_path / "runs/host1-fixture"
    host.chmod(0o750)
    assert collect(tmp_path, remote).returncode == 0
    assert host.stat().st_mode & 0o777 == 0o750


def test_evaluation_probe_handles_remote_path_with_spaces_and_quotes(tmp_path: Path) -> None:
    remote = tmp_path / "remote's workspace"
    (remote / "logs").mkdir(parents=True)
    (remote / "eval").mkdir()
    (remote / "eval/result").write_text("current")
    write_result(remote, "one", True)
    result = collect(tmp_path, remote)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "runs/host1-fixture/eval/result").read_text() == "current"


def test_collector_artifacts_are_ignored_by_git(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git required")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    shutil.copy(SCRIPTS.parents[1] / ".gitignore", tmp_path / ".gitignore")
    for name in (".l4-collect.test/data", ".l4-collect-backup.test/data",
                 ".l4-collect-lock-host/test", ".l4-profiles.test"):
        result = subprocess.run(["git", "-C", str(tmp_path), "check-ignore", "-q", name], check=False)
        assert result.returncode == 0, name
