#!/usr/bin/env python3
"""Crawl times written by crawl_docs.py must be readable in any time zone."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

# Avoid writing .pyc files into the tracked skill directory (keeps test_raw_packaging clean).
sys.dont_write_bytecode = True

SCRIPTS_DIR = (
    Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
)
# POSIX TZ strings need no zoneinfo database; their sign is inverted.
SHANGHAI, UTC, NEW_YORK = "CST-8", "UTC0", "EST5"
NOW = datetime(2026, 12, 19, 6, 43, 7, 654321, tzinfo=timezone.utc)


def _load(name: str) -> types.ModuleType:
    stubs = {mod: types.ModuleType(mod) for mod in ("requests", "bs4", "markdownify")}
    stubs["bs4"].BeautifulSoup = object
    spec = importlib.util.spec_from_file_location(
        f"anolisa_{name}_timestamps", SCRIPTS_DIR / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
    return module


@unittest.skipUnless(hasattr(time, "tzset"), "requires time.tzset")
class CrawlTimeZoneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = _load("crawl_docs")
        cls.check_docs = _load("check_docs")

    def setUp(self) -> None:
        # Cleanups run in reverse: restore TZ first, then reload it.
        self.addCleanup(time.tzset)
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cache = Path(directory.name)

    def _enter(self, module: types.ModuleType, zone: str, now: datetime):
        os.environ["TZ"] = zone
        time.tzset()
        clock = mock.Mock(wraps=datetime)
        clock.now.side_effect = lambda tz=None: (
            now.astimezone(tz) if tz else now.astimezone().replace(tzinfo=None)
        )
        return mock.patch.object(module, "datetime", clock)

    def _write(self, zone: str, now: datetime = NOW) -> None:
        with self._enter(self.crawl_docs, zone, now):
            for name, url in self.crawl_docs.DOC_URLS:
                self.crawl_docs.save_markdown_file(
                    {"title": name, "full_url": url, "last_modified": "", "content": "ok"},
                    self.cache / f"{name}.md",
                )

    def _check(self, zone: str, now: datetime = NOW):
        with self._enter(self.check_docs, zone, now):
            return self.check_docs.check_freshness(self.cache)

    def _saved_time(self, zone: str) -> datetime | None:
        with self._enter(self.check_docs, zone, NOW):
            return self.check_docs.get_crawl_time(self.cache / "faq.md")

    def test_saved_time_is_the_same_instant_in_every_zone(self) -> None:
        for writer in (SHANGHAI, UTC, NEW_YORK):
            self._write(writer)
            for reader in (SHANGHAI, UTC, NEW_YORK):
                with self.subTest(writer=writer, reader=reader):
                    self.assertEqual(self._saved_time(reader), NOW.replace(microsecond=0))
                    fresh, message = self._check(reader)
                    self.assertIs(fresh, True, message)

    def test_header_keeps_local_wall_time_with_its_offset(self) -> None:
        self._write(SHANGHAI)
        header = (self.cache / "faq.md").read_text(encoding="utf-8").splitlines()[2]
        self.assertEqual(header, "> **爬取时间**: 2026-12-19T14:43:07+08:00")

    def test_repeated_daylight_saving_hour_is_unambiguous(self) -> None:
        zone = "EST5EDT,M3.2.0,M11.1.0"
        # Both instants read 01:30 on the local clock.
        for hour in (5, 6):
            with self.subTest(hour=hour):
                instant = datetime(2026, 11, 1, hour, 30, tzinfo=timezone.utc)
                self._write(zone, instant)
                self.assertEqual(self._saved_time(UTC), instant)

    def test_summary_distinguishes_repeated_local_hours(self) -> None:
        zone = "EST5EDT,M3.2.0,M11.1.0"
        page = {
            "title": "FAQ", "full_url": "/faq", "last_modified": "", "content": "ok"
        }
        for hour in (5, 6):
            instant = NOW.replace(month=11, day=1, hour=hour, minute=30, second=0)
            with (
                self.subTest(hour=hour),
                self._enter(self.crawl_docs, zone, instant),
                mock.patch.object(self.crawl_docs, "DOC_URLS", [("faq", "/faq")]),
                mock.patch.object(
                    self.crawl_docs, "get_page_content", return_value="html"
                ),
                mock.patch.object(
                    self.crawl_docs, "extract_markdown", return_value=page
                ),
                mock.patch.object(self.crawl_docs.time, "sleep"),
                mock.patch("builtins.print"),
            ):
                self.crawl_docs.crawl_all_docs(self.cache)
                path = self.cache / "crawl_summary.json"
                summary = json.loads(path.read_text(encoding="utf-8"))
                for entry in (summary, summary["results"][0]):
                    stamp = datetime.fromisoformat(entry["crawl_time"])
                    self.assertEqual(stamp, instant)
                    self.assertEqual(
                        stamp.utcoffset(), instant.astimezone().utcoffset()
                    )

    def test_expiry_and_future_limits_hold_across_zones(self) -> None:
        week = timedelta(days=self.check_docs.MAX_DAYS)
        second = timedelta(seconds=1)
        for label, age, expected, reason in (
            ("limit", week, True, "时效性良好"),
            ("expired", week + second, False, "文档过期"),
            ("future", -second, False, "时间戳晚于当前时间"),
        ):
            self._write(SHANGHAI, NOW.replace(microsecond=0) - age)
            for reader in (SHANGHAI, UTC, NEW_YORK):
                with self.subTest(case=label, reader=reader):
                    fresh, message = self._check(reader, NOW.replace(microsecond=0))
                    self.assertIs(fresh, expected, message)
                    self.assertIn(reason, message)

    def test_old_cache_without_an_offset_still_uses_local_time(self) -> None:
        self._write(SHANGHAI)
        legacy = self.cache / "faq.md"
        legacy.write_text("> **爬取时间**: 2026-12-19 14:43:07\n", encoding="utf-8")
        self.assertEqual(self._saved_time(SHANGHAI), NOW.replace(microsecond=0))
        self.assertIs(self._check(SHANGHAI)[0], True)
        # The old record does not say which zone it used, so do not guess.
        self.assertIs(self._check(UTC)[0], False)


if __name__ == "__main__":
    unittest.main()
