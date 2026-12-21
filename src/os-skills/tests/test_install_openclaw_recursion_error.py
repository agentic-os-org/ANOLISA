#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for RecursionError handling in OpenClaw config merges."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from codecs import BOM_UTF8
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"
SECRET_SENTINEL = "existing-credential-sentinel-value"
OLD_BACKUP = b'{"previous": true}\n'


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_recursion", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _build_nested_dict(key: str, depth: int, leaf=None) -> dict:
    current = {} if leaf is None else leaf
    for _ in range(depth):
        current = {key: current}
    return current


class TestOpenClawConfigRecursionError(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="openclaw-recursion-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config_path = self.root / "openclaw.json"
        self.backup_path = self.root / "openclaw.json.bak"
        self.base_update = {"models": {"mode": "merge"}}

    def _snapshot(self) -> dict:
        return {entry.name: entry.read_bytes() for entry in self.root.iterdir()}

    def _seed(self, raw: bytes, existing_backup=None) -> dict:
        self.config_path.write_bytes(raw)
        self.backup_path.unlink(missing_ok=True)
        if existing_backup is not None:
            self.backup_path.write_bytes(existing_backup)
        return self._snapshot()

    def _run_cli(self) -> subprocess.CompletedProcess:
        cmd = [
            sys.executable, "-B", str(SCRIPT), "--config", str(self.config_path),
            "--api-key", "test-placeholder-key", "--skip-install-openclaw",
            "--skip-gateway", "--skip-preflight",
        ]
        return subprocess.run(
            cmd, env={"HOME": str(self.root), "PATH": os.defpath, "PYTHONUTF8": "1"},
            capture_output=True, check=False, encoding="utf-8", timeout=30,
        )

    def test_deeply_nested_existing_object_and_array_rejected_without_touching_files(self) -> None:
        nested_object = '{"a":' * 1500 + "{}" + "}" * 1500
        nested_array = "[" * 1500 + "]" * 1500
        payloads = (
            ("object", ('{"privateToken": "' + SECRET_SENTINEL + '", "deep": ' + nested_object + "}").encode("utf-8")),
            ("array", ('{"privateToken": "' + SECRET_SENTINEL + '", "deep": ' + nested_array + "}").encode("utf-8")),
            ("bom_object", BOM_UTF8 + ('{"privateToken": "' + SECRET_SENTINEL + '", "deep": ' + nested_object + "}").encode("utf-8")),
        )
        for label, raw in payloads:
            for existing_backup in (None, OLD_BACKUP):
                with self.subTest(label=label, existing_backup=existing_backup is not None):
                    before = self._seed(raw, existing_backup)
                    with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as raised:
                        self.ioc.apply_config(self.base_update, self.config_path)
                    message = str(raised.exception)
                    self.assertIn(str(self.config_path), message)
                    self.assertIn("nesting is too deep", message)
                    self.assertNotIn(SECRET_SENTINEL, message)
                    self.assertNotIn("privateToken", message)
                    self.assertEqual(self._snapshot(), before)

    def test_cli_deeply_nested_existing_config_exits_one_without_traceback(self) -> None:
        raw = ('{"privateToken": "' + SECRET_SENTINEL + '", "deep": ' + '{"a":' * 1500 + "{}" + "}" * 1500 + "}").encode("utf-8")
        before = self._seed(raw)
        result = self._run_cli()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(str(self.config_path), result.stderr)
        self.assertIn("nesting is too deep", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("Config written", result.stdout)
        self.assertNotIn(SECRET_SENTINEL, result.stdout + result.stderr)
        self.assertNotIn("privateToken", result.stdout + result.stderr)
        self.assertEqual(self._snapshot(), before)

    def test_json_loads_recursion_error_rejected_and_releases_lock(self) -> None:
        before = self._seed(b'{"gateway": {"mode": "local"}}')
        with mock.patch.object(self.ioc.json, "loads", side_effect=RecursionError("depth")), contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as raised:
            self.ioc.apply_config(self.base_update, self.config_path)
        self.assertIn(f"Cannot safely update OpenClaw config {self.config_path}", str(raised.exception))
        self.assertIn("JSON nesting is too deep", str(raised.exception))
        self.assertEqual(self._snapshot(), before)
        with contextlib.redirect_stdout(io.StringIO()):
            self.ioc.apply_config(self.base_update, self.config_path)
        self.assertEqual(json.loads(self.config_path.read_text(encoding="utf-8")), {"gateway": {"mode": "local"}, "models": {"mode": "merge"}})

    def test_deep_merge_recursion_error_rejected_before_backup_or_write(self) -> None:
        depth = sys.getrecursionlimit() + 50
        existing_tree = _build_nested_dict("layer", depth, {"secret": SECRET_SENTINEL})
        override_tree = _build_nested_dict("layer", depth, {"updated": True})
        before = self._seed(b'{"placeholder": true}')
        with mock.patch.object(self.ioc.json, "loads", return_value=existing_tree), contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as raised:
            self.ioc.apply_config(override_tree, self.config_path)
        self.assertIn(f"Cannot safely update OpenClaw config {self.config_path}", str(raised.exception))
        self.assertIn("config nesting is too deep", str(raised.exception))
        self.assertNotIn(SECRET_SENTINEL, str(raised.exception))
        self.assertEqual(self._snapshot(), before)

    def test_write_private_json_recursion_error_preserves_files_and_cleans_staging(self) -> None:
        raw = ('{"gateway": {"mode": "local"}, "privateToken": "' + SECRET_SENTINEL + '"}').encode("utf-8")
        deep_config = {"nested": _build_nested_dict("k", sys.getrecursionlimit() + 50)}
        for existing_backup in (None, OLD_BACKUP):
            with self.subTest(existing_backup=existing_backup is not None):
                before = self._seed(raw, existing_backup)
                with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as raised:
                    self.ioc.apply_config(deep_config, self.config_path)
                self.assertIn(f"Cannot write OpenClaw config {self.config_path}", str(raised.exception))
                self.assertIn("config nesting is too deep", str(raised.exception))
                self.assertNotIn(SECRET_SENTINEL, str(raised.exception))
                self.assertEqual(self._snapshot(), before)
        before = self._seed(raw)
        with mock.patch.object(self.ioc.json, "dump", side_effect=RecursionError("depth")), contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as raised:
            self.ioc.apply_config(self.base_update, self.config_path)
        self.assertIn(f"Cannot write OpenClaw config {self.config_path}", str(raised.exception))
        self.assertIn("config nesting is too deep", str(raised.exception))
        self.assertEqual(self._snapshot(), before)

    def test_normal_nested_config_still_merges_and_preserves_backup(self) -> None:
        original = json.dumps({"gateway": {"mode": "local", "port": 18789}, "channels": {"dingtalk": {"enabled": True}}, "plugins": {"allow": ["tokenless"]}}, indent=2).encode("utf-8")
        self._seed(original)
        update = {"models": {"mode": "merge", "providers": {"bailian": {"api": "anthropic-messages"}}}, "plugins": {"allow": ["dingtalk"]}}
        with contextlib.redirect_stdout(io.StringIO()):
            self.ioc.apply_config(update, self.config_path)
        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["gateway"], {"mode": "local", "port": 18789})
        self.assertEqual(saved["channels"], {"dingtalk": {"enabled": True}})
        self.assertEqual(saved["models"]["providers"]["bailian"]["api"], "anthropic-messages")
        self.assertEqual(saved["plugins"]["allow"], ["tokenless", "dingtalk"])
        self.assertEqual(self.backup_path.read_bytes(), original)
        self.assertEqual(set(self.root.iterdir()), {self.config_path, self.backup_path})


if __name__ == "__main__":
    unittest.main()
