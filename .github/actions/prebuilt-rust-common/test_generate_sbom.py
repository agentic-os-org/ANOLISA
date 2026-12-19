#!/usr/bin/env python3
"""Exercise generate-sbom.py sidecar diagnostics against the real source."""

from __future__ import annotations

import ast
import io
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

SOURCE = Path(__file__).with_name("generate-sbom.py")
FUNCTIONS = {"die", "read_sidecar"}


class ReadSidecarTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.sidecar = Path(temporary.name) / "artifact.tar.gz.sha256"

    def load_reader(self, stderr: io.StringIO):
        """Exec the repository's die/read_sidecar source in a stub namespace."""
        source = SOURCE.read_text(encoding="utf-8")
        module = ast.parse(source, filename=str(SOURCE))
        snippets = {
            node.name: ast.get_source_segment(source, node)
            for node in module.body
            if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS
        }
        self.assertEqual(set(snippets), FUNCTIONS)
        self.assertTrue(all(snippet is not None for snippet in snippets.values()))
        namespace = {
            "re": re,
            "Path": Path,
            "sys": SimpleNamespace(stderr=stderr),
        }
        exec("\n\n".join(snippets[name] for name in ("die", "read_sidecar")), namespace)
        return namespace["read_sidecar"]

    def call(
        self, payload: bytes, filename: str = "artifact.tar.gz"
    ) -> tuple[str | None, str]:
        self.sidecar.write_bytes(payload)
        stderr = io.StringIO()
        reader = self.load_reader(stderr)
        try:
            return reader(self.sidecar, filename), stderr.getvalue()
        except SystemExit as error:
            self.assertEqual(error.code, 1)
            return None, stderr.getvalue()

    def test_undecodable_sidecar_is_reported(self) -> None:
        checksum, stderr = self.call(b"\xff  artifact.tar.gz\n")
        self.assertIsNone(checksum)
        self.assertIn("ERROR: cannot read checksum sidecar ", stderr)
        self.assertIn(str(self.sidecar), stderr)
        self.assertIn("codec can't decode byte", stderr)

    def test_valid_sidecar_returns_checksum(self) -> None:
        checksum, stderr = self.call(b"a" * 64 + b"  artifact.tar.gz\n")
        self.assertEqual(checksum, "a" * 64)
        self.assertEqual(stderr, "")

    def test_wrong_filename_message_is_stable(self) -> None:
        checksum, stderr = self.call(b"a" * 64 + b"  other.tar.gz\n")
        self.assertIsNone(checksum)
        self.assertEqual(
            stderr,
            f"ERROR: checksum sidecar does not identify artifact.tar.gz: "
            f"{self.sidecar}\n",
        )

    def test_two_line_sidecar_message_is_stable(self) -> None:
        line = b"a" * 64 + b"  artifact.tar.gz\n"
        checksum, stderr = self.call(line + line)
        self.assertIsNone(checksum)
        self.assertEqual(
            stderr,
            f"ERROR: checksum sidecar must contain exactly one line: {self.sidecar}\n",
        )


if __name__ == "__main__":
    unittest.main()
