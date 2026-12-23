"""Unreadable or non-UTF-8 guide pages must not look like missing timestamps."""

import importlib.util
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others"
    / "anolisa-guide"
    / "scripts"
    / "check_docs.py"
)
SPEC = importlib.util.spec_from_file_location("check_docs_unreadable_md", SCRIPT)
CHECK_DOCS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHECK_DOCS)

STAMP = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def write_cache(directory, count=13):
    directory.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        (directory / ("page-%02d.md" % index)).write_text(
            "**爬取时间**: %s\n" % STAMP,
            encoding="utf-8",
        )


class UnreadableMarkdownTest(unittest.TestCase):
    def test_one_unreadable_page_is_reported_as_unreadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_cache(root)
            target = root / "page-03.md"
            target.chmod(0)
            try:
                fresh, message = CHECK_DOCS.check_freshness(root)
            finally:
                target.chmod(0o644)
        if os.geteuid() == 0:
            self.skipTest("root can still read mode 000 files")
        self.assertIsNone(fresh)
        self.assertIn("无法读取文档 page-03.md", message)
        self.assertNotIn("有效时间戳", message)
        self.assertNotIn("文档不完整", message)

    def test_invalid_utf8_page_is_reported_as_invalid_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_cache(root)
            (root / "page-01.md").write_bytes(b"\xff\xfe not utf-8\n")
            fresh, message = CHECK_DOCS.check_freshness(root)
        self.assertIsNone(fresh)
        self.assertIn("文档不是有效的 UTF-8（page-01.md）", message)
        self.assertNotIn("有效时间戳", message)

    def test_readable_fresh_cache_still_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_cache(root)
            fresh, message = CHECK_DOCS.check_freshness(root)
        self.assertTrue(fresh, message)

    def test_missing_timestamp_still_counts_as_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_cache(root)
            (root / "page-02.md").write_text("no timestamp here\n", encoding="utf-8")
            fresh, message = CHECK_DOCS.check_freshness(root)
        self.assertIsNone(fresh)
        self.assertIn("有效时间戳 12/13", message)

    def test_every_unreadable_page_is_still_reported_as_unreadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_cache(root)
            for path in root.glob("*.md"):
                path.chmod(0)
            try:
                fresh, message = CHECK_DOCS.check_freshness(root)
            finally:
                for path in root.glob("*.md"):
                    path.chmod(0o644)
        if os.geteuid() == 0:
            self.skipTest("root can still read mode 000 files")
        self.assertIsNone(fresh)
        self.assertIn("无法读取文档", message)
        self.assertNotIn("无法解析时间戳", message)

    def test_invalid_utf8_is_not_treated_as_a_missing_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_cache(root)
            (root / "page-12.md").write_bytes(b"\xff\n")
            fresh, message = CHECK_DOCS.check_freshness(root)
        self.assertIsNone(fresh)
        self.assertIn("page-12.md", message)
        self.assertNotIn("12/13", message)

    def test_get_crawl_time_still_returns_none_for_unreadable_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "page.md"
            target.write_text("**爬取时间**: %s\n" % STAMP, encoding="utf-8")
            target.chmod(0)
            try:
                parsed = CHECK_DOCS.get_crawl_time(target)
            finally:
                target.chmod(0o644)
        if os.geteuid() == 0:
            self.skipTest("root can still read mode 000 files")
        self.assertIsNone(parsed)

    def test_unreadable_page_message_includes_the_os_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_cache(root)
            target = root / "page-00.md"
            target.chmod(0)
            try:
                fresh, message = CHECK_DOCS.check_freshness(root)
            finally:
                target.chmod(0o644)
        if os.geteuid() == 0:
            self.skipTest("root can still read mode 000 files")
        self.assertIsNone(fresh)
        self.assertIn("page-00.md", message)
        self.assertRegex(message, "Permission denied|Operation not permitted|无法读取文档")

    def test_invalid_utf8_after_large_prefix_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_cache(root)
            body = "**爬取时间**: %s\n" % STAMP + ("x" * 9000) + "\n"
            (root / "page-04.md").write_bytes(body.encode("utf-8") + b"\xff")
            fresh, message = CHECK_DOCS.check_freshness(root)
        self.assertIsNone(fresh)
        self.assertIn("文档不是有效的 UTF-8（page-04.md）", message)

    def test_two_unreadable_pages_are_reported_as_unreadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_cache(root)
            (root / "page-01.md").write_bytes(b"\xff first")
            (root / "page-02.md").write_bytes(b"\xff second")
            fresh, message = CHECK_DOCS.check_freshness(root)
        self.assertIsNone(fresh)
        self.assertIn("文档不是有效的 UTF-8", message)
        self.assertNotIn("有效时间戳", message)

    def test_incomplete_directory_is_still_reported_before_read_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_cache(root, count=12)
            fresh, message = CHECK_DOCS.check_freshness(root)
        self.assertIsNone(fresh)
        self.assertIn("文档不完整（12/13）", message)


if __name__ == "__main__":
    unittest.main()
