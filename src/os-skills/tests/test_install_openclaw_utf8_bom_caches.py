"""UTF-8 BOM JSON caches must be parsed rather than dropped or skipped."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_utf8_bom", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_bom_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))


class Utf8BomCacheHelpersTest(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_installer()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.paired = self.root / "devices" / "paired.json"
        self.device_auth = self.root / "identity" / "device-auth.json"
        self.args = SimpleNamespace(config=str(self.root / "openclaw.json"))

    def test_clear_read_only_operator_pairings_accepts_utf8_bom(self) -> None:
        _write_bom_json(
            self.paired,
            {
                "readonly-op": {"role": "operator", "scopes": ["operator.read"]},
                "writable-op": {"role": "operator", "scopes": ["operator.write"]},
                "viewer": {"role": "viewer", "scopes": ["viewer.read"]},
            },
        )

        self.module.clear_read_only_operator_pairings(self.args)

        raw_after = self.paired.read_bytes()
        self.assertFalse(raw_after.startswith(b"\xef\xbb\xbf"))
        parsed = json.loads(raw_after.decode("utf-8"))
        self.assertNotIn("readonly-op", parsed)
        self.assertIn("writable-op", parsed)
        self.assertIn("viewer", parsed)

    def test_cached_operator_has_write_scope_accepts_utf8_bom(self) -> None:
        _write_bom_json(
            self.device_auth,
            {"tokens": {"operator": {"scopes": ["operator.write"]}}},
        )

        self.assertTrue(self.module.cached_operator_has_write_scope(self.args))

    def test_clear_cached_operator_device_auth_preserves_non_operator_bom_cache(
        self,
    ) -> None:
        _write_bom_json(
            self.device_auth,
            {"tokens": {"viewer": {"scopes": ["viewer.read"]}}},
        )

        self.module.clear_cached_operator_device_auth(self.args)

        self.assertTrue(self.device_auth.exists())
        self.assertFalse(self.device_auth.with_name("device-auth.json.bak").exists())

    def test_clear_cached_operator_device_auth_strips_operator_token_from_bom_cache(
        self,
    ) -> None:
        _write_bom_json(
            self.device_auth,
            {
                "tokens": {
                    "operator": {"scopes": ["operator.read"]},
                    "viewer": {"scopes": ["viewer.read"]},
                }
            },
        )

        self.module.clear_cached_operator_device_auth(self.args)

        self.assertTrue(self.device_auth.exists())
        self.assertFalse(self.device_auth.with_name("device-auth.json.bak").exists())
        parsed = json.loads(self.device_auth.read_text(encoding="utf-8"))
        self.assertEqual(parsed, {"tokens": {"viewer": {"scopes": ["viewer.read"]}}})


if __name__ == "__main__":
    unittest.main()
