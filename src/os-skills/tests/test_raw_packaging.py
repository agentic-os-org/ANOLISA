"""Regression checks for the component-owned raw OS Skills archive."""

import hashlib
import json
import os
import re
import subprocess
import tarfile
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packaging/raw/package.py"


class RawPackagingTests(unittest.TestCase):
    def build(
        self,
        source: Path,
        output: Path,
        arch: str = "x86_64",
        version: str | None = None,
        epoch: str = "1234567890",
    ):
        if version is None:
            version = tomllib.loads((source / "component.toml").read_text())["component"]["version"]
        return subprocess.run(
            [
                "python3",
                str(PACKAGE),
                "--source-dir",
                str(source),
                "--output-dir",
                str(output),
                "--version",
                version,
                "--target-arch",
                arch,
                "--epoch",
                epoch,
            ],
            capture_output=True,
            text=True,
        )

    def test_real_payload_and_reproducibility(self):
        version = tomllib.loads((ROOT / "component.toml").read_text())["component"]["version"]
        tracked = subprocess.check_output(["git", "ls-files", "-z", "--", "."], cwd=ROOT)
        tracked_paths = [Path(name) for name in os.fsdecode(tracked).split("\0") if name]
        skill_dirs = {
            Path(line) for line in (ROOT / "packaging/released-skills.txt").read_text().splitlines()
            if line and not line.startswith("#")
        }
        expected = {
            f"share/anolisa/skills/{skill.name}/{path.relative_to(skill)}"
            for skill in skill_dirs
            for path in tracked_paths
            if path.is_relative_to(skill)
        }
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            for arch in ("x86_64", "aarch64"):
                self.assertEqual(self.build(ROOT, out, arch).returncode, 0)
                archive = out / f"os-skills-{version}-linux-{arch}.tar.gz"
                digest = hashlib.sha256(archive.read_bytes()).hexdigest()
                self.assertEqual(self.build(ROOT, out, arch).returncode, 0)
                self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), digest)
                with tarfile.open(archive) as package:
                    members = {m.name.removeprefix("./"): m for m in package.getmembers()}
                    files = {name: m for name, m in members.items() if m.isfile()}
                    self.assertEqual(files[".anolisa/component.toml"].mode, 0o644)
                    contract = tomllib.loads(
                        package.extractfile(files[".anolisa/component.toml"]).read().decode()
                    )
                    self.assertEqual(contract["component"]["version"], version)
                    self.assertEqual(
                        contract["component"]["platform"]["arch"], ["x86_64", "aarch64"]
                    )
                    self.assertEqual(contract["install"]["modes"], ["user", "system"])
                    self.assertEqual(set(files), expected | {".anolisa/component.toml"})
                    self.assertTrue(
                        all(m.uid == m.gid == 0 and m.mtime == 1234567890 for m in members.values())
                    )
                    self.assertTrue(all(m.mode == 0o755 for m in members.values() if m.isdir()))
                    for name, member in files.items():
                        self.assertEqual(
                            member.mode, 0o755 if name.endswith((".sh", ".py")) else 0o644
                        )
                sbom = json.loads((out / f"{archive.name}.cdx.json").read_text())
                inventory = {c["name"]: c["hashes"][0]["content"] for c in sbom["components"]}
                self.assertEqual(set(inventory), set(files))
                self.assertEqual(sbom["metadata"]["component"]["hashes"][0]["content"], digest)
                self.assertEqual(sbom["metadata"]["component"]["properties"][2]["value"], arch)

    def test_rejects_wrong_version_and_ignores_untracked_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_contract = (ROOT / "component.toml").read_text()
            source_version = tomllib.loads(source_contract)["component"]["version"]
            prefix, patch = source_version.rsplit(".", 1)
            fixture_version = f"{prefix}.{int(patch) + 1}"
            (root / "component.toml").write_text(
                source_contract.replace(
                    f'\nversion = "{source_version}"\n',
                    f'\nversion = "{fixture_version}"\n',
                    1,
                )
            )
            skill = root / "ai/example"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("tracked")
            incubation = root / "ai/experimental"
            incubation.mkdir()
            (incubation / "SKILL.md").write_text("trial")
            (root / "packaging").mkdir()
            (root / "packaging/released-skills.txt").write_text("ai/example\n")
            with (root / "component.toml").open("a") as manifest:
                manifest.write('\n[[adapters.hermes.skills]]\nname = "experimental"\n'
                               'source = "{datadir}/skills/experimental/"\n')
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(
                ["git", "-C", str(root), "add", "component.toml", "packaging", "ai"], check=True
            )
            (skill / "cache.bin").write_bytes(b"untracked build output")
            output = root / "artifacts"
            self.assertNotEqual(self.build(root, output, version="9.9.9").returncode, 0)
            result = self.build(root, output)
            self.assertEqual(result.returncode, 0, result.stderr)
            with tarfile.open(output / f"os-skills-{fixture_version}-linux-x86_64.tar.gz") as package:
                self.assertNotIn("./share/anolisa/skills/example/cache.bin", package.getnames())
                self.assertIn("./share/anolisa/skills/example/SKILL.md", package.getnames())
                self.assertFalse(any("/experimental" in name for name in package.getnames()))
                contract = package.extractfile("./.anolisa/component.toml")
                self.assertNotIn(b"experimental", contract.read())
            (skill / "SKILL.md").unlink()
            self.assertNotEqual(self.build(root, root / "bad").returncode, 0)

    @unittest.skipIf(os.name == "nt", "POSIX locale selection is only available on Linux")
    def test_utf8_contract_survives_non_utf8_process_locale(self):
        description = "OS Skills for caf\u00e9 and \u73af\u5883"
        version = tomllib.loads((ROOT / "component.toml").read_text())["component"]["version"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_contract = (ROOT / "component.toml").read_text(encoding="utf-8")
            source_contract = re.sub(
                r'^description = ".*"$',
                f'description = "{description}"',
                source_contract,
                count=1,
                flags=re.M,
            )
            (root / "component.toml").write_text(source_contract, encoding="utf-8")
            skill = root / "ai/qwenpaw-usage"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("# Fixture\n", encoding="utf-8")
            (root / "packaging").mkdir()
            (root / "packaging/released-skills.txt").write_text("ai/qwenpaw-usage\n")
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(
                ["git", "-C", str(root), "add", "component.toml", "packaging", "ai"], check=True
            )

            environment = dict(os.environ, LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0")
            result = subprocess.run(
                [
                    "python3",
                    str(PACKAGE),
                    "--source-dir", str(root),
                    "--output-dir", str(root / "artifacts"),
                    "--version", version,
                    "--target-arch", "x86_64",
                    "--epoch", "1234567890",
                ],
                env=environment, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            archive = root / "artifacts" / f"os-skills-{version}-linux-x86_64.tar.gz"
            with tarfile.open(archive) as package:
                contract = package.extractfile("./.anolisa/component.toml").read()
            self.assertEqual(tomllib.loads(contract.decode("utf-8"))["component"]["description"], description)

    def test_rebuild_preserves_hard_linked_snapshot(self):
        """A rebuild must not rewrite companion files through shared inodes (#13930)."""
        version = tomllib.loads((ROOT / "component.toml").read_text())["component"]["version"]
        archive_name = f"os-skills-{version}-linux-x86_64.tar.gz"
        companions = (
            archive_name,
            f"{archive_name}.sha256",
            f"{archive_name}.cdx.json",
            f"{archive_name}.cdx.json.sha256",
        )
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            current = out / "current"
            retained = out / "retained"
            self.assertEqual(self.build(ROOT, current).returncode, 0)
            # Mirrors `cp -al current retained`: shared file inodes, separate directory.
            retained.mkdir()
            for name in companions:
                try:
                    os.link(current / name, retained / name)
                except OSError as error:
                    self.skipTest(f"hard links unavailable: {error}")
            before = {name: (retained / name).read_bytes() for name in companions}
            result = self.build(ROOT, current, epoch="1234567891")
            self.assertEqual(result.returncode, 0, result.stderr)
            after = {name: (retained / name).read_bytes() for name in companions}
            changed = [
                name
                for name in companions
                if hashlib.sha256(after[name]).hexdigest()
                != hashlib.sha256(before[name]).hexdigest()
            ]
            self.assertEqual(changed, [], "rebuild rewrote retained snapshot files")
            for name in companions:
                current_bytes = (current / name).read_bytes()
                self.assertNotEqual(
                    hashlib.sha256(current_bytes).hexdigest(),
                    hashlib.sha256(before[name]).hexdigest(),
                )
                self.assertFalse((current / name).samefile(retained / name))


if __name__ == "__main__":
    unittest.main()
