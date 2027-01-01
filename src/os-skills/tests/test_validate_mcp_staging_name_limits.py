# SPDX-License-Identifier: Apache-2.0
"""Exercise MCP config publication at the directory's filename limit."""

import importlib.util
import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai/setup-mcp/scripts/validate_mcp.py"
)
PAYLOAD = json.dumps({"mcpServers": {"s": {"command": "npx"}}})


def _load_module():
    spec = importlib.util.spec_from_file_location("validate_mcp", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(hasattr(os, "pathconf"), "requires POSIX filename limits")
class StagingNameTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.limit = os.pathconf(self.root, "PC_NAME_MAX")
        if self.limit <= 0:
            self.skipTest("directory has no finite filename limit")
        self.module = _load_module()

    def config(self, size: int) -> Path:
        return self.root / ("x" * (size - len(".json")) + ".json")

    def merge(self, path: Path) -> None:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.module.merge(PAYLOAD, str(path))

    def test_first_creation_uses_full_filename_limit(self) -> None:
        config = self.config(self.limit)
        self.merge(config)
        self.assertEqual(
            json.loads(config.read_text(encoding="utf-8")),
            {"mcpServers": {"s": {"command": "npx"}}},
        )
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
        self.assertEqual(list(self.root.iterdir()), [config])

    def test_update_uses_full_filename_limit(self) -> None:
        config = self.config(self.limit)
        config.write_text('{"mcpServers": {}}', encoding="utf-8")
        config.chmod(0o600)
        self.merge(config)
        self.assertEqual(
            json.loads(config.read_text(encoding="utf-8")),
            {"mcpServers": {"s": {"command": "npx"}}},
        )
        self.assertEqual(list(self.root.iterdir()), [config])

    def test_corrupt_config_backup_up_to_exact_limit(self) -> None:
        config = self.config(self.limit - 4)
        backup = self.root / (config.name + ".bak")
        self.assertEqual(len(os.fsencode(backup.name)), self.limit)
        config.write_bytes(b"{not json")
        config.chmod(0o600)
        self.merge(config)
        self.assertEqual(
            json.loads(config.read_text(encoding="utf-8")),
            {"mcpServers": {"s": {"command": "npx"}}},
        )
        self.assertEqual(backup.read_bytes(), b"{not json")
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(
            sorted(p.name for p in self.root.iterdir()),
            sorted([config.name, backup.name]),
        )


if __name__ == "__main__":
    unittest.main()
