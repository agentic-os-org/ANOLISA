# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import errno
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "assets" / "scripts"


def write_json(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


@pytest.mark.parametrize(
    ("script", "selection"),
    [
        ("analyze_runs", ["--repeat", "1"]),
        ("analyze_reproducibility", ["--repeats", "1,2"]),
    ],
)
@pytest.mark.parametrize("iid", ["case-1", "team/project/case-1"])
def test_conflicting_result_copies_preserve_previous_report(
    tmp_path: Path, script: str, selection: list[str], iid: str
) -> None:
    runs = tmp_path / "runs[restored]"
    host = runs / "host1"
    filename = f"{iid}.json" if "/" in iid else "case.json"
    completed = {
        "instance_id": iid,
        "success": True,
        "patch_produced": True,
        "duration_seconds": 1,
        "openclaw_returncode": 0,
    }
    for number in (1, 2):
        repeat = host / "out" / f"repeat-{number}"
        repeat.mkdir(parents=True)
        (repeat / "sweep-summary.txt").write_text(
            f"[sweep] sweep repeat={number} arms=a,b instances=1\n"
            "[sweep] all arms produced evidence-backed results\n",
            encoding="utf-8",
        )
        for arm, tokens in (("a", 100), ("b", 50)):
            base = repeat / f"arm-{arm}"
            write_json(
                base / "report.json",
                {"instances": {iid: {"prompt_tokens": tokens, "requests": 2}}},
            )
            write_json(
                base / "run/run_metadata.json",
                {
                    "started_at": "2026-12-08T12:00:00Z",
                    "ended_at": "2026-12-08T13:00:00Z",
                },
            )
            results = base / "run/results"
            write_json(results / filename, completed)
            # A nested copy at an unrelated path is not a saved instance.
            write_json(results / "backup/case.json", {**completed, "success": False})
            write_json(results / "backup/old.json", {**completed, "instance_id": "old"})
            (results / "backup/partial.json").write_text("{", encoding="utf-8")
        write_json(
            repeat / "arm-b/run/openclaw-tokenless-evidence/case.json",
            {"strong": True},
        )
    copy = host / "out/repeat-1/arm-a/run/results/case-archive.json"

    output = tmp_path / "report.json"
    command = [
        sys.executable,
        "-X",
        "utf8",
        str(SCRIPTS / f"{script}.py"),
        "--runs",
        str(runs),
        "--out",
        str(output),
        *selection,
    ]
    clean = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", timeout=15
    )
    assert clean.returncode == 0, clean.stderr
    previous = output.read_bytes()
    report = json.loads(previous)
    if script == "analyze_runs":
        assert "N=1 distinct instances" in report["platform"]
        assert report["paired_prompt_tokens"]["guard_clean_pool"]["b"]["n"] == 1
    else:
        assert report["by_arm"]["a"]["instances_compared"] == 1
        assert report["by_arm"]["a"]["verdict_flips"] == 0

    copy.write_text(json.dumps(completed, indent=2, sort_keys=True), encoding="utf-8")
    repeated = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", timeout=15
    )
    assert repeated.returncode == 0, repeated.stderr
    assert output.read_bytes() == previous

    for change in [
        {"success": False, "patch_produced": False, "duration_seconds": 9},
        {"openclaw_returncode": False},
        {"openclaw_returncode": 0.0},
        {"success": 1},
    ]:
        write_json(copy, {**completed, **change})
        failed = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", timeout=15
        )
        assert failed.returncode == 1, (change, failed.stdout, failed.stderr)
        assert f"conflicting L4 results for instance {iid!r}" in failed.stderr
        assert str(Path(filename)) in failed.stderr
        assert "case-archive.json" in failed.stderr
        assert "move the extra copy" in failed.stderr
        assert output.read_bytes() == previous

    for contents, message in [
        ("{", "cannot read L4 result"),
        ("[]", "needs a nonempty instance_id"),
        ("{}", "needs a nonempty instance_id"),
        ('{"instance_id": ""}', "needs a nonempty instance_id"),
    ]:
        copy.write_text(contents, encoding="utf-8")
        invalid = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", timeout=15
        )
        assert invalid.returncode == 1, (contents, invalid.stderr)
        assert message in invalid.stderr and copy.name in invalid.stderr
        assert output.read_bytes() == previous


@pytest.mark.parametrize("blocked", ["results", "team", "team/case.json"])
def test_incomplete_scan_cannot_select_a_flat_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked: str
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from l4_run_results import iter_instance_results, load_instance_results

    root = tmp_path / "run/results"
    assert load_instance_results(tmp_path) == {}
    flat = {"instance_id": "team/case", "success": False}
    write_json(root / "archive.json", flat)
    write_json(root / "team/case.json", {**flat, "success": True})
    with pytest.raises(SystemExit, match="conflicting L4 results"):
        load_instance_results(tmp_path)

    # Simulate a partial restore even when the test runs as root.
    target = root if blocked == "results" else root / blocked
    owner, name = (Path, "open") if target.is_file() else (os, "scandir")
    original = getattr(owner, name)

    def deny(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path) == target:
            raise PermissionError(errno.EACCES, "access denied", str(target))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(owner, name, deny)
    with pytest.raises(SystemExit, match="cannot (read|scan) L4 result") as error:
        load_instance_results(tmp_path)
    assert str(target) in str(error.value)
    available = list(iter_instance_results(tmp_path, strict=False))
    assert [doc for _, _, doc in available] == ([] if target == root else [flat])
