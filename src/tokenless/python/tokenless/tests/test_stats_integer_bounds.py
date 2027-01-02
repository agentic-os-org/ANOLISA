"""Integer bounds for the Python statistics client."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from anolisa_tokenless import StatsNotFoundError, TokenlessStats
from anolisa_tokenless import stats as stats_module


class StatsIntegerBoundsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(prefix="tokenless-stats-bounds-")
        self.addCleanup(self.temporary_directory.cleanup)
        self.stats = TokenlessStats(Path(self.temporary_directory.name))

    def test_out_of_range_limits_raise_value_error(self) -> None:
        too_large = stats_module._MAX_NATIVE_COUNT + 1
        for call in (
            lambda: self.stats.summary(limit=too_large),
            lambda: self.stats.list(limit=too_large),
            lambda: self.stats.compare("base", "active", limit=too_large),
        ):
            with self.assertRaisesRegex(ValueError, "positive integer"):
                call()

    def test_out_of_range_record_ids_raise_value_error(self) -> None:
        too_large = stats_module._MAX_RECORD_ID + 1
        for call in (
            lambda: self.stats.show(too_large),
            lambda: self.stats.diff(record_id=too_large),
        ):
            with self.assertRaisesRegex(ValueError, "record_id"):
                call()

    def test_out_of_range_context_raises_value_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "non-negative"):
            self.stats.diff(record_id=1, context=stats_module._MAX_USIZE + 1)

    @unittest.skipUnless(sys.maxsize == (1 << 63) - 1, "requires a 64-bit native usize")
    def test_diff_accepts_values_between_sqlite_and_usize_ceilings(self) -> None:
        with self.assertRaises(StatsNotFoundError):
            self.stats.diff(record_id=1, context=1 << 63)
        with self.assertRaises(StatsNotFoundError):
            self.stats.diff(session_id="missing-session", limit=1 << 63)
        with self.assertRaisesRegex(ValueError, "positive integer"):
            self.stats.diff(session_id="missing-session", limit=1 << 64)
        with self.assertRaisesRegex(ValueError, "non-negative"):
            self.stats.diff(record_id=1, context=1 << 64)

    def test_native_upper_bounds_are_accepted(self) -> None:
        self.assertEqual(stats_module._MAX_RECORD_ID, (1 << 63) - 1)
        self.assertEqual(stats_module._MAX_USIZE, (sys.maxsize << 1) | 1)
        self.assertEqual(
            stats_module._MAX_NATIVE_COUNT,
            min(stats_module._MAX_RECORD_ID, stats_module._MAX_USIZE),
        )
        stats_module._validate_limit(stats_module._MAX_NATIVE_COUNT)
        stats_module._validate_limit(stats_module._MAX_USIZE, sqlite_bound=False)
        stats_module._validate_record_id(stats_module._MAX_RECORD_ID)
        stats_module._validate_context(stats_module._MAX_USIZE)


if __name__ == "__main__":
    unittest.main()
