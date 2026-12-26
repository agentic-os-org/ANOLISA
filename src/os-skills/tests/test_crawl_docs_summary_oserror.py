"""Regression tests for crawl_summary.json OSError handling in crawl_docs.py.

When writing ``crawl_summary.json`` fails with an ``OSError`` (symlink target,
directory collision, read-only output directory, or mocked PermissionError),
``crawl_all_docs()`` must emit a concise diagnostic to stderr, record
``summary["summary_error"]``, skip printing ``摘要已保存``, and ``main()`` must
return exit code 1 even when every document page succeeded (``failed_count == 0``).
"""

from __future__ import annotations

import contextlib
import errno
import importlib.util
import io
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

# Avoid writing .pyc files into tracked skill directories (keeps raw packaging tests clean).
sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts" / "crawl_docs.py"
SAMPLE_HTML = (
    '<!DOCTYPE html><html><head><title>FAQ - Alibaba Cloud Linux</title>'
    '<meta name="last-modified" content="2026-05-28T14:44:30+08:00" /></head>'
    '<body><h1>FAQ</h1><div class="markdown-body"><p>ANOLISA documentation body.</p></div></body></html>'
)


class _DummyResponse:
    """Minimal requests.Response stand-in returning UTF-8 HTML or raising on HTTP >=400."""

    def __init__(self, html: str, status_code: int = 200, url: str = "https://help.aliyun.com/zh/alinux/faq") -> None:
        self.status_code, self.url, self.content = status_code, url, html.encode("utf-8")

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code} for {self.url}")


def _load_crawl_docs():
    stubs = {}
    for mod_name, attrs in (("requests", {"HTTPError": RuntimeError, "get": None}), ("bs4", {"BeautifulSoup": object}), ("markdownify", {"markdownify": lambda text, **_kw: text})):
        if mod_name not in sys.modules:
            try:
                __import__(mod_name)
            except ImportError:
                mod = types.ModuleType(mod_name)
                mod.__dict__.update(attrs)
                stubs[mod_name] = mod
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location("anolisa_crawl_docs_summary_oserror_under_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


class CrawlDocsSummaryOSErrorTests(unittest.TestCase):
    """Verify crawl_summary.json write failures degrade cleanly with exit code 1."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.crawl_docs = _load_crawl_docs()

    def _fake_extract(self, _html: str, url: str, _final_url=None) -> dict:
        return {"url": url, "full_url": self.crawl_docs.BASE_URL + url, "title": "FAQ", "last_modified": "2026-05-28T14:44:30+08:00", "content": "ANOLISA documentation body."}

    def _invoke(self, fn, *args, doc_urls, responses=None, extra_patches=()):
        stdout, stderr = io.StringIO(), io.StringIO()
        get_fn = lambda url, **_kw: (responses[url] if responses else _DummyResponse(SAMPLE_HTML, 200, url))
        with contextlib.ExitStack() as stack:
            for ctx in (
                mock.patch.object(self.crawl_docs, "DOC_URLS", doc_urls),
                mock.patch.object(self.crawl_docs.requests, "get", side_effect=get_fn),
                mock.patch.object(self.crawl_docs, "extract_markdown", side_effect=self._fake_extract),
                mock.patch.object(self.crawl_docs.time, "sleep"),
                *extra_patches,
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
            ):
                stack.enter_context(ctx)
            return fn(*args), stdout.getvalue(), stderr.getvalue()

    def _assert_summary_failure(self, summary: dict, out: str, err: str, expected_reason: str) -> None:
        self.assertEqual((summary["success_count"], summary["failed_count"]), (1, 0), "page crawl must remain successful")
        self.assertIn(expected_reason, summary.get("summary_error", ""), "summary_error must record failure reason")
        self.assertIn(summary["summary_error"], err, "stderr must echo the exact summary_error diagnostic")
        self.assertNotIn("摘要已保存", out, "stdout must not falsely claim crawl_summary.json was saved")

    def _assert_main_summary_error(self, ref_dir: Path, expected_reason: str, extra_patches=()) -> None:
        rc, main_out, main_err = self._invoke(self.crawl_docs.main, ["--output-dir", str(ref_dir)], doc_urls=[("faq", "/zh/alinux/faq")], extra_patches=extra_patches)
        self.assertEqual(rc, 1, "main() must return 1 when summary_error is set even if failed_count == 0")
        self.assertIn(expected_reason, main_err, "main() stderr must preserve the summary_error diagnostic")
        self.assertNotIn("摘要已保存", main_out, "main() stdout must not print '摘要已保存' after summary OSError")
        self.assertNotIn("篇文档爬取失败", main_err, "main() must not falsely report page failures when failed_count == 0")

    @unittest.skipUnless(os.name == "posix", "Requires POSIX symlinks")
    def test_symlink_summary_target_preserves_victim_and_exits_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            victim, ref_dir = root / "victim.json", root / "reference"
            victim.write_text('{"keep": true}\n', encoding="utf-8")
            ref_dir.mkdir()
            (ref_dir / "crawl_summary.json").symlink_to(victim)
            summary, out, err = self._invoke(self.crawl_docs.crawl_all_docs, ref_dir, doc_urls=[("faq", "/zh/alinux/faq")])
            self._assert_summary_failure(summary, out, err, "Cannot save crawl_summary.json: OSError")
            self.assertNotIn(str(victim), err, "stderr diagnostic must not leak symlink target host path")
            self.assertTrue((ref_dir / "crawl_summary.json").is_symlink() and victim.read_text(encoding="utf-8") == '{"keep": true}\n')
            self.assertIn("ANOLISA documentation body.", (ref_dir / "faq.md").read_text(encoding="utf-8"))
            self._assert_main_summary_error(ref_dir, "Cannot save crawl_summary.json: OSError")
            self.assertEqual(list(ref_dir.glob("*.tmp")), [])

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires named pipes")
    def test_crawl_keeps_named_pipes_at_page_and_summary_paths(self) -> None:
        for name in ("faq.md", "crawl_summary.json"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                occupied = root / name
                os.mkfifo(occupied)
                code, _, err = self._invoke(
                    self.crawl_docs.main,
                    ["--output-dir", tmp],
                    doc_urls=[("faq", "/faq"), ("guide", "/guide")],
                )
                self.assertTrue(occupied.is_fifo())
                self.assertEqual(code, 1)
                self.assertIn(f"Cannot save {name}:", err)
                self.assertTrue((root / "guide.md").is_file())
                self.assertEqual(list(root.glob("*.tmp")), [])

    def test_failed_output_lookup_does_not_replace_a_cached_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / "faq.md"
            page.write_bytes(b"original")
            error = PermissionError(errno.EACCES, "Permission denied")
            with mock.patch.object(Path, "lstat", side_effect=error):
                with self.assertRaises(PermissionError):
                    self.crawl_docs._write_text_atomic(page, "replacement")
            self.assertEqual(page.read_bytes(), b"original")
            self.assertEqual(list(page.parent.glob("*.tmp")), [])

    def test_directory_summary_collision_reports_error_and_exits_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ref_dir, summary_dir = Path(tmp), Path(tmp) / "crawl_summary.json"
            summary_dir.mkdir()
            (summary_dir / "keep.txt").write_text("do not delete", encoding="utf-8")
            summary, out, err = self._invoke(self.crawl_docs.crawl_all_docs, ref_dir, doc_urls=[("faq", "/zh/alinux/faq")])
            self._assert_summary_failure(summary, out, err, "Cannot save crawl_summary.json:")
            self.assertTrue(summary_dir.is_dir() and (summary_dir / "keep.txt").read_text(encoding="utf-8") == "do not delete")
            self._assert_main_summary_error(ref_dir, "Cannot save crawl_summary.json:")
            self.assertEqual(list(ref_dir.glob("*.tmp")), [])

    def test_mocked_permission_error_on_summary_write_exits_nonzero(self) -> None:
        real_write = self.crawl_docs._write_text_atomic

        def _deny_summary(path, content):
            if Path(path).name == "crawl_summary.json":
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return real_write(path, content)

        with tempfile.TemporaryDirectory() as tmp:
            ref_dir = Path(tmp)
            summary, out, err = self._invoke(self.crawl_docs.crawl_all_docs, ref_dir, doc_urls=[("faq", "/zh/alinux/faq")], extra_patches=(mock.patch.object(self.crawl_docs, "_write_text_atomic", side_effect=_deny_summary),))
            self._assert_summary_failure(summary, out, err, "Cannot save crawl_summary.json: Permission denied")
            self.assertFalse((ref_dir / "crawl_summary.json").exists())
            self._assert_main_summary_error(ref_dir, "Cannot save crawl_summary.json: Permission denied", extra_patches=(mock.patch.object(self.crawl_docs, "_write_text_atomic", side_effect=_deny_summary),))

    @unittest.skipUnless(os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0, "Requires non-root POSIX permissions")
    def test_readonly_output_dir_reports_summary_error_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ref_dir = Path(tmp) / "ro-reference"
            ref_dir.mkdir()
            ref_dir.chmod(0o555)
            try:
                summary, out, err = self._invoke(self.crawl_docs.crawl_all_docs, ref_dir, doc_urls=[])
            finally:
                ref_dir.chmod(0o755)
            self.assertEqual((summary["success_count"], summary["failed_count"]), (0, 0))
            self.assertTrue("Cannot save crawl_summary.json:" in summary.get("summary_error", "") and summary["summary_error"] in err and "摘要已保存" not in out)

    def test_combined_page_and_summary_failure_reports_both_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ref_dir = Path(tmp)
            (ref_dir / "crawl_summary.json").mkdir()
            responses = {"https://help.aliyun.com/zh/alinux/good": _DummyResponse(SAMPLE_HTML, 200), "https://help.aliyun.com/zh/alinux/bad": _DummyResponse("error", 502)}
            rc, main_out, main_err = self._invoke(self.crawl_docs.main, ["--output-dir", str(ref_dir)], doc_urls=[("good", "/zh/alinux/good"), ("bad", "/zh/alinux/bad")], responses=responses)
            self.assertEqual(rc, 1)
            self.assertTrue("Cannot save crawl_summary.json:" in main_err and "1/2" in main_err and "摘要已保存" not in main_out)


if __name__ == "__main__":
    unittest.main()
