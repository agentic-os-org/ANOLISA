"""Regression tests for symlink rejection, epoch bounds, and atomic writes in OS Skills packaging."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
RAW_PACKAGING = PACKAGING / "raw"

with patch.object(sys, "path", [str(PACKAGING), str(RAW_PACKAGING), *sys.path]):
    import package as raw_package
    from release_catalog import read_catalog, stage, write_text_atomic


MINIMAL_COMPONENT_TOML = """[component]
name = "os-skills"
version = "1.0.0"
anolisa_min_version = "0.1.15"
modes = ["system"]

[[adapters]]
framework = "openclaw"
name = "openclaw"
display_name = "OpenClaw"
adapter_type = "skill"
trust = "first-party"
dest = "{datadir}/skills"

[[adapters.openclaw.skills]]
name = "demo"
source = "{datadir}/skills/demo/"

[[adapters]]
framework = "hermes"
name = "hermes"
display_name = "Hermes"
adapter_type = "skill"
trust = "first-party"
dest = "{datadir}/skills"

[[adapters.hermes.skills]]
name = "demo"
source = "{datadir}/skills/demo/"
"""


def _create_skill_repo(root: Path, *, init_git: bool = False) -> Path:
    (root / "packaging").mkdir(parents=True, exist_ok=True)
    (root / "packaging" / "released-skills.txt").write_text("devops/demo\n", encoding="utf-8")
    (root / "component.toml").write_text(MINIMAL_COMPONENT_TOML, encoding="utf-8")
    skill_dir = root / "devops" / "demo"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("---\nname: demo\n---\n", encoding="utf-8")
    (root / "cosh-extension.json").write_text(
        json.dumps({"name": "root", "version": "1.0.0", "skills": []}),
        encoding="utf-8",
    )
    (root / "devops" / "cosh-extension.json").write_text(
        json.dumps({"name": "devops", "version": "1.0.0", "skills": []}),
        encoding="utf-8",
    )
    if init_git:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "add", "."], cwd=root, check=True)
    return root


class OsSkillsPackagingSafetyTest(unittest.TestCase):
    def test_write_text_atomic_rejects_symlinks_and_rolls_back_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real = base / "real.txt"
            real.write_text("original", encoding="utf-8")
            link = base / "link.txt"
            link.symlink_to(real)

            with self.assertRaisesRegex(ValueError, "non-regular"):
                write_text_atomic(link, "clobbered")
            self.assertEqual(real.read_text(encoding="utf-8"), "original")

            real_dir = base / "real_dir"
            real_dir.mkdir()
            link_dir = base / "link_dir"
            link_dir.symlink_to(real_dir)
            with self.assertRaisesRegex(ValueError, "symlinked directory"):
                write_text_atomic(link_dir / "out.txt", "data")

            target = base / "atomic.txt"
            target.write_text("keep-me", encoding="utf-8")
            with patch("release_catalog.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    write_text_atomic(target, "partial")
            self.assertEqual(target.read_text(encoding="utf-8"), "keep-me")
            leftovers = [p for p in base.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_read_catalog_rejects_symlinked_catalog_file_or_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = _create_skill_repo(base / "repo")
            real_list = base / "outside.txt"
            real_list.write_text("devops/demo\n", encoding="utf-8")
            catalog = source / "packaging" / "released-skills.txt"
            catalog.unlink()
            catalog.symlink_to(real_list)

            with self.assertRaisesRegex(ValueError, "regular file"):
                read_catalog(source)

    def test_stage_rejects_symlinked_destination_before_mkdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = _create_skill_repo(base / "repo")
            released = read_catalog(source)

            dangling = base / "dangling-dest"
            dangling.symlink_to(base / "never-created")
            with self.assertRaisesRegex(ValueError, "symlink"):
                stage(source, dangling, released, "flat")
            self.assertFalse((base / "never-created").exists())

            existing_dir = base / "real-empty"
            existing_dir.mkdir()
            dir_link = base / "dir-link"
            dir_link.symlink_to(existing_dir)
            with self.assertRaisesRegex(ValueError, "symlink"):
                stage(source, dir_link, released, "flat")

            regular_file = base / "not-a-dir"
            regular_file.write_text("x", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "directory"):
                stage(source, regular_file, released, "flat")

    def test_release_catalog_manifest_cli_rejects_symlink_output_and_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = _create_skill_repo(base / "repo")
            victim = base / "victim.toml"
            victim.write_text("untouched", encoding="utf-8")
            out_link = base / "out.toml"
            out_link.symlink_to(victim)

            res = subprocess.run(
                [sys.executable, str(PACKAGING / "release_catalog.py"), "manifest", str(source), str(out_link)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(victim.read_text(encoding="utf-8"), "untouched")

            comp = source / "component.toml"
            real_comp = base / "real-component.toml"
            real_comp.write_text(MINIMAL_COMPONENT_TOML, encoding="utf-8")
            comp.unlink()
            comp.symlink_to(real_comp)
            res2 = subprocess.run(
                [sys.executable, str(PACKAGING / "release_catalog.py"), "manifest", str(source), str(base / "ok.toml")],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res2.returncode, 0)

    def test_write_text_atomic_preserves_existing_mode_and_respects_umask(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            existing = base / "existing.toml"
            existing.write_text("old", encoding="utf-8")
            existing.chmod(0o640)

            write_text_atomic(existing, "new")
            self.assertEqual(existing.read_text(encoding="utf-8"), "new")
            self.assertEqual(stat.S_IMODE(existing.stat().st_mode), 0o640)

            old_umask = os.umask(0o022)
            try:
                created = base / "created.sha256"
                write_text_atomic(created, "digest  file\n")
                self.assertEqual(stat.S_IMODE(created.stat().st_mode), 0o644)
            finally:
                os.umask(old_umask)

    def test_raw_package_rejects_out_of_range_epoch_and_symlink_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = _create_skill_repo(base / "repo", init_git=True)
            out_dir = base / "dist"

            with self.assertRaisesRegex(ValueError, "epoch is out of range"):
                raw_package.package(source, out_dir, "1.0.0", "x86_64", 10**18)

            cli_err = subprocess.run(
                [
                    sys.executable,
                    str(RAW_PACKAGING / "package.py"),
                    "--source-dir",
                    str(source),
                    "--output-dir",
                    str(out_dir),
                    "--version",
                    "1.0.0",
                    "--target-arch",
                    "x86_64",
                    "--epoch",
                    str(10**18),
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(cli_err.returncode, 0)
            self.assertIn("ERROR:", cli_err.stderr)
            self.assertNotIn("Traceback", cli_err.stderr)

            real_out = base / "real-dist"
            real_out.mkdir()
            link_out = base / "link-dist"
            link_out.symlink_to(real_out)
            with self.assertRaisesRegex(ValueError, "symlink"):
                raw_package.package(source, link_out, "1.0.0", "x86_64", 1700000000)

            out_dir.mkdir()
            victim = base / "victim.sha256"
            victim.write_text("keep", encoding="utf-8")
            (out_dir / "os-skills-1.0.0-linux-x86_64.tar.gz.sha256").symlink_to(victim)
            with self.assertRaisesRegex(ValueError, "non-regular"):
                raw_package.package(source, out_dir, "1.0.0", "x86_64", 1700000000)
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep")

    def test_raw_package_writes_valid_utf8_artifacts_atomically_under_c_locale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = _create_skill_repo(base / "repo", init_git=True)
            out_dir = base / "dist"
            env = {**os.environ, "LC_ALL": "C", "LANG": "C"}
            res = subprocess.run(
                [
                    sys.executable,
                    str(RAW_PACKAGING / "package.py"),
                    "--source-dir",
                    str(source),
                    "--output-dir",
                    str(out_dir),
                    "--version",
                    "1.0.0",
                    "--target-arch",
                    "x86_64",
                    "--epoch",
                    "1700000000",
                ],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            archive = out_dir / "os-skills-1.0.0-linux-x86_64.tar.gz"
            sbom = out_dir / "os-skills-1.0.0-linux-x86_64.tar.gz.cdx.json"
            self.assertTrue(archive.is_file())
            self.assertTrue((out_dir / f"{archive.name}.sha256").is_file())
            self.assertTrue(sbom.is_file())
            self.assertTrue((out_dir / f"{sbom.name}.sha256").is_file())
            parsed = json.loads(sbom.read_text(encoding="utf-8"))
            self.assertEqual(parsed["metadata"]["timestamp"], "2023-11-14T22:13:20+00:00")
            self.assertEqual([p for p in out_dir.iterdir() if p.name.endswith(".tmp")], [])


if __name__ == "__main__":
    unittest.main()
