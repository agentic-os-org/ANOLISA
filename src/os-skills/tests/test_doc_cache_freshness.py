#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Regression tests for the complete guide cache required by #4657."""

import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

# The packaging tests expect the skill directory to contain no bytecode.
sys.dont_write_bytecode = True
SCRIPTS_DIR = (
    Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
)
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_docs
from doc_manifest import REQUIRED_DOC_NAMES


class DocumentCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.cache_dir = Path(self.temp_dir.name)
        for name in REQUIRED_DOC_NAMES:
            self.write_document(name)

    def write_document(self, name: str, age_days: int = 0) -> None:
        timestamp = (datetime.now() - timedelta(days=age_days)).strftime("%Y-%m-%d %H:%M:%S")
        (self.cache_dir / f"{name}.md").write_text(
            f"# Guide\n\n> **爬取时间**: {timestamp}\n", encoding="utf-8"
        )

    def test_new_document_cannot_mask_expired_required_documents(self) -> None:
        for name in REQUIRED_DOC_NAMES[1:]:
            self.write_document(name, 30)
        self.assertIs(check_docs.check_freshness(self.cache_dir)[0], False)

    def test_single_expired_document_invalidates_the_cache(self) -> None:
        self.write_document(REQUIRED_DOC_NAMES[-1], 30)
        self.assertIs(check_docs.check_freshness(self.cache_dir)[0], False)

    def test_required_document_without_timestamp_is_unknown(self) -> None:
        page = self.cache_dir / f"{REQUIRED_DOC_NAMES[-1]}.md"
        page.write_text("# Guide\n", encoding="utf-8")
        self.assertIsNone(check_docs.check_freshness(self.cache_dir)[0])

    def test_bad_body_after_valid_header_invalidates_required_document(self) -> None:
        page = self.cache_dir / f"{REQUIRED_DOC_NAMES[-1]}.md"
        with page.open("ab") as stream:
            stream.write(b"body\n" * 16000 + b"\xff")
        fresh, message = check_docs.check_freshness(self.cache_dir)
        self.assertIsNone(fresh)
        self.assertIn(page.name, message)
        self.assertIn("UTF-8", message)

    def test_unrelated_markdown_cannot_replace_a_missing_document(self) -> None:
        (self.cache_dir / f"{REQUIRED_DOC_NAMES[-1]}.md").unlink()
        self.write_document("unrelated")
        self.assertIsNone(check_docs.check_freshness(self.cache_dir)[0])

    def test_unreadable_manifest_entry_does_not_abort_selection(self) -> None:
        with mock.patch.object(Path, "is_file", side_effect=PermissionError("denied")):
            fresh, message = check_docs.check_freshness(self.cache_dir)
        self.assertIsNone(fresh)
        self.assertIn("denied", message)

    def test_every_expected_document_fresh_is_accepted(self) -> None:
        self.assertTrue(check_docs.check_freshness(self.cache_dir)[0])

    def test_unrelated_expired_files_do_not_invalidate_expected_documents(self) -> None:
        self.write_document("unrelated", 30)
        self.assertTrue(check_docs.check_freshness(self.cache_dir)[0])


if __name__ == "__main__":
    unittest.main()
