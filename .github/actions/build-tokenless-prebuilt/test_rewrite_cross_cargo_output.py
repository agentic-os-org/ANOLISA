#!/usr/bin/env python3
"""Tests for the Cross Cargo JSON output rewriter."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

REWRITER = Path(__file__).with_name("rewrite-cross-cargo-output.py")


class RewriteCrossCargoOutputTests(unittest.TestCase):
    def rewrite(self, project_root: str, payload: bytes) -> bytes:
        completed = subprocess.run(
            [sys.executable, str(REWRITER), project_root],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return completed.stdout

    def test_package_id_url_encodes_project_root(self) -> None:
        project_root = "/tmp/anolisa space"
        payload = (
            b'{"reason":"compiler-artifact","package_id":"path+file:///project#demo@0.1.0",'
            b'"manifest_path":"/project/Cargo.toml",'
            b'"filenames":["/target/x86_64-unknown-linux-gnu/release/libdemo.so"]}\n'
        )
        output = self.rewrite(project_root, payload)
        message = json.loads(output)
        self.assertEqual(
            message["package_id"],
            "path+file:///tmp/anolisa%20space#demo@0.1.0",
        )
        self.assertEqual(message["manifest_path"], "/tmp/anolisa space/Cargo.toml")
        self.assertEqual(
            message["filenames"],
            ["/tmp/anolisa space/target/x86_64-unknown-linux-gnu/release/libdemo.so"],
        )

    def test_does_not_rewrite_prefix_collisions(self) -> None:
        project_root = "/tmp/anolisa-src"
        payload = (
            b'{"reason":"compiler-artifact","package_id":"path+file:///projects/other#dep@1.0",'
            b'"manifest_path":"/projects/other/Cargo.toml",'
            b'"filenames":["/targets/x/release/lib.so"]}\n'
        )
        self.assertEqual(self.rewrite(project_root, payload), payload)

    def test_rewrites_normal_cross_paths_verbatim(self) -> None:
        project_root = "/tmp/anolisa-src"
        payload = (
            b'{"reason":"compiler-artifact","package_id":"path+file:///project#tokenless-python@0.7.14",'
            b'"manifest_path":"/project/Cargo.toml",'
            b'"filenames":["/target/x86_64-unknown-linux-gnu/python-release/libanolisa_tokenless.so"]}\n'
        )
        expected = (
            b'{"reason":"compiler-artifact","package_id":"path+file:///tmp/anolisa-src#tokenless-python@0.7.14",'
            b'"manifest_path":"/tmp/anolisa-src/Cargo.toml",'
            b'"filenames":["/tmp/anolisa-src/target/x86_64-unknown-linux-gnu/python-release/libanolisa_tokenless.so"]}\n'
        )
        self.assertEqual(self.rewrite(project_root, payload), expected)


if __name__ == "__main__":
    unittest.main()
