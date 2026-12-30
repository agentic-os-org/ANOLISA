"""An unreadable OpenClaw config or cache must not escape as a traceback.

`openclaw.json` and the operator caches beside it are the files most likely to
be left half-written by an interrupted install, so `install_openclaw.py` reads
them defensively: the caches fall back to "absent" and the config is reported
as invalid JSON. A text-mode `json.load()` decodes before it parses, so a
non-UTF-8 file raises `UnicodeDecodeError` -- which is neither `OSError` nor
`json.JSONDecodeError`, so those handlers never saw it and the operator got a
bare traceback instead of the message.

Lives under `src/os-skills/tests/` rather than the repository-root suite
because `.github/workflows/os-skills-prebuilt-ci.yaml` discovers this directory
whenever `src/os-skills/**` changes, which any fix in this area does. The
filename uses underscores on purpose: `unittest discover` skips a module whose
name contains a hyphen without reporting anything.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_undecodable", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class UndecodableCacheTest(unittest.TestCase):
    """The caches are treated as absent, not as a crash."""

    def setUp(self) -> None:
        self.module = _load_installer()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.paired = self.root / "devices" / "paired.json"
        self.device_auth = self.root / "identity" / "device-auth.json"
        self.paired.parent.mkdir()
        self.device_auth.parent.mkdir()
        for target in (self.paired, self.device_auth):
            target.write_bytes(b'{"tokens": "\xff"}')
        self.args = SimpleNamespace(config=str(self.root / "config.json"))

    def test_undecodable_caches_fall_back(self) -> None:
        self.assertIsNone(self.module.clear_read_only_operator_pairings(self.args))
        self.assertFalse(self.module.cached_operator_has_write_scope(self.args))
        self.module.clear_cached_operator_device_auth(self.args)

    def test_the_bad_cache_is_moved_aside_not_left_to_be_parsed_again(self) -> None:
        self.module.clear_cached_operator_device_auth(self.args)
        self.assertFalse(self.device_auth.exists())
        self.assertTrue(self.device_auth.with_name("device-auth.json.bak").exists())

    def test_unreadable_parent_dir_and_stat_error_fall_back(self) -> None:
        perm_err = PermissionError(13, "Permission denied")
        with mock.patch.object(Path, "exists", side_effect=perm_err), mock.patch.object(
            Path, "read_text", side_effect=perm_err
        ), mock.patch.object(Path, "read_bytes", side_effect=perm_err):
            self.assertIsNone(self.module.clear_read_only_operator_pairings(self.args))
            self.assertFalse(self.module.cached_operator_has_write_scope(self.args))
            self.assertIsNone(self.module.clear_cached_operator_device_auth(self.args))
        self.assertFalse(self.device_auth.with_name("device-auth.json.bak").exists())

        if os.name == "posix" and os.geteuid() != 0:
            os.chmod(self.paired.parent, 0o400)
            os.chmod(self.device_auth.parent, 0o400)
            try:
                self.assertIsNone(self.module.clear_read_only_operator_pairings(self.args))
                self.assertFalse(self.module.cached_operator_has_write_scope(self.args))
                self.assertIsNone(self.module.clear_cached_operator_device_auth(self.args))
            finally:
                os.chmod(self.paired.parent, 0o700)
                os.chmod(self.device_auth.parent, 0o700)
            self.assertTrue(self.paired.exists())
            self.assertTrue(self.device_auth.exists())
            self.assertFalse(self.device_auth.with_name("device-auth.json.bak").exists())

    def test_deeply_nested_and_surrogate_caches_fall_back_consistently(self) -> None:
        deep_raw = b'{"x":{"y":{}}}'
        self.paired.write_bytes(deep_raw)
        self.device_auth.write_bytes(deep_raw)
        with mock.patch.object(
            self.module.json,
            "loads",
            side_effect=RecursionError("maximum recursion depth exceeded"),
        ):
            self.assertIsNone(self.module.clear_read_only_operator_pairings(self.args))
            self.assertFalse(self.module.cached_operator_has_write_scope(self.args))
            self.assertIsNone(self.module.clear_cached_operator_device_auth(self.args))
        self.assertFalse(self.device_auth.exists())
        self.assertEqual(self.device_auth.with_name("device-auth.json.bak").read_bytes(), deep_raw)

        surrogate_raw = (
            '{"tokens":{"operator":{"scopes":["operator.read"]},"other":"\\ud800"}}'
        ).encode("ascii")
        self.device_auth.write_bytes(surrogate_raw)
        self.assertIsNone(self.module.clear_cached_operator_device_auth(self.args))
        self.assertFalse(self.device_auth.exists())
        self.assertEqual(self.device_auth.with_name("device-auth.json.bak").read_bytes(), surrogate_raw)


class UndecodableConfigTest(unittest.TestCase):
    """The install main path reports the config instead of tracebacking."""

    def setUp(self) -> None:
        self.module = _load_installer()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_apply_config_reports_an_undecodable_config(self) -> None:
        config = self.root / "openclaw.json"
        original = b'{"mcp": {"servers": "\xff"}}'
        config.write_bytes(original)

        with self.assertRaises(SystemExit) as raised:
            self.module.apply_config({"mcp": {"servers": {}}}, config)

        message = str(raised.exception)
        self.assertIn("Cannot decode", message)
        self.assertIn("as UTF-8", message)
        self.assertIn(str(config), message)
        self.assertEqual(config.read_bytes(), original)
        # A SystemExit is the contract; an escaping decode error is the defect.
        self.assertNotIsInstance(raised.exception, UnicodeDecodeError)

    def test_apply_config_reports_malformed_json(self) -> None:
        config = self.root / "openclaw.json"
        original = b'{"mcp": {"servers": {}}'
        config.write_bytes(original)

        with self.assertRaises(SystemExit) as raised:
            self.module.apply_config({"mcp": {"servers": {}}}, config)

        message = str(raised.exception)
        self.assertIn("Invalid JSON in", message)
        self.assertIn(str(config), message)
        self.assertEqual(config.read_bytes(), original)
        self.assertNotIsInstance(raised.exception, UnicodeDecodeError)

    def test_a_valid_config_is_still_merged(self) -> None:
        config = self.root / "openclaw.json"
        config.write_text('{"gateway": {"port": 1234}}', encoding="utf-8")

        self.module.apply_config({"gateway": {"mode": "local"}}, config)

        merged = config.read_text(encoding="utf-8")
        self.assertIn('"port": 1234', merged)
        self.assertIn('"mode": "local"', merged)


if __name__ == "__main__":
    unittest.main()
