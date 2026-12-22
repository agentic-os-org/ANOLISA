"""Regression tests for Omarchy release packaging, verification, and SBOM safety."""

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

OMARCHY_DIR = Path(__file__).resolve().parents[1]
if str(OMARCHY_DIR) not in sys.path:
    sys.path.insert(0, str(OMARCHY_DIR))

import package as omarchy_package
import sbom as omarchy_sbom
import verify_release as omarchy_verify


def _add_tar_dir(tar: tarfile.TarFile, name: str) -> None:
    info = tarfile.TarInfo(name=name)
    info.type = tarfile.DIRTYPE
    info.mode = 0o755
    info.uid = 0
    info.gid = 0
    tar.addfile(info)


def _add_tar_file(tar: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    info.mode = mode
    info.uid = 0
    info.gid = 0
    tar.addfile(info, io.BytesIO(data))


class TestOmarchyVerifyReleaseSafety(unittest.TestCase):
    def _build_valid_archive(
        self, archive_path: Path, *, duplicate_trailing_slash: bool = False
    ) -> str:
        version = "1.2.3"
        root = f"anolisa-omarchy-{version}"
        files_map: dict[str, str] = {}
        install_map: dict[str, str] = {}
        with tarfile.open(archive_path, "w:gz") as tar:
            _add_tar_dir(tar, root)
            if duplicate_trailing_slash:
                _add_tar_dir(tar, root + "/")
            _add_tar_dir(tar, f"{root}/payload")
            _add_tar_dir(tar, f"{root}/payload/bin")
            _add_tar_dir(tar, f"{root}/payload/libexec")
            _add_tar_dir(tar, f"{root}/payload/libexec/anolisa")
            _add_tar_dir(tar, f"{root}/payload/libexec/anolisa/cosh-ng")
            _add_tar_dir(tar, f"{root}/payload/plugin")

            for rel in sorted(omarchy_verify.REQUIRED):
                content = f"content-for-{rel}\n".encode("utf-8")
                mode = (
                    0o755
                    if rel.startswith("bin/")
                    or rel.rsplit("/", 1)[-1] in {"cosh-core", "cosh-shell", "cosh-gateway"}
                    else 0o644
                )
                _add_tar_file(tar, f"{root}/payload/{rel}", content, mode=mode)
                files_map[rel] = hashlib.sha256(content).hexdigest()

            for rel in ("install", "install.py", "verify_release.py", "LICENSE"):
                content = f"top-{rel}\n".encode("utf-8")
                mode = 0o755 if rel == "install" else 0o644
                _add_tar_file(tar, f"{root}/{rel}", content, mode=mode)
                install_map[rel] = hashlib.sha256(content).hexdigest()

            manifest = {
                "schema": 1,
                "version": version,
                "platform": "linux-x86_64",
                "files": files_map,
                "install_files": install_map,
            }
            _add_tar_file(
                tar,
                f"{root}/bundle.json",
                json.dumps(manifest).encode("utf-8"),
                mode=0o644,
            )
        return hashlib.sha256(archive_path.read_bytes()).hexdigest()

    def test_verify_accepts_uppercase_sha256_and_rejects_symlinks_and_trailing_slash_dups(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            archive = root / "valid.tar.gz"
            sha = self._build_valid_archive(archive)
            manifest = omarchy_verify.verify(archive, checksum=sha.upper(), version="1.2.3")
            self.assertEqual(manifest["version"], "1.2.3")

            link_archive = root / "link.tar.gz"
            link_archive.symlink_to(archive)
            with self.assertRaisesRegex(ValueError, "symlink"):
                omarchy_verify.verify(link_archive)

            dup_archive = root / "dup.tar.gz"
            self._build_valid_archive(dup_archive, duplicate_trailing_slash=True)
            with self.assertRaisesRegex(ValueError, "Duplicate path"):
                omarchy_verify.verify(dup_archive)

    def test_cli_reports_clean_error_on_invalid_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp).resolve() / "bad.tar.gz"
            bad.write_bytes(b"not-a-tarball")
            proc = subprocess.run(
                [sys.executable, str(OMARCHY_DIR / "verify_release.py"), str(bad)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("ERROR:", proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)


class TestOmarchyPackageAndSbomSafety(unittest.TestCase):
    def test_assemble_rejects_invalid_epoch_and_symlink_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            payload = root / "payload"
            payload.mkdir()
            real_dest = root / "dest"
            real_dest.mkdir()
            link_dest = root / "dest-link"
            link_dest.symlink_to(real_dest)

            with self.assertRaisesRegex(ValueError, "Epoch must be"):
                omarchy_package.assemble(payload, real_dest, {"commit": "abc"}, {}, -1)

            with self.assertRaisesRegex(ValueError, "Epoch must be"):
                omarchy_package.assemble(payload, real_dest, {"commit": "abc"}, {}, True)

            with self.assertRaisesRegex(ValueError, "symlink directory"):
                omarchy_package.assemble(payload, link_dest, {"commit": "abc"}, {}, 1700000000)

    def test_sbom_validates_depends_on_missing_cargo_pkg_and_atomic_symlink_guard(self) -> None:
        with self.assertRaisesRegex(ValueError, "dependsOn"):
            omarchy_sbom.namespace({"dependsOn": "not-a-list"}, "prefix:")

        with self.assertRaisesRegex(ValueError, "Cargo package not found"):
            omarchy_sbom.cargo_inventory({"packages": [], "resolve": {"nodes": []}}, "missing-pkg")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            archive = root / "anolisa-omarchy-1.0.0-linux-x86_64.tar.gz"
            archive.write_bytes(b"archive-bytes")
            manifest = {
                "version": "1.0.0",
                "source_commit": "deadbeef",
                "source": {"tree_sha256": "0" * 64},
                "files": {"runtime.py": "1" * 64},
                "install_files": {"install": "2" * 64},
            }
            sbom_path = omarchy_sbom.write_sbom(archive, manifest, {}, {})
            self.assertTrue(sbom_path.is_file())
            parsed = json.loads(sbom_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed["bomFormat"], "CycloneDX")

            outside = root / "outside.json"
            outside.write_text("keep", encoding="utf-8")
            sbom_path.unlink()
            sbom_path.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "symlinked SBOM"):
                omarchy_sbom.write_sbom(archive, manifest, {}, {})
            self.assertEqual(outside.read_text(encoding="utf-8"), "keep")

            link_archive = root / "link.tar.gz"
            link_archive.symlink_to(archive)
            with self.assertRaisesRegex(ValueError, "symlinked archive"):
                omarchy_sbom.write_sbom(link_archive, manifest, {}, {})


if __name__ == "__main__":
    unittest.main()
