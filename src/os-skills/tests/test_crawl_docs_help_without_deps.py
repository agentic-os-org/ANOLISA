"""crawl_docs.py --help must work before crawl libraries are installed."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others"
    / "anolisa-guide"
    / "scripts"
    / "crawl_docs.py"
)


class CrawlHelpWithoutDepsTest(unittest.TestCase):
    def run_crawl(self, args, hide_deps=False):
        env = os.environ.copy()
        if hide_deps:
            env["PYTHONPATH"] = ""
            # Hide installed crawl libraries without hiding the stdlib.
            blocker = tempfile.TemporaryDirectory()
            self.addCleanup(blocker.cleanup)
            root = Path(blocker.name)
            for name in ("markdownify", "requests", "bs4"):
                package = root / name
                package.mkdir()
                (package / "__init__.py").write_text(
                    "raise ImportError('blocked %s')\n" % name,
                    encoding="utf-8",
                )
            env["PYTHONPATH"] = str(root)
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )

    def test_help_succeeds_when_crawl_libraries_are_blocked(self):
        for flag in ("--help", "-h"):
            with self.subTest(flag=flag):
                result = self.run_crawl([flag], hide_deps=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage:", result.stdout.lower())
                self.assertNotIn("Traceback", result.stderr)
                self.assertNotIn("ModuleNotFoundError", result.stderr)

    def test_crawl_without_libraries_reports_missing_dependency(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_crawl(["--output-dir", tmp], hide_deps=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("缺少爬取依赖", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_unknown_option_still_fails_before_crawl(self):
        result = self.run_crawl(["--definitely-not-a-flag"], hide_deps=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("unrecognized arguments", result.stderr)
        self.assertNotIn("缺少爬取依赖", result.stderr)

    def test_help_still_works_when_libraries_are_present_or_blocked(self):
        blocked = self.run_crawl(["--help"], hide_deps=True)
        normal = self.run_crawl(["--help"], hide_deps=False)
        self.assertEqual(blocked.returncode, 0, blocked.stderr)
        self.assertEqual(normal.returncode, 0, normal.stderr)
        self.assertIn("--output-dir", blocked.stdout)
        self.assertIn("--output-dir", normal.stdout)

    def test_blank_output_dir_is_still_rejected_without_libraries(self):
        result = self.run_crawl(["--output-dir", "   "], hide_deps=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("--output-dir 不能为空", result.stderr)
        self.assertNotIn("缺少爬取依赖", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_missing_dependency_message_names_the_libraries(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_crawl(["--output-dir", tmp], hide_deps=True)
        self.assertIn("requests", result.stderr)
        self.assertIn("beautifulsoup4", result.stderr)
        self.assertIn("markdownify", result.stderr)
        self.assertFalse((Path(tmp) / "crawl_summary.json").exists())

    def test_empty_output_dir_is_rejected_before_dependency_load(self):
        result = self.run_crawl(["--output-dir", ""], hide_deps=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("--output-dir 不能为空", result.stderr)
        self.assertNotIn("缺少爬取依赖", result.stderr)

    def test_help_does_not_create_a_cache_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_crawl(["--help"], hide_deps=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_short_help_also_works_without_libraries(self):
        result = self.run_crawl(["-h"], hide_deps=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage:", result.stdout.lower())
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
