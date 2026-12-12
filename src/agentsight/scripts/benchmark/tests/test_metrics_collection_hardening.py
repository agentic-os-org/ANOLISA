"""Hardening regressions for metric collection, h2load parsing, and stats."""

from __future__ import annotations

import csv
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SINGLE_RUN_DIR = Path(__file__).parents[1] / "single_run"
if str(SINGLE_RUN_DIR) not in sys.path:
    sys.path.insert(0, str(SINGLE_RUN_DIR))

import benchmark_stats  # noqa: E402
import collect_metrics  # noqa: E402
import h2load_stats  # noqa: E402


class TestCollectMetricsHardening(unittest.TestCase):
    """Verify procfs races, malformed lines, encoding, and startup CPU drain."""

    def test_socket_count_survives_closing_fd_toctou(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fd_dir = Path(tmp)
            for idx in range(128):
                os.symlink(f"socket:[{1000 + idx}]", fd_dir / str(idx))
            closing_fd = fd_dir / "999"
            os.symlink("socket:[9999]", closing_fd)
            os.symlink("pipe:[123]", fd_dir / "1000")
            (fd_dir / "regular").write_text("not-a-link", encoding="utf-8")

            entries = list(fd_dir.iterdir())
            original_iterdir = Path.iterdir
            original_readlink = os.readlink

            def fake_iterdir(path: Path) -> object:
                if path == Path("/proc/4242/fd"):
                    return iter(entries)
                return original_iterdir(path)

            def fake_readlink(path: os.PathLike[str] | str) -> str:
                if Path(path) == closing_fd:
                    raise FileNotFoundError("descriptor closed mid-iteration")
                return original_readlink(path)

            with (
                mock.patch.object(Path, "iterdir", fake_iterdir),
                mock.patch.object(collect_metrics.os, "readlink", fake_readlink),
            ):
                self.assertEqual(collect_metrics.socket_count(4242), 128)

    def test_socket_count_handles_unreadable_dir_and_is_symlink_oserror(self) -> None:
        original_iterdir = Path.iterdir

        def denied_iterdir(path: Path) -> object:
            if path == Path("/proc/4242/fd"):
                raise PermissionError("proc fd unreadable")
            return original_iterdir(path)

        with mock.patch.object(Path, "iterdir", denied_iterdir):
            self.assertEqual(collect_metrics.socket_count(4242), 0)

        with tempfile.TemporaryDirectory() as tmp:
            fd_dir = Path(tmp)
            good_fd = fd_dir / "1"
            bad_fd = fd_dir / "2"
            os.symlink("socket:[1]", good_fd)
            os.symlink("socket:[2]", bad_fd)
            entries = [bad_fd, good_fd]
            original_is_symlink = Path.is_symlink

            def flaky_iterdir(path: Path) -> object:
                if path == Path("/proc/4242/fd"):
                    return iter(entries)
                return original_iterdir(path)

            def flaky_is_symlink(path: Path) -> bool:
                if path == bad_fd:
                    raise OSError("transient stat error")
                return original_is_symlink(path)

            with (
                mock.patch.object(Path, "iterdir", flaky_iterdir),
                mock.patch.object(Path, "is_symlink", flaky_is_symlink),
            ):
                self.assertEqual(collect_metrics.socket_count(4242), 1)

    def test_read_cpu_ticks_rejects_stat_without_comm_closing_paren(self) -> None:
        malformed = "123 worker R " + " ".join(str(i) for i in range(1, 25))
        with mock.patch.object(Path, "read_text", lambda *a, **kw: malformed):
            self.assertIsNone(collect_metrics.read_cpu_ticks(123))

        valid_fields = ["R"] + ["0"] * 10 + ["12", "18"] + ["0"] * 10
        valid = "123 (worker ) name) " + " ".join(valid_fields)
        with mock.patch.object(Path, "read_text", lambda *a, **kw: valid):
            self.assertEqual(collect_metrics.read_cpu_ticks(123), 30)

    def test_non_utf8_procfs_stat_and_internal_metrics_do_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stat_file = root / "stat"
            fields = [b"R"] + [b"0"] * 25
            fields[11] = b"12"
            fields[12] = b"34"
            fields[19] = b"98765"
            stat_file.write_bytes(b"123 (bad\xffcomm) " + b" ".join(fields) + b"\n")

            prom_file = root / "internal-metrics.prom"
            prom_file.write_bytes(
                b"# non-utf8\xffcomment\n"
                b"agentsight_event_channel_length 19\n"
                b"completed=7\n"
            )

            original_read_text = Path.read_text

            def fake_read_text(path: Path, *args: object, **kwargs: object) -> str:
                if path == Path("/proc/123/stat"):
                    return original_read_text(stat_file, *args, **kwargs)
                return original_read_text(path, *args, **kwargs)

            with mock.patch.object(Path, "read_text", fake_read_text):
                self.assertEqual(
                    collect_metrics.read_process_identity(123),
                    collect_metrics.ProcessIdentity(123, 98765),
                )
                self.assertEqual(collect_metrics.read_cpu_ticks(123), 46)

            self.assertEqual(
                collect_metrics.read_internal_metrics(prom_file),
                {"channel_length": "19", "completed": "7"},
            )
            self.assertEqual(collect_metrics.read_internal_metrics(None), {})
            self.assertEqual(collect_metrics.read_internal_metrics(root / "missing.prom"), {})

    def test_final_drain_sample_suppresses_startup_cpu_spike_when_loop_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "metrics.csv"
            original_exists = Path.exists
            clock = iter([10.0, 10.0001, 10.0002])
            tick_calls = 0

            def fake_exists(path: Path, *args: object, **kwargs: object) -> bool:
                return path == Path("/proc/123") or original_exists(path, *args, **kwargs)

            def fake_ticks(_pid: int) -> int:
                nonlocal tick_calls
                tick_calls += 1
                if tick_calls == 1:
                    # Simulate SIGTERM arriving right before the sampling loop starts.
                    collect_metrics.STOP = True
                    return 100
                return 101

            argv = ["collect_metrics.py", "--pid=123", f"--output={output}", "--duration=0"]
            with (
                mock.patch.object(collect_metrics, "STOP", False),
                mock.patch.object(collect_metrics.signal, "signal", lambda *a: None),
                mock.patch.object(Path, "exists", fake_exists),
                mock.patch.object(
                    collect_metrics,
                    "read_process_identity",
                    lambda pid: collect_metrics.ProcessIdentity(pid, 500),
                ),
                mock.patch.object(
                    collect_metrics,
                    "read_status",
                    lambda _pid: {"VmRSS": 2048, "Threads": 2},
                ),
                mock.patch.object(collect_metrics, "read_cpu_ticks", fake_ticks),
                mock.patch.object(collect_metrics, "fd_count", lambda _pid: 5),
                mock.patch.object(collect_metrics, "socket_count", lambda _pid: 2),
                mock.patch.object(collect_metrics.time, "monotonic", lambda: next(clock)),
                mock.patch.object(sys, "argv", argv),
            ):
                self.assertEqual(collect_metrics.main(), 0)

            with output.open(encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["process_alive"], "1")
            self.assertEqual(rows[0]["cpu_pct"], "")
            self.assertEqual(rows[0]["cpu_interval_seconds"], "")

    def test_final_drain_sample_keeps_cpu_interval_after_periodic_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "metrics.csv"
            original_exists = Path.exists
            clock = iter([10.0, 10.0001, 10.0002, 11.0001, 11.0002])
            ticks = iter([100, 101, 111])

            def fake_exists(path: Path, *args: object, **kwargs: object) -> bool:
                return path == Path("/proc/123") or original_exists(path, *args, **kwargs)

            def stop_after_first_sleep(_interval: float) -> None:
                collect_metrics.STOP = True

            argv = ["collect_metrics.py", "--pid=123", f"--output={output}", "--duration=0"]
            with (
                mock.patch.object(collect_metrics, "STOP", False),
                mock.patch.object(collect_metrics.signal, "signal", lambda *a: None),
                mock.patch.object(Path, "exists", fake_exists),
                mock.patch.object(
                    collect_metrics,
                    "read_process_identity",
                    lambda pid: collect_metrics.ProcessIdentity(pid, 500),
                ),
                mock.patch.object(
                    collect_metrics,
                    "read_status",
                    lambda _pid: {"VmRSS": 2048, "Threads": 2},
                ),
                mock.patch.object(collect_metrics, "read_cpu_ticks", lambda _pid: next(ticks)),
                mock.patch.object(collect_metrics, "fd_count", lambda _pid: 5),
                mock.patch.object(collect_metrics, "socket_count", lambda _pid: 2),
                mock.patch.object(collect_metrics.time, "monotonic", lambda: next(clock)),
                mock.patch.object(collect_metrics.time, "sleep", stop_after_first_sleep),
                mock.patch.object(sys, "argv", argv),
            ):
                self.assertEqual(collect_metrics.main(), 0)

            with output.open(encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["cpu_pct"], "")
            self.assertEqual(rows[0]["cpu_interval_seconds"], "")
            expected_cpu = 10.0 / os.sysconf(os.sysconf_names["SC_CLK_TCK"]) * 100.0
            self.assertAlmostEqual(float(rows[1]["cpu_pct"]), expected_cpu, places=2)
            self.assertAlmostEqual(float(rows[1]["cpu_interval_seconds"]), 1.0, places=4)


class TestH2loadStatsHardening(unittest.TestCase):
    """Verify h2load regex tightening, finite guards, and unreadable paths."""

    def test_duration_ms_rejects_overflow_and_malformed_tokens(self) -> None:
        self.assertIsNone(h2load_stats.duration_ms("9" * 400 + "s"))
        self.assertIsNone(h2load_stats.duration_ms("9" * 308 + "s"))
        self.assertIsNone(h2load_stats.duration_ms("9" * 400 + "us"))
        self.assertIsNone(h2load_stats.duration_ms("1.2.3ms"))
        self.assertAlmostEqual(h2load_stats.duration_ms("120us"), 0.12)
        self.assertAlmostEqual(h2load_stats.duration_ms("1.25s"), 1250.0)

    def test_summarize_h2load_handles_malformed_and_overflow_throughput(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            malformed = Path(tmp) / "malformed.txt"
            malformed.write_text(
                "finished in 1.10s, 1.2.3 req/s, 10.65KB/s\n"
                "requests: 10 total, 10 started, 10 done, 10 succeeded, "
                "0 failed, 0 errored, 0 timeout\n",
                encoding="utf-8",
            )
            parsed = h2load_stats.summarize_h2load(malformed)
            self.assertTrue(parsed["available"])
            self.assertEqual(parsed["requests"], 10)
            self.assertIsNone(parsed["throughput"])

            overflow = Path(tmp) / "overflow.txt"
            huge = "9" * 400
            overflow.write_text(
                f"finished in 1.10s, {huge} req/s, 10.65KB/s\n"
                f"time for request: 120us {huge}s 12.50ms 2.00ms\n",
                encoding="utf-8",
            )
            parsed_overflow = h2load_stats.summarize_h2load(overflow)
            self.assertIsNone(parsed_overflow["throughput"])
            self.assertAlmostEqual(parsed_overflow["latency"]["min"], 0.12)
            self.assertIsNone(parsed_overflow["latency"]["max"])
            self.assertAlmostEqual(parsed_overflow["latency"]["avg"], 12.5)

            integer_qps = Path(tmp) / "integer.txt"
            integer_qps.write_text("finished in 1.00s, 250 req/s\n", encoding="utf-8")
            self.assertEqual(h2load_stats.summarize_h2load(integer_qps)["throughput"], 250.0)

    def test_summarize_h2load_handles_none_missing_directory_and_unreadable(self) -> None:
        self.assertFalse(h2load_stats.summarize_h2load(None)["available"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(h2load_stats.summarize_h2load(root / "missing.txt")["available"])
            self.assertFalse(h2load_stats.summarize_h2load(root)["available"])

            unreadable = root / "unreadable.txt"
            unreadable.write_text("finished in 1.00s, 10 req/s\n", encoding="utf-8")
            original_read_text = Path.read_text

            def deny_read(path: Path, *args: object, **kwargs: object) -> str:
                if path == unreadable:
                    raise PermissionError("cannot read h2load output")
                return original_read_text(path, *args, **kwargs)

            with mock.patch.object(Path, "read_text", deny_read):
                summary = h2load_stats.summarize_h2load(unreadable)
            self.assertFalse(summary["available"])
            self.assertIsNone(summary["throughput"])
            self.assertEqual(summary["requests"], 0)


class TestBenchmarkStatsHardening(unittest.TestCase):
    """Verify percentile validation, non-finite filtering, and overflow guards."""

    def test_percentile_rejects_invalid_fractions(self) -> None:
        class FloatOnly:
            def __init__(self, value: float) -> None:
                self._value = value

            def __float__(self) -> float:
                return self._value

        invalid_fractions: list[object] = [
            -0.01,
            1.01,
            95,
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            10**1000,
            "0.5",
            FloatOnly(1.5),
            FloatOnly(-0.1),
        ]
        for bad in invalid_fractions:
            with self.assertRaises(ValueError):
                benchmark_stats.percentile([1.0, 2.0, 3.0], bad)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                benchmark_stats.percentile([], bad)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                benchmark_stats._percentile_from_sorted([1.0, 2.0], bad)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                benchmark_stats._percentile_from_sorted([], bad)  # type: ignore[arg-type]

        self.assertEqual(benchmark_stats.percentile([10.0, 20.0, 30.0], 0.0), 10.0)
        self.assertEqual(benchmark_stats.percentile([10.0, 20.0, 30.0], 1.0), 30.0)
        half: object = FloatOnly(0.5)
        self.assertEqual(
            benchmark_stats.percentile([10.0, 20.0, 30.0], half),  # type: ignore[arg-type]
            20.0,
        )
        self.assertIsNone(benchmark_stats._percentile_from_sorted([], 0.5))

    def test_percentile_and_stats_filter_non_finite_before_single_sort(self) -> None:
        mixed = [float("nan"), 9.0, float("inf"), 1.0, float("-inf"), 5.0]
        self.assertEqual(benchmark_stats.percentile(mixed, 0.5), 5.0)
        self.assertIsNone(benchmark_stats.percentile([float("nan"), float("inf")], 0.95))

        sorts: list[int] = []
        original_sorted = sorted

        def counted_sorted(values: list[float]) -> list[float]:
            sorts.append(len(values))
            return original_sorted(values)

        with mock.patch.object(benchmark_stats, "sorted", counted_sorted, create=True):
            summary = benchmark_stats.stats(mixed)

        self.assertEqual(sorts, [3])
        self.assertEqual(
            summary,
            {
                "first": 9.0,
                "last": 5.0,
                "min": 1.0,
                "avg": 5.0,
                "p50": 5.0,
                "p95": 9.0,
                "p99": 9.0,
                "max": 9.0,
            },
        )
        all_bad = benchmark_stats.stats([float("nan"), float("inf"), float("-inf")])
        self.assertTrue(all(value is None for value in all_bad.values()))

        huge_summary = benchmark_stats.stats([1e308, 1e308])
        self.assertEqual(huge_summary["min"], 1e308)
        self.assertEqual(huge_summary["max"], 1e308)
        self.assertIsNone(huge_summary["avg"])

        int_overflow = benchmark_stats.stats([10**1000, 4.0, 8.0])
        self.assertEqual(int_overflow["min"], 4.0)
        self.assertEqual(int_overflow["max"], 8.0)
        self.assertEqual(int_overflow["avg"], 6.0)

    def test_linear_slope_filters_non_finite_and_guards_extreme_overflow(self) -> None:
        filtered = benchmark_stats.linear_slope(
            [(0.0, float("nan")), (1.0, 2.0), (2.0, 4.0), (3.0, float("inf"))]
        )
        self.assertAlmostEqual(filtered, 7200.0)
        self.assertIsNone(benchmark_stats.linear_slope([(0.0, float("nan")), (1.0, 2.0)]))
        self.assertIsNone(benchmark_stats.linear_slope([(float("inf"), 1.0), (1.0, 2.0)]))
        self.assertAlmostEqual(
            benchmark_stats.linear_slope([(0.0, 1e200), (1.0, 1e200)]),
            0.0,
        )

        overflow_cases = [
            [(0.0, 0.0), (1e200, 1e200)],
            [(0.0, 0.0), (1.0, 1e306)],
            [(0.0, 0.0), (1e150, 1e200)],
            [(-1e308, 0.0), (1e308, 1.0)],
            [(-10**308, 0.0), (10**308, 1.0)],
            [(0.0, 1e308), (1.0, 1e308)],
            [(0.0, 0.0), (1e154, 1.0), (-1e154, 2.0)],
            [(5.0, 1.0), (5.0, 2.0)],
        ]
        for samples in overflow_cases:
            self.assertIsNone(benchmark_stats.linear_slope(samples))


if __name__ == "__main__":
    unittest.main()


def test_timestamped_prometheus_samples_keep_counts(tmp_path):
    path = tmp_path / "metrics.txt"
    path.write_text(
        "agentsight_events_completed_total 13 1700000000000\n"
        'agentsight_ffi_dropped_total{reason="bytes"} 4 1700000000000\n'
        'agentsight_ffi_dropped_total{reason="count"} 2\n'
        "agentsight_event_channel_length 9 invalid\n",
        encoding="utf-8",
    )
    assert collect_metrics.read_internal_metrics(path) == {"completed": "13", "ffi_dropped": "6.0"}
