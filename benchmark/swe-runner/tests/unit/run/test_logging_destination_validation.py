# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Regression tests for log destination validation and handler replacement."""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from swe_runner.common import logging_config
from swe_runner.common.logging_config import log_filename, setup_logging

_RunFileHandler = getattr(logging_config, "_RunFileHandler", logging.FileHandler)
_validate_log_destination = getattr(logging_config, "_validate_log_destination", None)

POSIX_LINKS = os.name == "posix" and hasattr(os, "symlink") and hasattr(os, "mkfifo")
NON_ROOT = not hasattr(os, "geteuid") or os.geteuid() != 0

@contextlib.contextmanager
def _deadline(seconds: float = 2.0):
    """Turn a blocking destination open into a test failure instead of a hang."""
    if not hasattr(signal, "SIGALRM") or not hasattr(signal, "setitimer"):
        yield
        return

    def _expire(signum, frame):
        del signum, frame
        raise TimeoutError("blocked while opening the log destination")

    previous = signal.signal(signal.SIGALRM, _expire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@unittest.skipUnless(POSIX_LINKS, "requires POSIX links and FIFOs")
class LoggingDestinationTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.out = self.root / "out"
        self.out.mkdir()
        self.logger = logging.getLogger()
        self.saved_handlers = self.logger.handlers[:]
        self.saved_level = self.logger.level
        for handler in self.saved_handlers:
            self.logger.removeHandler(handler)
        self.addCleanup(self._restore_logger)

    def _restore_logger(self) -> None:
        for handler in self.logger.handlers[:]:
            self.logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
        for handler in self.saved_handlers:
            self.logger.addHandler(handler)
        self.logger.setLevel(self.saved_level)

    def _runner_handlers(self) -> list[logging.Handler]:
        return [handler for handler in self.logger.handlers if isinstance(handler, _RunFileHandler)]

    def _make_symlink(self, name: str, target: Path) -> Path:
        link = self.out / name
        link.symlink_to(target)
        return link

    def test_symlinked_log_file_is_rejected_without_touching_target(self) -> None:
        for suffix, name in ((None, "swe-runner.log"), ("run", "swe-runner.run.log"), (" eval ", "swe-runner. eval .log")):
            with self.subTest(suffix=suffix):
                link = self.out / name
                if link.is_symlink() or link.exists():
                    link.unlink()
                victim = self.root / f"victim-{name}"
                victim.write_bytes(b"KEEP-ME")
                link.symlink_to(victim)
                with self.assertRaisesRegex(ValueError, "symlink"):
                    setup_logging(self.out, suffix=suffix)
                self.assertEqual(victim.read_bytes(), b"KEEP-ME")
                self.assertTrue(link.is_symlink())
                self.assertEqual(self._runner_handlers(), [])
                link.unlink()

    def test_relative_and_dangling_symlinks_are_rejected(self) -> None:
        victim = self.root / "relative-victim.txt"
        victim.write_bytes(b"relative")
        cases = (
            (Path("..") / victim.name, b"relative"),
            (self.root / "missing-target.txt", None),
        )
        for target, expected in cases:
            with self.subTest(target=str(target)):
                link = self._make_symlink("swe-runner.log", target)
                with self.assertRaises(ValueError):
                    setup_logging(self.out)
                self.assertTrue(link.is_symlink())
                if expected is not None:
                    self.assertEqual(victim.read_bytes(), expected)
                else:
                    self.assertFalse(target.exists())
                link.unlink()

    def test_symlink_to_directory_is_rejected(self) -> None:
        target_dir = self.root / "logs-dir"
        target_dir.mkdir()
        link = self._make_symlink("swe-runner.log", target_dir)
        with self.assertRaisesRegex(ValueError, "directory"):
            setup_logging(self.out)
        self.assertTrue(link.is_symlink())
        self.assertEqual(list(target_dir.iterdir()), [])
        link.unlink()

    def test_fifo_log_file_is_rejected_without_blocking(self) -> None:
        fifo = self.out / "swe-runner.log"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(ValueError, "regular file"), _deadline():
            setup_logging(self.out)
        self.assertTrue(stat.S_ISFIFO(os.lstat(fifo).st_mode))
        self.assertEqual(self._runner_handlers(), [])
        fifo.unlink()

    def test_socket_log_file_is_rejected(self) -> None:
        import socket

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        path = self.out / "swe-runner.log"
        sock.bind(str(path))
        with self.assertRaisesRegex(ValueError, "regular file"), _deadline():
            setup_logging(self.out)
        self.assertTrue(stat.S_ISSOCK(os.lstat(path).st_mode))
        self.assertEqual(self._runner_handlers(), [])

    def test_existing_directory_log_path_is_rejected(self) -> None:
        (self.out / "swe-runner.log").mkdir()
        with self.assertRaisesRegex(ValueError, "directory"):
            setup_logging(self.out)
        self.assertEqual(self._runner_handlers(), [])

    def test_existing_regular_log_is_truncated_and_installed(self) -> None:
        log_path = self.out / "swe-runner.log"
        log_path.write_text("old content\n", encoding="utf-8")
        setup_logging(self.out, verbose=True)
        self.assertEqual(log_path.read_bytes(), b"")
        self.assertEqual(self.logger.level, logging.DEBUG)
        handlers = self._runner_handlers()
        self.assertEqual(len(handlers), 1)
        self.assertIs(handlers[0], self.logger.handlers[-1])
        self.logger.info("fresh-entry")
        handlers[0].flush()
        self.assertIn("fresh-entry", log_path.read_text(encoding="utf-8"))

    def test_handler_swap_closes_previous_runner_handler(self) -> None:
        setup_logging(self.out, suffix="first")
        first = self._runner_handlers()[0]
        first_stream = first.stream
        self.assertIsNotNone(first_stream)
        setup_logging(self.out, suffix="second")
        self.assertIsNone(first.stream)
        self.assertNotIn(first, self.logger.handlers)
        second = self._runner_handlers()
        self.assertEqual(len(second), 1)
        self.assertIsNot(second[0], first)
        self.assertTrue((self.out / "swe-runner.first.log").exists())
        self.assertTrue((self.out / "swe-runner.second.log").exists())

    def test_rejected_destination_preserves_prior_runner_handler(self) -> None:
        setup_logging(self.out, suffix="first")
        previous = self._runner_handlers()
        self.assertEqual(len(previous), 1)
        previous_stream = previous[0].stream
        victim = self.root / "victim-second.txt"
        victim.write_bytes(b"still-here")
        link = self._make_symlink("swe-runner.second.log", victim)
        with self.assertRaisesRegex(ValueError, "symlink"):
            setup_logging(self.out, suffix="second")
        self.assertEqual(self.logger.handlers, previous)
        self.assertIs(previous[0].stream, previous_stream)
        self.assertEqual(victim.read_bytes(), b"still-here")
        self.assertTrue(link.is_symlink())
        link.unlink()

    @unittest.skipUnless(NON_ROOT, "permission checks do not apply to root")
    def test_open_failure_preserves_prior_runner_handler(self) -> None:
        setup_logging(self.out, suffix="first")
        previous = self._runner_handlers()
        self.assertEqual(len(previous), 1)
        locked = self.root / "locked"
        locked.mkdir()
        locked.chmod(0o500)
        self.addCleanup(locked.chmod, 0o700)
        with self.assertRaises(OSError):
            setup_logging(locked, suffix="second")
        self.assertEqual(self.logger.handlers, previous)
        self.assertIsNotNone(previous[0].stream)

    def test_direct_handler_open_rejects_symlink_and_fifo(self) -> None:
        victim = self.root / "direct-victim.txt"
        victim.write_bytes(b"direct")
        link = self._make_symlink("direct-link.log", victim)
        with self.assertRaisesRegex(ValueError, "symlink"):
            _RunFileHandler(str(link), mode="w", encoding="utf-8")
        self.assertEqual(victim.read_bytes(), b"direct")
        link.unlink()

        fifo = self.out / "direct-fifo.log"
        os.mkfifo(fifo)
        with self.assertRaises((ValueError, OSError)), _deadline():
            _RunFileHandler(str(fifo), mode="w", encoding="utf-8")
        self.assertTrue(stat.S_ISFIFO(os.lstat(fifo).st_mode))
        fifo.unlink()

    def test_validate_log_destination_matrix(self) -> None:
        missing = self.out / "missing.log"
        _validate_log_destination(missing)
        regular = self.out / "regular.log"
        regular.write_bytes(b"x")
        _validate_log_destination(regular)
        for kind in ("symlink", "fifo", "socket"):
            with self.subTest(kind=kind):
                path = self.out / f"entry-{kind}.log"
                if kind == "symlink":
                    target = self.root / "target.txt"
                    target.write_bytes(b"t")
                    path.symlink_to(target)
                elif kind == "fifo":
                    os.mkfifo(path)
                else:
                    import socket

                    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    self.addCleanup(sock.close)
                    sock.bind(str(path))
                with self.assertRaisesRegex(ValueError, "symlink|regular file"):
                    _validate_log_destination(path)

    def test_suffix_validation_and_filenames(self) -> None:
        self.assertEqual(log_filename(None), "swe-runner.log")
        for suffix in ("run", " eval ", ".", "..", "a\\b", "a:b"):
            with self.subTest(suffix=suffix):
                self.assertEqual(log_filename(suffix), f"swe-runner.{suffix}.log")
        for bad in ("", " ", "\n", "\t", "a/b", "bad\x00name", "bad\x7fname"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    log_filename(bad)
        for bad in (7, b"run", ["run"]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    log_filename(bad)  # type: ignore[arg-type]

    def test_setup_logging_creates_missing_output_directory(self) -> None:
        nested = self.root / "missing" / "deeper"
        setup_logging(nested, suffix="run")
        log_path = nested / "swe-runner.run.log"
        self.assertTrue(log_path.is_file())
        self.assertEqual(log_path.stat().st_size, 0)
        self.assertEqual(len(self._runner_handlers()), 1)

    def test_verbose_and_default_levels(self) -> None:
        for verbose, expected in ((False, logging.INFO), (True, logging.DEBUG)):
            with self.subTest(verbose=verbose):
                setup_logging(self.out, verbose=verbose, suffix=f"level-{verbose}")
                self.assertEqual(self.logger.level, expected)

    def test_log_file_through_symlinked_output_directory(self) -> None:
        real = self.root / "real-out"
        real.mkdir()
        link_dir = self.root / "linked-out"
        link_dir.symlink_to(real)
        setup_logging(link_dir, suffix="run")
        self.assertTrue((real / "swe-runner.run.log").is_file())
        self.assertTrue((link_dir / "swe-runner.run.log").is_file())

    def test_non_runner_handler_is_removed_on_install(self) -> None:
        sentinel = logging.NullHandler()
        self.logger.addHandler(sentinel)
        setup_logging(self.out, suffix="run")
        self.assertNotIn(sentinel, self.logger.handlers)
        self.assertEqual(len(self._runner_handlers()), 1)

    def test_non_runner_handler_is_removed_without_closing(self) -> None:
        sentinel = Mock(spec=logging.Handler)
        for suffix in ("first", "second"):
            with self.subTest(suffix=suffix):
                self.logger.addHandler(sentinel)
                setup_logging(self.out, suffix=suffix)
                self.assertNotIn(sentinel, self.logger.handlers)
                sentinel.close.assert_not_called()

    def test_direct_handler_open_rejects_socket(self) -> None:
        import socket

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        path = self.out / "direct-socket.log"
        sock.bind(str(path))
        for mode in ("w", "a"):
            with self.subTest(mode=mode):
                with self.assertRaises((ValueError, OSError)), _deadline():
                    _RunFileHandler(str(path), mode=mode, encoding="utf-8")
                self.assertTrue(stat.S_ISSOCK(os.lstat(path).st_mode))

    def test_non_regular_rejections_preserve_prior_runner_handler(self) -> None:
        import socket

        for kind in ("fifo", "directory", "socket"):
            with self.subTest(kind=kind):
                setup_logging(self.out, suffix=f"before-{kind}")
                previous = self._runner_handlers()
                self.assertEqual(len(previous), 1)
                previous_stream = previous[0].stream
                path = self.out / f"swe-runner.after-{kind}.log"
                if kind == "fifo":
                    os.mkfifo(path)
                elif kind == "directory":
                    path.mkdir()
                else:
                    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    self.addCleanup(sock.close)
                    sock.bind(str(path))
                with self.assertRaisesRegex(ValueError, "regular file|directory"), _deadline():
                    setup_logging(self.out, suffix=f"after-{kind}")
                self.assertEqual(self.logger.handlers, previous)
                self.assertIs(previous[0].stream, previous_stream)
                if kind == "fifo":
                    self.assertTrue(stat.S_ISFIFO(os.lstat(path).st_mode))
                elif kind == "directory":
                    self.assertTrue(path.is_dir())
                else:
                    self.assertTrue(stat.S_ISSOCK(os.lstat(path).st_mode))

    def test_fifo_log_file_is_rejected_for_each_suffix(self) -> None:
        for suffix, name in ((None, "swe-runner.log"), ("run", "swe-runner.run.log"), (" eval ", "swe-runner. eval .log")):
            with self.subTest(suffix=suffix):
                fifo = self.out / name
                os.mkfifo(fifo)
                with self.assertRaisesRegex(ValueError, "regular file"), _deadline():
                    setup_logging(self.out, suffix=suffix)
                self.assertTrue(stat.S_ISFIFO(os.lstat(fifo).st_mode))
                self.assertEqual(self._runner_handlers(), [])
                fifo.unlink()

    def test_invalid_suffix_is_rejected_before_creating_output_directory(self) -> None:
        for index, suffix in enumerate(("", " ", "a/b", "bad\nname", "bad\x00name")):
            with self.subTest(suffix=suffix):
                target = self.root / f"fresh-{index}" / "nested"
                with self.assertRaises(ValueError):
                    setup_logging(target, suffix=suffix)
                self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
