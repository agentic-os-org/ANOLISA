#!/usr/bin/env python3
"""Regression tests for CycloneDX metadata.tools forms in the artifact verifier."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

VERIFIER = Path(__file__).with_name("verify-artifacts.py")
VERSION = "1.2.3"
ARCHIVE = f"os-skills-{VERSION}-linux-x86_64.tar.gz"
ARTIFACT_ID = f"os-skills-{VERSION}-linux-x86_64-tar"
PACKAGER = {"vendor": "ANOLISA", "name": "os-skills-packager", "version": "1"}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_sidecar(path: Path) -> None:
    Path(f"{path}.sha256").write_text(f"{digest(path)}  {path.name}\n", encoding="utf-8")


def write_artifact(directory: Path, tools: object) -> None:
    archive = directory / ARCHIVE
    with tarfile.open(archive, "w:gz") as package:
        payload = b"fixture\n"
        member = tarfile.TarInfo("skills/fixture/SKILL.md")
        member.size = len(payload)
        package.addfile(member, io.BytesIO(payload))
    write_sidecar(archive)
    document = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "metadata": {
            "tools": tools,
            "component": {
                "type": "application",
                "name": "os-skills",
                "version": VERSION,
                "bom-ref": ARTIFACT_ID,
                "hashes": [{"alg": "SHA-256", "content": digest(archive)}],
                "properties": [
                    {"name": "anolisa:artifact:name", "value": archive.name},
                    {"name": "anolisa:target:os", "value": "linux"},
                    {"name": "anolisa:target:arch", "value": "x86_64"},
                ],
            },
        },
        "components": [{"type": "file", "name": "fixture", "bom-ref": "fixture"}],
        "dependencies": [
            {"ref": ARTIFACT_ID, "dependsOn": ["fixture"]},
            {"ref": "fixture", "dependsOn": []},
        ],
    }
    sbom = Path(f"{archive}.cdx.json")
    sbom.write_text(json.dumps(document), encoding="utf-8")
    write_sidecar(sbom)


class MetadataToolsTests(unittest.TestCase):
    def verify(self, tools: object) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            write_artifact(directory, tools)
            return subprocess.run(
                [
                    sys.executable, str(VERIFIER),
                    "--directory", str(directory),
                    "--component", "os-skills",
                    "--version", VERSION,
                    "--layout", "flat",
                    "--os", "linux",
                    "--arch", "x86_64",
                ],
                capture_output=True, text=True, encoding="utf-8", timeout=15,
            )

    def test_list_form_packager_is_accepted(self) -> None:
        result = self.verify([PACKAGER])
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_object_form_packager_is_accepted(self) -> None:
        result = self.verify({"components": [PACKAGER]})
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_object_form_without_packager_is_rejected(self) -> None:
        result = self.verify({"components": [{"name": "other", "version": "1"}]})
        self.assertEqual(result.returncode, 1)
        self.assertIn("SBOM does not identify os-skills-packager 1", result.stderr)


if __name__ == "__main__":
    unittest.main()
