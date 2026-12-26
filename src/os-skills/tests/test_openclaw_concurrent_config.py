# SPDX-License-Identifier: Apache-2.0
"""Exercise overlapping installer processes at the config publication boundary."""

import io
import json
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai/install-openclaw/scripts/install_openclaw.py"
)
OTHER_WRITER = """
import runpy, sys
from pathlib import Path
apply = runpy.run_path(sys.argv[1])["apply_config"]
apply({"plugins": {"allow": ["second"]}}, Path(sys.argv[2]))
"""


class ConcurrentConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "openclaw.json"
        self.backup = self.path.with_suffix(".json.bak")
        self.apply = runpy.run_path(str(SCRIPT))["apply_config"]
        self.first = {"plugins": {"allow": ["first"]}}

    def other_writer(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", OTHER_WRITER, str(SCRIPT), str(self.path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def check_overlap(self) -> None:
        publish = self.apply.__globals__["write_private_json"]
        attempts = []

        def overlap(path: Path, data: dict, **kwargs) -> None:
            # This writer already computed its merge. Any concurrent success
            # here would be silently lost at the pending replacement.
            files = (path, self.backup)
            before = {p: p.read_bytes() for p in files if p.exists()}
            attempts.append(self.other_writer())
            self.assertEqual({p: p.read_bytes() for p in files if p.exists()}, before)
            publish(path, data, **kwargs)

        with (
            patch.dict(self.apply.__globals__, write_private_json=overlap),
            redirect_stdout(io.StringIO()),
        ):
            self.apply(self.first, self.path)

        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].returncode, 1, attempts[0].stderr)
        self.assertIn("busy", attempts[0].stderr)
        self.assertNotIn("Config written", attempts[0].stdout)
        first_version = self.path.read_bytes()
        self.assertEqual(json.loads(first_version)["plugins"]["allow"], ["first"])
        retry = self.other_writer()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        saved = json.loads(self.path.read_bytes())
        self.assertEqual(saved["plugins"]["allow"], ["first", "second"])
        self.assertEqual(self.backup.read_bytes(), first_version)
        self.assertEqual(set(self.path.parent.iterdir()), {self.path, self.backup})

    def test_concurrent_creation(self) -> None:
        self.check_overlap()

    def test_concurrent_update(self) -> None:
        self.path.write_bytes(b'{"gateway":{"mode":"local"}}')
        self.check_overlap()
        self.assertEqual(json.loads(self.path.read_bytes())["gateway"]["mode"], "local")

    def test_failed_publication_releases_lock(self) -> None:
        self.path.write_bytes(b"{}")
        with (
            patch("os.replace", side_effect=OSError("replace failed")),
            redirect_stdout(io.StringIO()),
            self.assertRaises(OSError),
        ):
            self.apply(self.first, self.path)
        self.assertEqual(self.path.read_bytes(), b"{}")
        retry = self.other_writer()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.backup.read_bytes(), b"{}")

    def test_dry_run_does_not_create_a_config_directory(self) -> None:
        path = self.path.parent / "absent" / self.path.name
        with redirect_stdout(io.StringIO()):
            self.apply(self.first, path, dry_run=True)
        self.assertFalse(path.parent.exists())
