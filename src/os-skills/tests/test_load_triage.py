"""Regression tests for the monitor-perf load-triage skill."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1] / "monitor-perf" / "load-triage"
SCRIPT = SKILL_DIR / "scripts" / "load_triage.py"
SKILL = SKILL_DIR / "SKILL.md"
QUICKREF = SKILL_DIR / "references" / "quickref.md"


def _resources(**overrides):
    base = {
        "cpu": {"steal_pct": 0.5, "iowait_pct": 1.0, "busy_pct": 12.0},
        "memory": {"available_pct": 55.0, "dirty_pct": 2.0, "swap_used_kb": 0},
        "psi": None,
        "load": {"load1": 1.1, "procs_running": 2, "cores": 8},
        "vmstat_delta": {"pswpin": 0, "pgscan_direct": 0},
    }
    for key, value in overrides.items():
        base[key] = value
    return base


def _run_from(resources):
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / "snapshot.json"
        snapshot.write_text(
            json.dumps({"resources": resources, "meta": {"interval_s": 1.0}}),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--from", str(snapshot), "--json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


class VerdictTests(unittest.TestCase):
    def test_cpu_steal(self):
        report = _run_from(_resources(cpu={"steal_pct": 12.0, "iowait_pct": 2.0, "busy_pct": 30.0}))
        self.assertEqual(report["verdict"], "cpu-steal")
        self.assertIn("cpu.steal_pct=12.0", report["evidence"])

    def test_io_saturated_by_iowait(self):
        report = _run_from(_resources(cpu={"steal_pct": 0.0, "iowait_pct": 31.2, "busy_pct": 20.0}))
        self.assertEqual(report["verdict"], "io-saturated")
        self.assertIn("cpu.iowait_pct=31.2", report["evidence"])

    def test_io_saturated_by_psi(self):
        psi = {"io": {"some": {"avg10": 44.6}}}
        report = _run_from(_resources(psi=psi))
        self.assertEqual(report["verdict"], "io-saturated")
        self.assertIn("psi.io.some_avg10=44.6", report["evidence"])

    def test_memory_pressure_by_available(self):
        report = _run_from(_resources(memory={"available_pct": 3.1, "dirty_pct": 1.0, "swap_used_kb": 0}))
        self.assertEqual(report["verdict"], "memory-pressure")
        self.assertIn("memory.available_pct=3.1", report["evidence"])

    def test_memory_pressure_by_swap_in(self):
        report = _run_from(_resources(vmstat_delta={"pswpin": 5, "pgscan_direct": 0}))
        self.assertEqual(report["verdict"], "memory-pressure")
        self.assertIn("vmstat_delta.pswpin=5", report["evidence"])

    def test_cpu_saturated_with_queue(self):
        report = _run_from(_resources(
            cpu={"steal_pct": 0.0, "iowait_pct": 2.0, "busy_pct": 95.0},
            load={"load1": 24.0, "procs_running": 30, "cores": 8},
        ))
        self.assertEqual(report["verdict"], "cpu-saturated")
        self.assertIn("load.procs_running=30", report["evidence"])

    def test_writeback_pressure(self):
        report = _run_from(_resources(memory={"available_pct": 40.0, "dirty_pct": 25.0, "swap_used_kb": 0}))
        self.assertEqual(report["verdict"], "writeback-pressure")

    def test_no_bottleneck(self):
        report = _run_from(_resources())
        self.assertEqual(report["verdict"], "no-bottleneck")
        self.assertTrue(report["next_steps"])

    def test_priority_steal_over_iowait(self):
        report = _run_from(_resources(cpu={"steal_pct": 9.0, "iowait_pct": 25.0, "busy_pct": 40.0}))
        self.assertEqual(report["verdict"], "cpu-steal")
        self.assertNotIn("cpu.iowait_pct=25.0", report["evidence"])


class SampleTests(unittest.TestCase):
    def test_sample_against_fake_proc(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "stat").write_text(
                "cpu  100 0 100 1000 0 0 0 0 0 0\ncpu0 100 0 100 1000 0 0 0 0 0 0\n",
                encoding="utf-8",
            )
            (root / "loadavg").write_text("0.40 0.50 0.60 2/300 12345\n", encoding="utf-8")
            (root / "meminfo").write_text(
                "MemTotal:       16000000 kB\nMemAvailable:   12000000 kB\n"
                "SwapTotal:       4000000 kB\nSwapFree:        4000000 kB\n"
                "Dirty:              999 kB\nWriteback:            0 kB\n",
                encoding="utf-8",
            )
            (root / "vmstat").write_text("pswpin 0\npswpout 0\npgscan_direct 0\npgsteal_direct 0\n", encoding="utf-8")
            (root / "version").write_text("Linux version 6.6.0-test\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "--proc", str(root), "--interval", "0.1", "--json"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertFalse(report["meta"]["psi_available"])
        self.assertEqual(report["resources"]["load"]["procs_running"], 2)
        self.assertEqual(report["resources"]["memory"]["available_pct"], 75.0)
        self.assertEqual(report["verdict"], "no-bottleneck")

    def test_missing_proc_root_fails(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--proc", "/nonexistent-proc-root", "--json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(proc.returncode, 2)

    def test_bad_snapshot_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "--from", str(bad), "--json"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
            )
        self.assertEqual(proc.returncode, 2)


class DocumentationTests(unittest.TestCase):
    def test_skill_frontmatter_and_thresholds(self):
        text = SKILL.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        self.assertIn("name: load-triage", text)
        for verdict in ("cpu-steal", "io-saturated", "memory-pressure",
                        "cpu-saturated", "writeback-pressure", "no-bottleneck"):
            self.assertIn(verdict, text)
        self.assertIn("THRESHOLDS", text)

    def test_quickref_matches_priority_order(self):
        text = QUICKREF.read_text(encoding="utf-8")
        order = [text.index(v) for v in (
            "`cpu-steal`", "`io-saturated`", "`memory-pressure`",
            "`cpu-saturated`", "`writeback-pressure`", "`no-bottleneck`",
        )]
        self.assertEqual(order, sorted(order))

    def test_documented_json_flag_exists(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--help"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(proc.returncode, 0)
        for flag in ("--interval", "--json", "--from", "--proc"):
            self.assertIn(flag, proc.stdout)


if __name__ == "__main__":
    unittest.main()
