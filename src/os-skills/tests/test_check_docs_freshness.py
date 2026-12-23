#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for naive and offset-aware documentation timestamps."""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

# Avoid putting bytecode into the shipped skill directory during CI discovery.
sys.dont_write_bytecode = True
SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_docs


NOW = datetime(2026, 10, 2, 12, tzinfo=timezone.utc)


class FreshnessTimestampTests(unittest.TestCase):
    def check_stamps(self, stamps):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            for index in range(13):
                (folder / f"{index}.md").write_text(
                    "**爬取时间**: " + stamps[index % len(stamps)], encoding="utf-8")
            with patch.object(check_docs, "datetime", wraps=datetime) as clock:
                clock.now.side_effect = lambda tz=None: (
                    NOW.astimezone(tz)
                    if tz is not None
                    else NOW.astimezone().replace(tzinfo=None)
                )
                return check_docs.check_freshness(folder)

    def test_recent_offset_timestamp(self):
        for stamp in ("2026-10-02T12:00:00+00:00", "2026-10-02T20:00:00+08:00"):
            with self.subTest(stamp=stamp):
                self.assertIs(self.check_stamps([stamp])[0], True)

    def test_old_offset_timestamp(self):
        fresh, message = self.check_stamps(["2026-09-01T20:00:00+08:00"])
        self.assertIs(fresh, False)
        self.assertIn("文档过期", message)

    def test_future_offset_timestamp_is_rejected(self):
        fresh, message = self.check_stamps(
            ["2026-10-02T20:00:00+08:00", "2026-10-02T20:00:01+08:00"]
        )
        self.assertIs(fresh, False)
        self.assertIn("时间戳晚于当前时间", message)

    def test_mixed_legacy_and_offset_timestamps(self):
        legacy = datetime(2026, 9, 1, 12).strftime("%Y-%m-%d %H:%M:%S")
        self.assertIs(self.check_stamps([legacy, "2026-10-02T12:00:00+00:00"])[0], True)

    def test_legacy_parser_uses_local_time_not_an_assumed_utc(self):
        naive = datetime(2026, 10, 2, 12)
        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory) / "legacy.md"
            doc.write_text(
                f"**爬取时间**: {naive:%Y-%m-%d %H:%M:%S}", encoding="utf-8"
            )
            parsed = check_docs.get_crawl_time(doc)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.tzinfo, timezone.utc)
        self.assertEqual(parsed, naive.astimezone(timezone.utc))

    def test_legacy_timestamps_keep_local_time_interpretation(self):
        recent = (NOW - timedelta(minutes=1)).astimezone()
        old = recent - timedelta(days=30)
        self.assertIs(self.check_stamps([recent.strftime("%Y-%m-%d %H:%M:%S")])[0], True)
        self.assertIs(self.check_stamps([old.strftime("%Y-%m-%d %H:%M:%S")])[0], False)

    def test_offset_timestamps_at_expiry_boundary(self) -> None:
        cutoff = NOW - timedelta(days=check_docs.MAX_DAYS)
        # The same instant falls on different calendar dates in these zones.
        zones = (timezone(timedelta(hours=-8)), timezone(timedelta(hours=14)))
        for seconds, expected in ((-1, False), (0, True), (1, True)):
            with self.subTest(seconds=seconds):
                instant = cutoff + timedelta(seconds=seconds)
                stamps = [instant.astimezone(zone).isoformat() for zone in zones]
                fresh, message = self.check_stamps(stamps)
                self.assertIs(fresh, expected, message)

    def test_extreme_utc_dates_still_reject_the_cache(self) -> None:
        for stamp, reason in (
            ("9999-12-31T23:59:59+00:00", "时间戳晚于当前时间"),
            ("0001-01-01T00:00:00+00:00", "文档过期"),
        ):
            with self.subTest(stamp=stamp):
                fresh, message = self.check_stamps([stamp])
                self.assertIs(fresh, False)
                self.assertIn(reason, message)

    def test_long_first_line_does_not_hide_timestamp_on_later_physical_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory) / "long-header.md"
            doc.write_text(
                "# " + ("x" * (10 * 4096)) + "\n\n> **爬取时间**: 2026-10-02T12:00:00Z\n",
                encoding="utf-8",
            )
            parsed = check_docs.get_crawl_time(doc)
        self.assertEqual(parsed, NOW)

    def test_timestamp_beyond_tenth_physical_line_is_still_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory) / "late-stamp.md"
            doc.write_text(
                "\n" * 10 + "> **爬取时间**: 2026-10-02T12:00:00Z\n",
                encoding="utf-8",
            )
            self.assertIsNone(check_docs.get_crawl_time(doc))


class UnreadableMarkdownFreshnessTests(unittest.TestCase):
    """A cached page that cannot be read as UTF-8 must not pass as healthy."""

    def build(self, folder, count):
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        for index in range(count):
            (folder / f"page{index}.md").write_text(
                f"# Page {index}\n\n**爬取时间**: {stamp}\n\nbody\n", encoding="utf-8"
            )
        return stamp

    def test_extra_page_does_not_hide_a_non_utf8_page(self):
        for count in (13, 14, 16):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                self.build(folder, count)
                (folder / "page0.md").write_bytes(b"\xff\xfe not utf-8")
                fresh, message = check_docs.check_freshness(folder)
                self.assertIsNone(fresh, message)
                self.assertIn("UTF-8", message)
                self.assertIn("page0.md", message)

    def test_invalid_bytes_after_the_timestamp_header_are_detected(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            stamp = self.build(folder, 14)
            body = f"**爬取时间**: {stamp}\n" + "line\n" * 20
            (folder / "page3.md").write_bytes(body.encode("utf-8") + b"\xff")
            fresh, message = check_docs.check_freshness(folder)
            self.assertIsNone(fresh, message)
            self.assertIn("page3.md", message)

    @unittest.skipUnless(
        os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0,
        "requires non-root POSIX permissions",
    )
    def test_unreadable_page_is_reported_by_name(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            self.build(folder, 14)
            target = folder / "page5.md"
            target.chmod(0)
            try:
                fresh, message = check_docs.check_freshness(folder)
            finally:
                target.chmod(0o644)
            self.assertIsNone(fresh, message)
            self.assertIn("page5.md", message)

    def test_unreadable_page_still_fails_when_another_page_lacks_a_timestamp(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            self.build(folder, 15)
            (folder / "page0.md").write_bytes(b"\xff\xfe not utf-8")
            (folder / "page14.md").write_text("no timestamp here\n", encoding="utf-8")
            fresh, message = check_docs.check_freshness(folder)
            self.assertIsNone(fresh, message)
            self.assertIn("UTF-8", message)
            self.assertIn("page0.md", message)

    def test_incomplete_ratio_still_names_the_unreadable_page(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            self.build(folder, 13)
            (folder / "page0.md").write_bytes(b"\xff\xfe not utf-8")
            (folder / "page1.md").write_text("no timestamp here\n", encoding="utf-8")
            fresh, message = check_docs.check_freshness(folder)
            self.assertIsNone(fresh, message)
            self.assertIn("11/13", message)
            self.assertIn("page0.md", message)

    def test_readable_utf8_pages_including_bom_stay_healthy(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            stamp = self.build(folder, 13)
            (folder / "page1.md").write_text(
                f"\ufeff**爬取时间**: {stamp}\n\n中文内容\n", encoding="utf-8"
            )
            fresh, message = check_docs.check_freshness(folder)
            self.assertIs(fresh, True, message)


if __name__ == "__main__":
    unittest.main()
