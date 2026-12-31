#!/usr/bin/env python3
"""Regression tests: anolisa-guide setup_env.py must reject abbreviated options.

argparse accepts unambiguous long-option prefixes by default, so undocumented
forms such as ``--f`` silently meant ``--force`` and started a forced venv
rebuild. Only the documented option spellings may be accepted.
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
SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others/anolisa-guide/scripts/setup_env.py"
)


class _Reached(Exception):
    """Raised when main() gets past argument parsing."""


def _load_setup_env():
    spec = importlib.util.spec_from_file_location("guide_setup_env_abbrev", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestGuideSetupEnvAbbreviatedOptions(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_setup_env()

    def test_abbreviated_options_are_rejected(self) -> None:
        for argv in (["--f"], ["--fo"], ["--forc"], ["--c"], ["--che"]):
            with self.subTest(argv=argv):
                stderr = io.StringIO()
                with patch.object(self.mod, "check_venv", side_effect=_Reached), \
                        patch.object(self.mod, "_ensure_safe_parent_dir", side_effect=_Reached), \
                        redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as caught:
                        self.mod.main(argv)
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("unrecognized arguments", stderr.getvalue())

    def test_documented_options_still_parse(self) -> None:
        for argv in (["--force"], ["--check"]):
            with self.subTest(argv=argv):
                with patch.object(self.mod, "check_venv", side_effect=_Reached), \
                        patch.object(self.mod, "_ensure_safe_parent_dir", side_effect=_Reached):
                    with self.assertRaises(_Reached):
                        self.mod.main(argv)


if __name__ == "__main__":
    unittest.main()
