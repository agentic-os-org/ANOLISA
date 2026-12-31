# SPDX-License-Identifier: Apache-2.0
"""Regression tests for non-dict bind preview responses in auto-snapshot-aw.py."""

from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "skills"
    / "ws-ckpt"
    / "scripts"
    / "auto-snapshot-aw.py"
)


class TestAutoSnapshotAwPreview(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location("auto_snapshot_aw", SCRIPT)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_non_dict_bind_preview_returns_1_instead_of_typeerror(self) -> None:
        def fake_run(cmd: str, *args: str) -> str:
            if cmd == "sh":
                return "aw_bound\n"
            return "null\n"

        with (
            patch.object(self.mod, "run", side_effect=fake_run),
            patch.dict(
                os.environ,
                {"WS_CKPT_AW_PROVIDER": "mock-aw", "WS_CKPT_AW_TARGET": "agent-1"},
                clear=False,
            ),
            patch.object(sys, "argv", ["auto-snapshot-aw.py", "bind", "--workspace", "/tmp/ws"]),
        ):
            rc = self.mod.main()

        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
