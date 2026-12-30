#!/usr/bin/env python3
"""Regression tests: install_openclaw.py must reject abbreviated options.

argparse accepts unambiguous long-option prefixes by default, so undocumented
forms such as ``--force`` (for ``--force-install-openclaw``) or
``--no-install`` (for ``--no-install-node``) silently changed install
behaviour. Only the documented option spellings may be accepted.
"""

from __future__ import annotations

import importlib.util
import io
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_abbrev", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestInstallOpenclawAbbreviatedOptions(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def _parse_args(self, *extra_argv: str):
        with patch.object(sys, "argv", ["install_openclaw.py", *extra_argv]):
            return self.ioc.parse_args()

    def test_abbreviated_options_are_rejected(self) -> None:
        for argv in (
            ("--force",),
            ("--no-install",),
            ("--bill", "coding"),
            ("--gateway-p", "19000"),
            ("--conf", "/tmp/openclaw.json"),
        ):
            with self.subTest(argv=argv):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as caught:
                        self._parse_args(*argv)
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("unrecognized arguments", stderr.getvalue())

    def test_documented_options_still_parse(self) -> None:
        args = self._parse_args(
            "--force-install-openclaw",
            "--no-install-node",
            "--billing", "coding",
            "--gateway-port", "19000",
        )
        self.assertTrue(args.force_install_openclaw)
        self.assertTrue(args.no_install_node)
        self.assertEqual(args.billing, "coding")
        self.assertEqual(args.gateway_port, 19000)


if __name__ == "__main__":
    unittest.main()
