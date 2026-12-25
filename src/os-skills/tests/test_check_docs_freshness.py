#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for naive and offset-aware documentation timestamps."""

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

    def test_title_with_crawl_prefix_does_not_override_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory) / "title-prefix.md"
            doc.write_text(
                "# 数据爬取: 2026-10-02 12:00:00\n\n"
                "> **爬取时间**: 2026-09-01T12:00:00Z\n",
                encoding="utf-8",
            )
            parsed = check_docs.get_crawl_time(doc)
        self.assertEqual(parsed, datetime(2026, 9, 1, 12, tzinfo=timezone.utc))

    def test_multiline_title_still_finds_metadata_in_header_window(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory) / "multiline-title.md"
            doc.write_text(
                "# " + "\n".join(f"Title line {index}" for index in range(12)) + "\n\n"
                "> **爬取时间**: 2026-10-02T12:00:00Z\n",
                encoding="utf-8",
            )
            parsed = check_docs.get_crawl_time(doc)
        self.assertEqual(parsed, NOW)

    def test_blank_lines_inside_title_do_not_hide_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory) / "blank-title.md"
            doc.write_text(
                "# " + "\n" * 10 + "\n> **爬取时间**: 2026-10-02T12:00:00Z\n",
                encoding="utf-8",
            )
            parsed = check_docs.get_crawl_time(doc)
        self.assertEqual(parsed, NOW)

    def test_title_only_crawl_prefix_has_no_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory) / "title-only.md"
            doc.write_text("# 数据爬取: 2026-10-02 12:00:00\n", encoding="utf-8")
            self.assertIsNone(check_docs.get_crawl_time(doc))

    def test_prose_crawl_prefix_is_not_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory) / "prose.md"
            doc.write_text(
                "# Title\n\n正文 爬取: 2026-10-02 12:00:00\n", encoding="utf-8"
            )
            self.assertIsNone(check_docs.get_crawl_time(doc))

    def test_metadata_directly_after_title_without_blank_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory) / "compact.md"
            doc.write_text(
                "# Title\n**爬取时间**: 2026-10-02T12:00:00Z\n", encoding="utf-8"
            )
            parsed = check_docs.get_crawl_time(doc)
        self.assertEqual(parsed, NOW)

    def _write_valid_pages(self, folder: Path, count: int) -> None:
        stamp = NOW.isoformat()
        for index in range(count):
            (folder / f"page{index}.md").write_text(
                f"**爬取时间**: {stamp}\nbody\n", encoding="utf-8"
            )

    def _run_with_fixed_clock(self, folder: Path):
        with patch.object(check_docs, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda tz=None: (
                NOW.astimezone(tz)
                if tz is not None
                else NOW.astimezone().replace(tzinfo=None)
            )
            return check_docs.check_freshness(folder)

    def test_non_utf8_extra_page_rejects_cache_and_names_file(self) -> None:
        for name, payload in (
            ("whole-file", b"\xff\xfe bad"),
            (
                "after-header",
                (f"**爬取时间**: {NOW.isoformat()}\n" + "\n" * 12).encode("utf-8")
                + b"\xff\xfe bad",
            ),
        ):
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                self._write_valid_pages(folder, 13)
                (folder / "broken.md").write_bytes(payload)
                fresh, message = self._run_with_fixed_clock(folder)
                self.assertIsNone(fresh, message)
                self.assertIn("broken.md", message)

    def test_unreadable_extra_page_rejects_cache_and_names_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            self._write_valid_pages(folder, 13)
            target = folder / "locked.md"
            target.write_text(f"**爬取时间**: {NOW.isoformat()}\n", encoding="utf-8")
            real_open = Path.open

            def fake_open(path_self: Path, *args, **kwargs):
                if path_self == target:
                    raise PermissionError(13, "Permission denied", str(path_self))
                return real_open(path_self, *args, **kwargs)

            with patch.object(Path, "open", fake_open):
                fresh, message = self._run_with_fixed_clock(folder)
            self.assertIsNone(fresh, message)
            self.assertIn("locked.md", message)


if __name__ == "__main__":
    unittest.main()
