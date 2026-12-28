#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Filesystem errors in kernel-dev document validation."""

import errno
import importlib.util
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Dict, Iterator
from unittest import mock

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "validate-docs.py"
)


@contextmanager
def lookup_failures(failures: Dict[Path, OSError]) -> Iterator[None]:
    original = Path.lstat

    def lookup(path: Path) -> os.stat_result:
        if path in failures:
            raise failures[path]
        return original(path)

    with mock.patch.object(Path, "lstat", new=lookup):
        yield


@contextmanager
def permissions(path: Path, mode: int) -> Iterator[None]:
    previous = stat.S_IMODE(path.stat().st_mode)
    path.chmod(mode)
    try:
        yield
    finally:
        path.chmod(previous)


class KernelDevLookupErrors(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location("kernel_dev_docs_errors", SCRIPT)
        cls.validator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.validator)

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.docs = self.root / "docs"
        self.docs.mkdir()
        for name, required in self.validator.REQUIRED.items():
            (self.docs / name).write_text("\n".join(required), encoding="utf-8")

    @unittest.skipUnless(os.name == "posix", "requires POSIX directory permissions")
    def test_unsearchable_directory_stops_before_document_checks(self) -> None:
        for mode in (0o000, 0o400, 0o600):
            with self.subTest(mode=oct(mode)), permissions(self.docs, mode):
                if os.access(self.docs, os.X_OK):
                    self.skipTest("process can bypass directory search permissions")
                with mock.patch.object(self.validator, "check_document") as check:
                    errors = self.validator.validate(self.docs)
                check.assert_not_called()
                self.assertEqual(
                    errors,
                    ["docs directory: cannot search: " + os.strerror(errno.EACCES)],
                )
        self.assertEqual(self.validator.validate(self.docs), [])

    @unittest.skipUnless(os.name == "posix", "requires POSIX directory permissions")
    def test_inaccessible_parent_prevents_inspecting_the_docs_directory(self) -> None:
        for mode in (0o000, 0o400):
            with self.subTest(mode=oct(mode)), permissions(self.root, mode):
                if os.access(self.root, os.X_OK):
                    self.skipTest("process can bypass directory search permissions")
                self.assertEqual(
                    self.validator.validate(self.docs),
                    ["docs directory: cannot inspect: " + os.strerror(errno.EACCES)],
                )

    @unittest.skipUnless(os.name == "posix", "requires POSIX directory permissions")
    def test_search_without_listing_is_enough_for_known_names(self) -> None:
        for mode in (0o100, 0o300):
            with self.subTest(mode=oct(mode)), permissions(self.docs, mode):
                if os.access(self.docs, os.R_OK):
                    self.skipTest("process can bypass directory read permissions")
                self.assertEqual(self.validator.validate(self.docs), [])

    @unittest.skipUnless(os.name == "posix", "requires POSIX directory permissions")
    def test_cli_reports_one_directory_error_without_a_traceback(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir()
        script = scripts / SCRIPT.name
        shutil.copyfile(str(SCRIPT), str(script))
        for mode in (0o000, 0o400):
            with self.subTest(mode=oct(mode)), permissions(self.docs, mode):
                if os.access(self.docs, os.X_OK):
                    self.skipTest("process can bypass directory search permissions")
                result = subprocess.run(
                    [sys.executable, "-B", str(script)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    universal_newlines=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                reason = os.strerror(errno.EACCES)
                self.assertEqual(
                    result.stderr, f"docs directory: cannot search: {reason}\n"
                )

    def test_directory_metadata_failure_does_not_enumerate_documents(self) -> None:
        for code in (errno.EACCES, errno.EIO, errno.ENAMETOOLONG):
            with self.subTest(code=code):
                reason = os.strerror(code)
                error = OSError(code, reason, str(self.docs))
                with lookup_failures({self.docs: error}), mock.patch.object(
                    Path, "read_text"
                ) as read:
                    errors = self.validator.validate(self.docs)
                read.assert_not_called()
                self.assertEqual(errors, ["docs directory: cannot inspect: " + reason])

    def test_search_failure_after_successful_directory_lookup(self) -> None:
        original = os.stat
        for code in (errno.EIO, errno.ENOENT, errno.EACCES):
            with self.subTest(code=code):
                reason = os.strerror(code)

                def stat_path(path: Any, **kwargs: Any) -> os.stat_result:
                    if path == os.path.join(str(self.docs), "."):
                        raise OSError(code, reason, path)
                    return original(path, **kwargs)

                with mock.patch.object(os, "stat", new=stat_path):
                    errors = self.validator.validate(self.docs)
                self.assertEqual(errors, ["docs directory: cannot search: " + reason])

    @unittest.skipUnless(os.name == "posix", "requires POSIX ENOTDIR")
    def test_regular_file_in_a_parent_component_is_not_missing(self) -> None:
        for name in self.validator.REQUIRED:
            with self.subTest(name=name):
                parent = self.docs / name
                reason = os.strerror(errno.ENOTDIR)
                self.assertEqual(
                    self.validator.validate(parent / "docs"),
                    ["docs directory: cannot inspect: " + reason],
                )
                self.assertEqual(
                    self.validator.check_document(parent, name, ()),
                    [f"{name}: cannot inspect: {reason}"],
                )

    def test_each_document_can_fail_inspection_independently(self) -> None:
        for name in self.validator.REQUIRED:
            with self.subTest(name=name):
                path = self.docs / name
                error = PermissionError(errno.EACCES, "denied", str(path))
                with lookup_failures({path: error}):
                    self.assertEqual(
                        self.validator.validate(self.docs),
                        [f"{name}: cannot inspect: denied"],
                    )
                self.assertEqual(self.validator.validate(self.docs), [])

    def test_lookup_errors_do_not_mask_other_document_problems(self) -> None:
        first = self.docs / "troubleshooting.md"
        second = self.docs / "module-signing.md"
        last = self.docs / "build-performance.md"
        first.unlink()
        last.write_bytes(b"\xff")
        for code in (errno.EACCES, errno.EIO):
            with self.subTest(code=code):
                error = OSError(code, os.strerror(code))
                with lookup_failures({second: error}):
                    errors = self.validator.validate(self.docs)
                self.assertEqual(
                    errors,
                    [
                        "troubleshooting.md: missing file",
                        "module-signing.md: cannot inspect: " + os.strerror(code),
                        "build-performance.md: cannot read file: invalid UTF-8",
                    ],
                )

    def test_main_reports_lookup_and_pattern_errors_in_document_order(self) -> None:
        first = self.docs / "troubleshooting.md"
        second = self.docs / "module-signing.md"
        last = self.docs / "build-performance.md"
        validate = self.validator.validate
        failures = {
            first: PermissionError(errno.EACCES, "first failure"),
            last: OSError(errno.EIO, "last failure"),
        }
        for text, diagnostic in (
            (
                "scripts/sign-file",
                "missing required pattern 'Change Secure Boot state'",
            ),
            (
                "Change Secure Boot state\nsudo scripts/sign-file",
                "forbidden pattern 'sudo scripts/sign-file'",
            ),
        ):
            with self.subTest(text=text):
                second.write_text(text, encoding="utf-8")
                stdout, stderr = io.StringIO(), io.StringIO()
                with lookup_failures(failures), mock.patch.object(
                    self.validator, "validate", side_effect=lambda: validate(self.docs)
                ), redirect_stdout(stdout), redirect_stderr(stderr):
                    status = self.validator.main()
                self.assertEqual(status, 1)
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(
                    stderr.getvalue().splitlines(),
                    [
                        "troubleshooting.md: cannot inspect: first failure",
                        "module-signing.md: " + diagnostic,
                        "build-performance.md: cannot inspect: last failure",
                    ],
                )

    def test_errors_without_strerror_use_the_exception_type(self) -> None:
        file_path = self.docs / "module-signing.md"
        for path, label in ((self.docs, "docs directory"), (file_path, file_path.name)):
            with self.subTest(label=label):
                with lookup_failures({path: PermissionError(str(path))}):
                    errors = self.validator.validate(self.docs)
                self.assertEqual(errors, [f"{label}: cannot inspect: PermissionError"])

    def test_check_file_refuses_nonregular_entries_without_opening(self) -> None:
        entries = [self.docs]
        if hasattr(os, "mkfifo"):
            pipe = self.root / "pipe.md"
            os.mkfifo(str(pipe))
            entries.append(pipe)
        for entry in entries:
            with self.subTest(entry=entry.name):
                with mock.patch.object(Path, "read_text") as read:
                    errors = self.validator.check_file(entry, (), ())
                read.assert_not_called()
                self.assertEqual(errors, [f"{entry.name}: not a regular file"])

    def test_check_file_never_reads_after_a_failed_lookup(self) -> None:
        path = self.docs / "module-signing.md"
        for error, message in (
            (FileNotFoundError(), "missing file"),
            (OSError(errno.EIO, "I/O error"), "cannot inspect: I/O error"),
        ):
            with self.subTest(error=error):
                with lookup_failures({path: error}), mock.patch.object(
                    Path, "read_text"
                ) as read:
                    errors = self.validator.check_file(path, (), ("required",))
                read.assert_not_called()
                self.assertEqual(errors, [f"{path.name}: {message}"])

    def test_errors_after_inspection_keep_the_read_diagnostic(self) -> None:
        path = self.docs / "troubleshooting.md"
        for error, reason in (
            (FileNotFoundError(errno.ENOENT, "disappeared"), "disappeared"),
            (PermissionError(errno.EACCES, "denied"), "denied"),
            (OSError(), "OSError"),
        ):
            with self.subTest(error=error):
                with mock.patch.object(Path, "read_text", side_effect=error):
                    errors = self.validator.check_document(self.docs, path.name, ())
                self.assertEqual(errors, [f"{path.name}: cannot read file: {reason}"])


if __name__ == "__main__":
    unittest.main()
