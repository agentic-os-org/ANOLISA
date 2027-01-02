# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import shutil
import subprocess
from pathlib import Path


def test_fleet_status_counts_only_sweep_records(tmp_path: Path) -> None:
    fleet = Path(__file__).parents[1] / "assets/scripts/remote_fleet.sh"
    source = fleet.read_text(encoding="utf-8")
    phase = source[source.index("phase_status() {") : source.index("phase_collect() {")]
    repeat = tmp_path / "out/repeat-1"
    repeat.mkdir(parents=True)
    (repeat / "sweep-summary.txt").write_text(
        "[sweep] --- arm b\n"
        "  [result] failed 'c': 'GUARD FAILED'\n"
        "  [evidence] not strong: '[sweep]   runner rc=1'\n"
        "    failed c: GUARD FAILED\n"
        "[sweep]   runner rc=0 elapsed=3s\n"
        "  GUARD FAILED: activation not strong\n"
        "[sweep]   GUARD FAILED: cannot publish token report for arm b at /x/report.json\n"
    )
    script = (
        "HOSTS=(fixture); L4_REMOTE_WORK=.; L4_REPEAT=1\n"
        "rsh() { bash -s; }\n" + phase + "\nphase_status"
    )
    status = subprocess.check_output(
        [shutil.which("bash") or "bash", "-c", script], cwd=tmp_path, text=True
    )
    assert "guard_failures=2" in status.split()
    assert "arms_finished=1" in status.split()
