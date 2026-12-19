# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import json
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
def test_conflicting_result_copies_preserve_previous_report(
    tmp_path: Path, script: str, selection: list[str]
) -> None:
    runs = tmp_path / "runs[restored]"
    host = runs / "host1"
    completed = {
        "instance_id": "case-1",
        "success": True,
        "patch_produced": True,
        "duration_seconds": 1,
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
                {"instances": {"case-1": {"prompt_tokens": tokens, "requests": 2}}},
            )
            write_json(
                base / "run/run_metadata.json",
                {
                    "started_at": "2026-12-08T12:00:00Z",
                    "ended_at": "2026-12-08T13:00:00Z",
                },
            )
            write_json(base / "run/results/case.json", completed)
        write_json(
            repeat / "arm-b/run/openclaw-tokenless-evidence/case-1.json",
            {"strong": True},
        )
    copy = host / "out/repeat-1/arm-a/run/results/case-archive.json"
    copy.write_text(json.dumps(completed, indent=2, sort_keys=True), encoding="utf-8")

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
        assert report["paired_prompt_tokens"]["guard_clean_pool"]["b"]["n"] == 1
    else:
        assert report["by_arm"]["a"]["instances_compared"] == 1
        assert report["by_arm"]["a"]["verdict_flips"] == 0

    write_json(
        copy,
        {**completed, "success": False, "patch_produced": False, "duration_seconds": 9},
    )
    failed = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", timeout=15
    )
    assert failed.returncode == 1, failed.stdout + failed.stderr
    assert "conflicting L4 results for instance 'case-1'" in failed.stderr
    assert "case.json" in failed.stderr and "case-archive.json" in failed.stderr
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
