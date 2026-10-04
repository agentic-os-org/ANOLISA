#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""check_docs.py must keep its crawl lock descriptor out of stdio (fd 0/1/2).

When stdin, stdout or stderr is closed, os.open() hands out the lowest free
descriptor, so the directory lock can land on fd 0/1/2. The crawler then gets
a directory as stdin (CPython aborts) or capture_output() replaces the lock fd
with a pipe, the child no longer sees the inherited lock and blocks on it
until the timeout.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "others" / "anolisa-guide" / "scripts"
sys.dont_write_bytecode = True
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from doc_manifest import REQUIRED_DOC_NAMES

PAGE_COUNT = len(REQUIRED_DOC_NAMES)

CRAWL_STUB = r'''#!/usr/bin/env python3
import importlib.util
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

here = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("setup_env", here / "setup_env.py")
setup_env = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup_env)

out = Path(sys.argv[sys.argv.index("--output-dir") + 1])
match = setup_env.inherited_dir_lock_matches(out)
(here / "crawl_marker.txt").write_text(
    f"inherited={match}\nlock_fd_env={os.environ.get(setup_env.INHERITED_LOCK_FD_ENV, '')}\n",
    encoding="utf-8",
)
if not match:
    sys.exit(3)
stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
out.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(here))
from doc_manifest import REQUIRED_DOC_NAMES
for index, name in enumerate(REQUIRED_DOC_NAMES):
    (out / f"{name}.md").write_text(
        f"# Page {index}\n\n**爬取时间**: {stamp}\n", encoding="utf-8"
    )
sys.exit(0)
'''

DRIVER = r'''#!/usr/bin/env python3
import importlib.util
import sys
from pathlib import Path

ws, target, result_path = (Path(value) for value in sys.argv[1:4])
spec = importlib.util.spec_from_file_location("check_docs", ws / "check_docs.py")
check_docs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_docs)
check_docs.ensure_venv = lambda: Path(sys.executable)
check_docs.TIMEOUT = 6
rc = check_docs.run_crawl(target)
result_path.write_text(f"rc={rc}\n", encoding="utf-8")
'''


@unittest.skipUnless(os.name == "posix", "POSIX descriptor semantics required")
class LockFdStdioTests(unittest.TestCase):
    def run_with_closed_fd(self, closed_fd):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        ws = root / "scripts"
        ws.mkdir()
        for name in ("check_docs.py", "setup_env.py", "doc_manifest.py"):
            (ws / name).write_text(
                (SCRIPTS_DIR / name).read_text(encoding="utf-8"), encoding="utf-8"
            )
        (ws / "crawl_docs.py").write_text(CRAWL_STUB, encoding="utf-8")
        driver = root / "driver.py"
        driver.write_text(DRIVER, encoding="utf-8")
        target = root / "reference"
        result = root / "result.txt"

        started = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "-B", str(driver), str(ws), str(target), str(result)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            preexec_fn=lambda: os.close(closed_fd),
            timeout=60,
        )
        elapsed = time.monotonic() - started
        rc_text = result.read_text(encoding="utf-8").strip() if result.exists() else ""
        marker_path = ws / "crawl_marker.txt"
        marker = marker_path.read_text(encoding="utf-8") if marker_path.exists() else ""
        pages = len(list(target.glob("*.md")))
        return proc.returncode, rc_text, marker, pages, elapsed

    def test_crawl_succeeds_with_stdin_closed(self):
        code, rc_text, marker, pages, _ = self.run_with_closed_fd(0)
        self.assertEqual(code, 0)
        self.assertEqual(rc_text, "rc=True")
        self.assertIn("inherited=True", marker)
        self.assertEqual(pages, PAGE_COUNT)

    def test_crawl_succeeds_with_stdout_closed(self):
        code, rc_text, marker, pages, elapsed = self.run_with_closed_fd(1)
        self.assertEqual(code, 0)
        self.assertEqual(rc_text, "rc=True")
        self.assertIn("inherited=True", marker)
        self.assertEqual(pages, PAGE_COUNT)
        self.assertLess(elapsed, 5.0)

    def test_crawl_succeeds_with_stderr_closed(self):
        code, rc_text, marker, pages, _ = self.run_with_closed_fd(2)
        self.assertEqual(code, 0)
        self.assertEqual(rc_text, "rc=True")
        self.assertIn("inherited=True", marker)
        self.assertEqual(pages, PAGE_COUNT)

    def test_lock_descriptor_passed_to_crawler_is_at_least_three(self):
        for closed_fd in (0, 1, 2):
            with self.subTest(closed_fd=closed_fd):
                _, rc_text, marker, _, _ = self.run_with_closed_fd(closed_fd)
                self.assertEqual(rc_text, "rc=True")
                env_line = next(
                    line for line in marker.splitlines() if line.startswith("lock_fd_env=")
                )
                self.assertGreaterEqual(int(env_line.split("=", 1)[1]), 3)


if __name__ == "__main__":
    unittest.main()
