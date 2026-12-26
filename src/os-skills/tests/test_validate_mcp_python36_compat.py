# SPDX-License-Identifier: Apache-2.0
"""Regression tests for Python 3.6 compatibility in validate_mcp.py."""

import ast
import contextlib
import importlib.util
import io
import json
import os
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/setup-mcp/scripts/validate_mcp.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("validate_mcp_py36", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _NoIsAsciiHost:
    """Mimic a Python 3.6 str, which has no isascii() method."""

    def __init__(self, text):
        self._text = text

    def lower(self):
        return self

    def isascii(self):
        raise AttributeError("'str' object has no attribute 'isascii'")

    def encode(self, *args, **kwargs):
        return self._text.encode(*args, **kwargs)

    def split(self, *args, **kwargs):
        return self._text.split(*args, **kwargs)

    def __iter__(self):
        return iter(self._text)

    def __len__(self):
        return len(self._text)

    def __getitem__(self, index):
        return self._text[index]

    def __str__(self):
        return self._text


class _NoCloseBytesIO(io.BytesIO):
    def close(self):
        pass


class _NoReconfigureStream:
    """Text stream without reconfigure(), like sys.stdout on Python 3.6."""

    def __init__(self, buffer, encoding="gbk", errors="strict"):
        self.buffer = buffer
        self.encoding = encoding
        self.errors = errors
        self.line_buffering = False

    def write(self, text):
        self.buffer.write(text.encode(self.encoding, self.errors))
        return len(text)

    def flush(self):
        self.buffer.flush()


class Python36CompatibilityTests(unittest.TestCase):
    def _run_main(self, argv, stdout_stream, stderr_stream):
        code = 0
        with mock.patch.object(sys, "argv", argv):
            with contextlib.redirect_stdout(stdout_stream), contextlib.redirect_stderr(
                stderr_stream
            ):
                try:
                    runpy.run_path(str(SCRIPT), run_name="__main__")
                except SystemExit as exc:
                    code = exc.code
                finally:
                    for stream in (sys.stdout, sys.stderr):
                        flush = getattr(stream, "flush", None)
                        if callable(flush):
                            flush()
        return code

    def test_script_avoids_python37_only_isascii_attribute(self):
        source = SCRIPT.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(SCRIPT), feature_version=(3, 6))
        attributes = {
            node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
        }
        self.assertNotIn("isascii", attributes)

    def test_is_ascii_helper(self):
        module = _load_module()
        self.assertTrue(module._is_ascii(""))
        self.assertTrue(module._is_ascii("127.0.0.1"))
        self.assertFalse(module._is_ascii("café"))
        self.assertFalse(module._is_ascii("例え.jp"))

    def test_has_invalid_ipv4_host_does_not_require_str_isascii(self):
        module = _load_module()
        with mock.patch.object(module, "unquote", side_effect=_NoIsAsciiHost):
            self.assertTrue(module._has_invalid_ipv4_host("http://127.0.0.999/"))
            self.assertFalse(module._has_invalid_ipv4_host("http://127.0.0.1/"))
            self.assertFalse(module._has_invalid_ipv4_host("http://example.com/"))
            self.assertFalse(module._has_invalid_ipv4_host("http://例え.jp/"))

    def test_utf8_stream_wraps_python36_stream_without_reconfigure(self):
        module = _load_module()
        buffer = _NoCloseBytesIO()
        stream = _NoReconfigureStream(buffer, encoding="gbk", errors="strict")
        wrapped = module._utf8_stream(stream)
        self.assertIsNot(wrapped, stream)
        self.assertEqual(wrapped.encoding, "utf-8")
        self.assertEqual(wrapped.errors, "strict")
        wrapped.write("配置😀\n")
        wrapped.flush()
        self.assertEqual(
            buffer.getvalue().decode("utf-8"), "配置😀" + os.linesep
        )

    def test_utf8_stream_reconfigures_when_supported(self):
        module = _load_module()
        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding="gbk", errors="surrogateescape")
        try:
            wrapped = module._utf8_stream(stream)
            self.assertIs(wrapped, stream)
            self.assertEqual(stream.encoding, "utf-8")
            self.assertEqual(stream.errors, "surrogateescape")
        finally:
            stream.close()

    def test_utf8_stream_leaves_stringio_unchanged(self):
        module = _load_module()
        stream = io.StringIO()
        self.assertIs(module._utf8_stream(stream), stream)

    def test_merge_unicode_report_under_python36_gbk_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "settings.json"
            config.write_text(
                '{"mcpServers":{"old":{"command":"node"}}}', encoding="utf-8"
            )
            payload = json.dumps(
                {"mcpServers": {"new": {"command": "node", "args": ["配置😀"]}}},
                ensure_ascii=True,
            )
            stdout_buffer = _NoCloseBytesIO()
            stdout_stream = _NoReconfigureStream(
                stdout_buffer, encoding="gbk", errors="strict"
            )
            stderr_stream = io.StringIO()
            code = self._run_main(
                [str(SCRIPT), payload, "--merge", str(config)],
                stdout_stream,
                stderr_stream,
            )
            self.assertEqual(code, 0)
            self.assertEqual(
                json.loads(stdout_buffer.getvalue().decode("utf-8")),
                {
                    "mcpServers": {
                        "old": {"command": "node"},
                        "new": {"command": "node", "args": ["配置😀"]},
                    }
                },
            )
            self.assertIn("Written to:", stderr_stream.getvalue())
            self.assertEqual(
                json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["new"][
                    "args"
                ],
                ["配置😀"],
            )

    def test_check_unicode_error_under_python36_ascii_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "settings.json"
            config.write_text(
                json.dumps(
                    {"mcpServers": {"本地服务": {"command": ""}}}, ensure_ascii=True
                ),
                encoding="utf-8",
            )
            stdout_buffer = _NoCloseBytesIO()
            stderr_buffer = _NoCloseBytesIO()
            stdout_stream = _NoReconfigureStream(
                stdout_buffer, encoding="ascii", errors="strict"
            )
            stderr_stream = _NoReconfigureStream(
                stderr_buffer, encoding="ascii", errors="strict"
            )
            code = self._run_main(
                [str(SCRIPT), "--check", str(config)],
                stdout_stream,
                stderr_stream,
            )
            self.assertEqual(code, 1)
            self.assertEqual(stdout_buffer.getvalue(), b"")
            self.assertEqual(
                stderr_buffer.getvalue().decode("utf-8").strip(),
                "ERROR: [本地服务] command must be a non-empty string (got str)",
            )


if __name__ == "__main__":
    unittest.main()
