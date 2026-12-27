# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1] / "assets/scripts/analyze_reproducibility.py"
)


def write_repeat(root, repeat, attempts):
    path = root / "out" / f"repeat-{repeat}"
    arm = path / "arm-a"
    (arm / "run/results").mkdir(parents=True)
    with (path / "sweep-summary.txt").open("w", encoding="utf-8") as summary:
        for name, temp in attempts:
            field = "" if temp is None else f" temperature={temp}"
            summary.write(
                f"[sweep] sweep repeat={repeat} arms={name} instances=1{field}\n"
            )
            summary.write(
                f"[sweep] --- arm {name}  config=test flags=none port=direct\n"
            )
            summary.write(
                "[sweep] all arms produced evidence-backed results under out\n"
            )
    (arm / "report.json").write_text(
        json.dumps({"instances": {"case": {"prompt_tokens": 100 * repeat}}})
    )
    (arm / "run/results/case.json").write_text(
        '{"instance_id":"case","success":true,"patch_produced":true}'
    )


@pytest.mark.parametrize(
    ("first", "second", "greedy"),
    [
        ("0", [("a", "0.0")], True),
        (".0", [("a", "+0")], True),
        ("0e0", [("a", "0")], True),
        ("0", [("a", "0 temperature=0.7")], False),
        ("0", [("a", "invalid")], False),
        ("0.7", [("a", "0.7")], False),
        ("0", [("a", "0.7")], False),
        ("0.7", [("a", "0")], False),
        ("0", [("a", "0.0001")], False),
        ("0", [("a", None)], False),
        ("0", [("a", "unset")], False),
        ("0", [("a", "0"), ("a", "0.7")], False),
        ("0", [("a", "0.7"), ("a", "0"), ("b", "0.7")], True),
    ],
)
def test_method_uses_only_compared_attempts(tmp_path, first, second, greedy):
    write_repeat(tmp_path / "host1", 1, [("a", first)])
    write_repeat(tmp_path / "host1", 2, second)
    # This host has no pair, so its temperature must not affect the method.
    write_repeat(tmp_path / "host2", 1, [("a", "0.7")])
    output = tmp_path / "report.json"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--runs",
            str(tmp_path),
            "--repeats",
            "1,2",
            "--out",
            str(output),
        ],
        check=True,
        timeout=15,
    )
    report = json.loads(output.read_bytes())
    assert ("greedy" in report["method"]) is greedy
    assert ("temp=0" in report["method"]) is greedy
    assert report["by_arm"]["a"]["instances_compared"] == 1
    assert report["by_arm"]["a"]["prompt_tokens_cv_pct"]["median"] == 33.33


def test_summary_records_effective_temperature():
    source = SCRIPT.with_name("remote_run.sh").read_text(encoding="utf-8")
    header = next(
        line for line in source.splitlines() if line.startswith('note "sweep repeat=')
    )
    assert "temperature=${L4_TEMPERATURE:-0}" in header
