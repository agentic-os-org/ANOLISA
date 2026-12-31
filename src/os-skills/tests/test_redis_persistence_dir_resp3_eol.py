#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""RESP3 --raw replies must strip the Windows CRLF terminator."""

from __future__ import annotations

import importlib.util
import subprocess
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "redis-admin"
    / "scripts"
    / "redis_persistence_dir.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("redis_persistence_dir_mod", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Resp3TerminatorTests(unittest.TestCase):
    def _reply(self, module, payload: bytes, args, for_df: bool, windows: bool):
        def fake_run(command, **_kwargs):
            return subprocess.CompletedProcess(command, 0, payload, b"")

        original_run = module.subprocess.run
        original_windows = module._IS_WINDOWS
        module.subprocess.run = fake_run
        module._IS_WINDOWS = windows
        try:
            return module._run(args, for_df)
        finally:
            module.subprocess.run = original_run
            module._IS_WINDOWS = original_windows

    def test_windows_resp3_crlf_reply_drops_terminator(self):
        module = _load()
        reply = b"dir /var/lib/redis\r\n"
        for for_df in (True, False):
            status, value, error = self._reply(module, reply, ["-3"], for_df, True)
            self.assertEqual((status, error), (0, ""))
            self.assertEqual(value, b"/var/lib/redis")

    def test_windows_resp3_crlf_matches_resp2_crlf(self):
        module = _load()
        resp3 = self._reply(module, b"dir /var/lib/redis\r\n", ["-3"], True, True)
        resp2 = self._reply(module, b"dir\r\n/var/lib/redis\r\n", [], True, True)
        self.assertEqual(resp3, resp2)

    def test_posix_resp3_crlf_keeps_cr_in_path(self):
        module = _load()
        reply = b"dir /var/lib/redis\r\n"
        for for_df in (True, False):
            status, value, error = self._reply(module, reply, ["-3"], for_df, False)
            self.assertEqual((status, error), (0, ""))
            self.assertEqual(value, b"/var/lib/redis\r")

    def test_resp3_lf_reply_still_works(self):
        module = _load()
        reply = b"dir /var/lib/redis\n"
        for windows in (True, False):
            for for_df in (True, False):
                status, value, error = self._reply(module, reply, ["-3"], for_df, windows)
                self.assertEqual((status, error), (0, ""))
                self.assertEqual(value, b"/var/lib/redis")

    def test_resp3_embedded_cr_is_preserved(self):
        module = _load()
        reply = b"dir /var/lib/re\rd\r\n"
        expected = {True: b"/var/lib/re\rd", False: b"/var/lib/re\rd\r"}
        for windows, value_expected in expected.items():
            status, value, error = self._reply(module, reply, ["-3"], True, windows)
            self.assertEqual((status, error), (0, ""))
            self.assertEqual(value, value_expected)

    def test_resp2_lf_key_keeps_trailing_cr_in_path(self):
        module = _load()
        status, value, error = self._reply(module, b"dir\n/var/lib/re\r\n", [], True, False)
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(value, b"/var/lib/re\r")


if __name__ == "__main__":
    unittest.main()
