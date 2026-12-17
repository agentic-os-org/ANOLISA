"""Direct identities on a private, file-backed Linux table."""

import os
import struct
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from aw_sdk import AwError
from aw_sdk.session_writer import SessionWriter


class SessionWriterTests(unittest.TestCase):
    def setUp(self):
        self.table = tempfile.TemporaryFile()
        self.addCleanup(self.table.close)
        self.table.truncate(1024 * 1024)
        with os.fdopen(os.dup(self.table.fileno()), "r+b") as source:
            self.write = SessionWriter(source.fileno())
        self.addCleanup(self.write.close)

    def check(self, identity, sequence):
        tid = threading.get_native_id()
        row = os.pread(self.table.fileno(), 1024, (tid % 1024) * 1024)
        owner, version, *fields = struct.unpack("=QQ256s512s240s", row)
        self.assertEqual(version, sequence)
        self.assertEqual(owner, (os.getpid() << 32) | tid if identity else 0)
        self.assertEqual(
            tuple(field.rstrip(b"\0").decode() for field in fields),
            identity or ("", "", ""),
        )

    def test_restore_and_thread_reuse(self):
        a = ("worker", "a", "first")
        b = ("worker", "文件", "second")
        other = SessionWriter(self.table.fileno())
        self.addCleanup(other.close)

        def run():
            for i, value in enumerate((a, b, a, None, b, None), 1):
                self.assertTrue(self.write(value))
                self.check(value, i * 2)
                if value:
                    with self.assertRaisesRegex(AwError, "collision"):
                        other(a)
                    with self.assertRaisesRegex(AwError, "busy"):
                        self.write.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(run).result(timeout=5)
        self.write.close()
        with self.assertRaisesRegex(AwError, "closed"):
            self.write(a)

    def test_bounds_and_legacy_map_rejection(self):
        full = ("i" * 256, "é" * 256, "e" * 240)
        self.write(full)
        for invalid in ("", "x\0y", "é" * 257, "\u0085", "\ufeff", "\ud800"):
            with self.assertRaisesRegex(AwError, "binding_mismatch"):
                self.write(("worker", invalid, "first"))
            self.check(full, 2)
        self.write(None)
        with tempfile.TemporaryFile() as old:
            old.truncate(1024 * 16)
            with self.assertRaisesRegex(AwError, "invalid_size"):
                SessionWriter(old.fileno())
