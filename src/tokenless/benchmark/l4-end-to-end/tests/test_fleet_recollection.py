# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

"""Exercise the operator's collect and report commands with a local transport."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

L4 = Path(__file__).resolve().parents[1]
SCRIPTS = L4 / "assets" / "scripts"


@pytest.fixture
def fleet(tmp_path):
    operator, remote = tmp_path / "operator", tmp_path / "remote"
    scripts = operator / "assets" / "scripts"
    scripts.mkdir(parents=True)
    (operator / "assets" / "instances").mkdir()
    shutil.copy2(SCRIPTS / "remote_fleet.sh", scripts)
    (remote / "logs").mkdir(parents=True)
    # Run the real rsync sender and receiver on this machine. Only the SSH
    # transport is replaced, so file deletion and exclusion rules are exercised.
    tools = tmp_path / "bin"
    tools.mkdir()
    ssh = tools / "ssh"
    ssh.write_text(
        '#!/bin/sh\nwhile [ "$#" -gt 0 ]; do\n'
        '  case "$1" in fixture|root@fixture) shift; exec sh -c "$*";; esac\n'
        "  shift\ndone\nexit 1\n"
    )
    ssh.chmod(0o755)
    scp = tools / "scp"
    scp.write_text(
        '#!/bin/sh\nwhile [ "$#" -gt 2 ]; do shift; done\ncp "${1#*:}" "$2"\n'
    )
    scp.chmod(0o755)
    env = dict(
        os.environ,
        PATH=str(tools) + os.pathsep + os.environ["PATH"],
        L4_HOSTS="fixture",
        L4_SSH_USER="root",
        L4_SSH_KEY="",
        L4_DASHSCOPE_KEYS="",
        L4_REMOTE_WORK=str(remote),
    )

    def collect(*, check=True):
        result = subprocess.run(
            ["bash", str(scripts / "remote_fleet.sh"), "collect"],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        if check:
            assert result.returncode == 0, result.stdout + result.stderr
        return result

    return operator / "runs", remote, collect


def write_result(remote, case, seconds, succeeded):
    repeat = remote / "out" / "repeat-1"
    arm = repeat / "arm-a"
    results = arm / "run" / "results"
    results.mkdir(parents=True, exist_ok=True)
    (repeat / "sweep-summary.txt").write_text(
        "[sweep] sweep repeat=1 arms=a instances=1\n"
        "[sweep] all arms produced evidence-backed results\n"
    )
    (arm / "report.json").write_text(json.dumps({"instances": {}, "totals": {}}))
    (results / f"{case}.json").write_text(
        json.dumps(
            {
                "instance_id": case,
                "success": succeeded,
                "patch_produced": succeeded,
                "duration_seconds": seconds,
            }
        )
    )
    return arm


def report(runs):
    out = runs.parent / "analysis.json"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "analyze_runs.py"),
            "--runs",
            str(runs),
            "--out",
            str(out),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(out.read_text())


def test_recollect_after_retry_publishes_only_current_attempt(fleet):
    runs, remote, collect = fleet
    arm = write_result(remote, "first", 90, True)
    collect()
    first = report(runs)
    assert (
        first["agent_self_report_only_not_solve_rate"]["a"][
            "patch_produced_self_report"
        ]
        == 1
    )

    # remote_run.sh archives run/ when retrying this arm and builds a new tree.
    archive = arm / "previous-attempts" / "attempt-1"
    archive.parent.mkdir()
    (arm / "run").rename(archive)
    write_result(remote, "replacement", 30, False)
    collect()
    second = report(runs)
    assert second["agent_self_report_only_not_solve_rate"]["a"] == {
        "instances": 1,
        "patch_produced_self_report": 0,
        "success_self_report": 0,
    }
    assert second["totals_by_arm"]["a"]["median_duration_seconds"] == 30
    assert (
        runs / "host1-fixture" / archive.relative_to(remote) / "results/first.json"
    ).is_file()


def test_disappearing_evaluation_is_withheld_after_recollection(fleet):
    runs, remote, collect = fleet
    arm = write_result(remote, "kept", 45, True)
    (arm / "selection.json").write_text(
        json.dumps({"instance_ids": ["kept"], "attempt_complete": True})
    )
    predictions = arm / "run/preds.json"
    predictions.write_text(json.dumps({"kept": {"model_patch": "patch"}}))
    score = remote / "eval/repeat-1-arm-a"
    (score / "evaluate").mkdir(parents=True)
    (score / ".eval-complete").write_text(
        f"{hashlib.sha256(predictions.read_bytes()).hexdigest()} run1\n"
    )
    (score / "evaluate/model.run1.json").write_text(
        json.dumps(
            {
                "submitted_instances": 1,
                "completed_instances": 1,
                "resolved_ids": ["kept"],
            }
        )
    )

    def cell():
        path = runs.parent / "solve.json"
        subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "analyze_solve_rate.py"),
                "--evals",
                str(runs),
                "--runs",
                str(runs),
                "--out",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        return json.loads(path.read_text())["per_repeat_arm"]["repeat1-arma"]

    collect()
    assert cell()["solve_rate_pct"] == 100
    shutil.rmtree(remote / "eval")
    collect()
    current = cell()
    assert current["evaluation_complete"] is False
    assert current["solve_rate_pct"] is None
    assert current["unscored_ids"] == ["kept"]


def test_changed_same_size_evidence_and_owned_paths(fleet):
    runs, remote, collect = fleet
    arm = write_result(remote, "case", 10, True)
    log = remote / "logs/cleanup.provenance"
    log.write_text("old\n")
    os.utime(log, (1700000000, 1700000000))
    (remote / "shard.provenance").write_text("old-shard")
    profile = arm / "run/openclaw-profiles"
    profile.mkdir()
    (profile / "raw.sqlite").write_bytes(b"remote-only")
    collect()
    host = runs / "host1-fixture"
    assert not (host / profile.relative_to(remote)).exists()
    note = host / "operator-notes.txt"
    note.write_text("local only")
    scratch = host / profile.relative_to(remote)
    scratch.mkdir()
    (scratch / "local.txt").write_text("local profile")

    (remote / "shard.provenance").unlink()
    (remote / "local-work.txt").write_text("outside collection")
    log.write_text("new\n")
    os.utime(log, (1700000000, 1700000000))
    collect()
    assert (host / "logs/cleanup.provenance").read_text() == "new\n"
    assert not (host / "shard.provenance").exists()
    assert not (host / "local-work.txt").exists()
    assert note.read_text() == "local only"
    assert sorted(p.name for p in scratch.iterdir()) == ["local.txt"]


@pytest.mark.parametrize("missing", ["logs", "out", "remote", "late-transfer-error"])
def test_unsuccessful_recollection_preserves_previous_snapshot(fleet, missing):
    runs, remote, collect = fleet
    arm = write_result(remote, "original", 15, True)
    collect()
    shutil.rmtree(arm / "run")
    write_result(remote, "replacement", 60, False)
    if missing == "remote":
        remote.rename(remote.with_name("unavailable"))
    elif missing == "late-transfer-error":
        # A receiver may have written files before rsync reports an I/O error.
        # Preserve the real transfer and inject that final status on its return.
        receiver = remote.parent / "bin/rsync"
        binary = shutil.which("rsync")
        assert binary
        receiver.write_text(f'#!/bin/sh\n"{binary}" "$@" || exit $?\nexit 23\n')
        receiver.chmod(0o755)
    else:
        shutil.rmtree(remote / missing)
    failed = collect(check=False)
    assert failed.returncode != 0
    if missing == "logs":
        assert "provenance is incomplete" in failed.stdout
    measured = report(runs)["agent_self_report_only_not_solve_rate"]["a"]
    assert measured == {
        "instances": 1,
        "patch_produced_self_report": 1,
        "success_self_report": 1,
    }
    current = runs / "host1-fixture" / arm.relative_to(remote) / "run/results"
    assert sorted(p.name for p in current.iterdir()) == ["original.json"]
    assert not list(runs.glob(".collect.*"))
