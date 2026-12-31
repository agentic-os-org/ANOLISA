"""Check the local latency report without imposing a timing threshold."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from aw_sdk import AwError
from tool_latency import MODES, MODULE, check_rounds, measure, summarize


class ToolLatencyTests(unittest.IsolatedAsyncioTestCase):
    def test_paired_deltas_precede_nearest_rank_percentiles(self) -> None:
        rows = [
            {"direct": 1, "wrapper": 8, "profile": 4},
            {"direct": 5, "wrapper": 6, "profile": 9},
            {"direct": 3, "wrapper": 5, "profile": 5},
        ]
        summary = summarize(rows)
        self.assertEqual(summary["wrapper"]["latency_ns"], {"p50": 6, "p95": 8})
        self.assertEqual(summary["wrapper"]["added_ns"], {"p50": 2, "p95": 7})

    async def test_observation_limit_includes_warmup(self) -> None:
        check_rounds(samples=59, warmup=5)
        with (
            patch("tool_latency.start_aw_service") as start,
            self.assertRaisesRegex(ValueError, "64 rounds"),
        ):
            await measure(Path("."), samples=60, warmup=5, observe_only=True)
        start.assert_not_called()

    async def test_failed_startup_leaves_no_module(self) -> None:
        with (
            patch("tool_latency.start_aw_service", side_effect=RuntimeError("startup failed")),
            self.assertRaisesRegex(RuntimeError, "startup failed"),
        ):
            await measure(Path("."), samples=1, warmup=0, observe_only=True)
        self.assertNotIn(MODULE, sys.modules)

    async def test_failed_install_releases_finder_module_and_service(self) -> None:
        finders = list(sys.meta_path)
        service = object()
        with (
            patch("tool_latency.start_aw_service", return_value=(service, "socket", "log")),
            patch("tool_latency.stop_service") as stop,
            patch("aw_sdk.profile_source.Patch.install", side_effect=RuntimeError),
            self.assertRaisesRegex(AwError, "source_install_failed"),
        ):
            await measure(Path("."), samples=1, warmup=0, observe_only=True)
        self.assertNotIn(MODULE, sys.modules)
        self.assertEqual(sys.meta_path, finders)
        stop.assert_called_once_with(service)

    @unittest.skipUnless("AW_TEST_BINARY" in os.environ, "requires AW_TEST_BINARY")
    async def test_counts_include_warmup_but_timings_exclude_it(self) -> None:
        for observe_only in (True, False):
            with self.subTest(observe_only=observe_only), tempfile.TemporaryDirectory(dir="/tmp") as tmp:
                report = await measure(Path(tmp), samples=1, warmup=1, observe_only=observe_only)
                self.assertEqual(report["verified_calls_per_mode"], 2)
                self.assertEqual(report["verified_denials"], 0 if observe_only else 2)
                self.assertEqual(report["verified_provider_calls"], 0 if observe_only else 16)
                self.assertEqual(len(report["rounds_ns"]), 1)
                self.assertEqual(set(report["rounds_ns"][0]), set(MODES))
