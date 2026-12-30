# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Junction boundary for OpenClaw evidence writers."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.agents.openclaw.evidence_probes import write_evidence_json
from swe_runner.common.models import AgentConfig, Settings, SWEInstance
from swe_runner.run.io.input_manifest import write_input_manifest


def _junction(link: Path, target: Path) -> None:
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


class _FakeLinkPath:
    def __init__(self, *, symlink: bool, junction: bool) -> None:
        self._symlink = symlink
        self._junction = junction

    def is_symlink(self) -> bool:
        return self._symlink

    def is_junction(self) -> bool:
        return self._junction


class IsLinkOrJunctionTests(unittest.TestCase):
    def test_reports_symlinks_junctions_and_regular_paths(self) -> None:
        from swe_runner.common.path_validation import is_link_or_junction

        self.assertTrue(is_link_or_junction(_FakeLinkPath(symlink=True, junction=False)))
        self.assertTrue(is_link_or_junction(_FakeLinkPath(symlink=False, junction=True)))
        self.assertFalse(is_link_or_junction(_FakeLinkPath(symlink=False, junction=False)))


@unittest.skipUnless(sys.platform == "win32", "NTFS directory junctions are Windows-only")
class LinkedEvidenceWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="linked-evidence-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_evidence_writer_rejects_junction_evidence_directory(self) -> None:
        output_dir = self.root / "ev-out"
        output_dir.mkdir()
        outside = self.root / "outside-evidence"
        outside.mkdir()
        junction = output_dir / "openclaw-headroom-evidence"
        _junction(junction, outside)
        self.assertTrue(junction.is_junction())

        result = write_evidence_json(output_dir, "openclaw-headroom-evidence", "case-1", {"instance_id": "case-1"})

        self.assertIsNone(result)
        self.assertEqual(list(outside.iterdir()), [])

    def test_evidence_writer_rejects_junction_output_directory(self) -> None:
        real = self.root / "ev-real"
        real.mkdir()
        linked = self.root / "ev-linked"
        _junction(linked, real)
        self.assertTrue(linked.is_junction())

        result = write_evidence_json(linked, "openclaw-headroom-evidence", "case-1", {"instance_id": "case-1"})

        self.assertIsNone(result)
        self.assertEqual(list(real.iterdir()), [])

    def test_evidence_writer_writes_under_regular_directory(self) -> None:
        output_dir = self.root / "ev-regular"

        written = write_evidence_json(output_dir, "openclaw-headroom-evidence", "case-1", {"instance_id": "case-1"})

        self.assertEqual(written, output_dir / "openclaw-headroom-evidence" / "case-1.json")
        self.assertTrue(written.is_file())


@unittest.skipUnless(sys.platform == "win32", "NTFS directory junctions are Windows-only")
class LinkedInputManifestWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="linked-input-manifest-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _prepared(self, output_dir: Path) -> PreparedAgentRun:
        work_dir = self.root / "repo"
        work_dir.mkdir(exist_ok=True)
        return PreparedAgentRun(
            instance=SWEInstance(
                instance_id="django__django-1",
                repo="django/django",
                version="3.2",
                base_commit="abc123",
                problem_statement="Fix",
                patch="",
                test_patch="",
            ),
            settings=Settings(
                agent=AgentConfig(name="cosh", timeout=60, step_limit=0, workers=1),
                output={"output_dir": output_dir},
            ),
            work_dir=work_dir,
            prompt="Solve.",
            timeout=60,
            max_turns=0,
            base_revision="abc123",
            metadata={},
        )

    def _write(self, output_dir: Path) -> Path:
        with patch(
            "swe_runner.run.io.input_manifest._runner_git_info",
            return_value={"repo_root": "/repo", "commit": "rev", "dirty": False, "status_porcelain_sha256": "0" * 64},
        ):
            return write_input_manifest(output_dir, agent_name="cosh", prepared=self._prepared(output_dir))

    def test_input_manifest_rejects_junction_input_manifests_directory(self) -> None:
        output_dir = self.root / "run"
        output_dir.mkdir()
        outside = self.root / "outside-manifests"
        outside.mkdir()
        junction = output_dir / "input-manifests"
        _junction(junction, outside)
        self.assertTrue(junction.is_junction())

        with self.assertRaisesRegex(ValueError, "symlink path or junction"):
            self._write(output_dir)
        self.assertEqual(list(outside.iterdir()), [])

    def test_input_manifest_rejects_junction_output_directory(self) -> None:
        real = self.root / "run-real"
        real.mkdir()
        linked = self.root / "run-linked"
        _junction(linked, real)
        self.assertTrue(linked.is_junction())

        with self.assertRaisesRegex(ValueError, "symlink path or junction"):
            self._write(linked)
        self.assertEqual(list(real.iterdir()), [])

    def test_input_manifest_writes_under_regular_directory(self) -> None:
        output_dir = self.root / "run-regular"

        written = self._write(output_dir)

        self.assertTrue(written.is_file())
        self.assertEqual(written.parent.parent.name, "input-manifests")


if __name__ == "__main__":
    unittest.main()
