"""CLI and archive coverage for raw adapter table rewriting."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packaging/raw/package.py"
VERSION = "1.2.3"
HEADER = """manifest_version = 2
anolisa_min_version = "0.1.15"

[component]
name = "os-skills"
version = "1.2.3"

[install]
modes = ["system"]

"""


def adapter(framework: str, *skills: str, comment: str = "") -> str:
    parent = f"""[[adapters]]{comment}
framework = "{framework}"
name = "bundle-{framework}"
display_name = "Skills for {framework}"
adapter_type = "skill_bundle"
trust = "first-party"
dest = "{{datadir}}/skills"
detect = {{ binary = "{framework}-cli" }}

"""
    return parent + "".join(
        f"""[[adapters.{framework}.skills]]
name = "{name}"
source = "{{datadir}}/skills/{name}/"

"""
        for name in skills
    )


OPENCLAW = adapter("openclaw", "alpha", "trial", "beta", comment=" # openclaw bundle")
HERMES = adapter("hermes", "beta", comment=" # hermes bundle")


class RawAdapterFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.output = self.root / "out"
        catalog = self.source / "packaging/released-skills.txt"
        catalog.parent.mkdir(parents=True)
        catalog.write_text("ai/alpha\nai/beta\n", encoding="utf-8")
        for name in ("alpha", "beta"):
            path = self.source / "ai" / name / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(name + "\n", encoding="utf-8")
        self.manifest = self.source / "component.toml"
        self.write_tables(OPENCLAW + HERMES)
        subprocess.run(["git", "init", "-q", str(self.source)], check=True)
        subprocess.run(
            ["git", "-C", str(self.source), "add", "component.toml", "packaging", "ai"],
            check=True,
        )

    def write_tables(self, tables: str) -> None:
        self.manifest.write_text(HEADER + tables, encoding="utf-8")

    def run_cli(self, *extra: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                "-B",
                str(PACKAGE),
                "--source-dir",
                str(self.source),
                "--output-dir",
                str(self.output),
                "--version",
                VERSION,
                "--target-arch",
                "x86_64",
                "--epoch",
                "0",
                *extra,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )

    def archive_contract(self, archive: Path) -> tuple[str, dict]:
        with tarfile.open(archive) as tar:
            raw = tar.extractfile("./.anolisa/component.toml").read().decode("utf-8")
        return raw, tomllib.loads(raw)

    def test_cli_builds_both_adapter_orders_with_expected_layout(self) -> None:
        for first, second, order in (
            (OPENCLAW, HERMES, ["openclaw", "hermes"]),
            (HERMES, OPENCLAW, ["hermes", "openclaw"]),
        ):
            with self.subTest(order=order):
                self.write_tables(first + second)
                output = self.root / ("out-" + order[0])
                result = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(PACKAGE),
                        "--source-dir",
                        str(self.source),
                        "--output-dir",
                        str(output),
                        "--version",
                        VERSION,
                        "--target-arch",
                        "x86_64",
                        "--epoch",
                        "0",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                archive = output / f"os-skills-{VERSION}-linux-x86_64.tar.gz"
                _, contract = self.archive_contract(archive)
                adapters = contract["adapters"]
                self.assertEqual([entry["framework"] for entry in adapters], order)
                for entry in adapters:
                    framework = entry["framework"]
                    self.assertEqual(entry["source"], ".anolisa")
                    self.assertEqual(
                        entry["dest"], f"{{datadir}}/adapters/os-skills/{framework}"
                    )
                    names = [skill["name"] for skill in entry[framework]["skills"]]
                    self.assertNotIn("trial", names)
                sbom = json.loads(
                    archive.with_name(f"{archive.name}.cdx.json").read_text(encoding="utf-8")
                )
                self.assertEqual(
                    sbom["metadata"]["component"]["hashes"][0]["content"],
                    hashlib.sha256(archive.read_bytes()).hexdigest(),
                )

    def test_cli_preserves_adapter_comments_and_field_order(self) -> None:
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        archive = self.output / f"os-skills-{VERSION}-linux-x86_64.tar.gz"
        raw, _ = self.archive_contract(archive)
        self.assertIn("[[adapters]] # openclaw bundle", raw)
        self.assertIn("[[adapters]] # hermes bundle", raw)
        openclaw = raw[raw.index("[[adapters]] # openclaw bundle") : raw.index("[[adapters]] # hermes bundle")]
        self.assertLess(openclaw.index("trust ="), openclaw.index('source = ".anolisa"'))
        self.assertLess(openclaw.index('source = ".anolisa"'), openclaw.index("dest ="))

    def test_cli_indented_dest_line_keeps_indentation(self) -> None:
        indented = OPENCLAW.replace('dest = "{datadir}/skills"', '  dest = "{datadir}/skills"')
        self.write_tables(indented + HERMES)
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        archive = self.output / f"os-skills-{VERSION}-linux-x86_64.tar.gz"
        raw, _ = self.archive_contract(archive)
        self.assertIn('  source = ".anolisa"\n  dest = "{datadir}/adapters/os-skills/openclaw"', raw)

    def test_cli_rejects_missing_or_duplicate_adapter_tables(self) -> None:
        for tables in ("", HERMES, OPENCLAW + adapter("openclaw")):
            with self.subTest(tables=tables[:40]):
                self.write_tables(tables)
                result = self.run_cli()
                self.assertEqual(result.returncode, 1)
                self.assertIn("raw adapter layout requires one table per framework", result.stderr)
                self.assertFalse(self.output.exists())

    def test_cli_rejects_unknown_framework_and_mismatched_skill_table(self) -> None:
        self.write_tables(adapter("unknown") + OPENCLAW)
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("unsupported OS Skills adapter framework", result.stderr)
        self.write_tables(HERMES.replace("hermes.skills", "openclaw.skills") + OPENCLAW)
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("invalid OS Skills adapter entry", result.stderr)

    def test_cli_rejects_changed_trust_or_dest(self) -> None:
        for broken in (
            HERMES.replace("first-party", "third-party"),
            HERMES.replace('dest = "{datadir}/skills"', 'dest = "{datadir}/other"'),
        ):
            with self.subTest(broken=broken[:60]):
                self.write_tables(broken + OPENCLAW)
                result = self.run_cli()
                self.assertEqual(result.returncode, 1)
                self.assertIn("raw contract source has changed", result.stderr)

    def test_cli_rejects_duplicate_adapter_field(self) -> None:
        duplicate = HERMES.replace(
            'dest = "{datadir}/skills"',
            'dest = "{datadir}/skills"\ndest = "{datadir}/skills"',
        )
        self.write_tables(duplicate + OPENCLAW)
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("duplicate OS Skills adapter field: dest", result.stderr)

    def test_cli_rejects_unsupported_adapter_field(self) -> None:
        extra = HERMES.replace(
            'dest = "{datadir}/skills"', 'dest = "{datadir}/skills"\nbogus = "x"'
        )
        self.write_tables(extra + OPENCLAW)
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("unsupported field in OS Skills adapter table", result.stderr)

    def test_cli_rejects_invalid_skill_entry_source(self) -> None:
        broken = HERMES.replace(
            'source = "{datadir}/skills/beta/"', 'source = "{datadir}/skills/other/"'
        )
        self.write_tables(broken + OPENCLAW)
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("invalid OS Skills adapter entry", result.stderr)

    def test_cli_failure_does_not_call_git_or_create_output(self) -> None:
        marker = self.root / "git-called"
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        fake_git = fake_bin / "git"
        fake_git.write_text(
            "#!/bin/sh\nprintf called > " + str(marker) + "\nexit 1\n", encoding="utf-8"
        )
        fake_git.chmod(0o755)
        env = dict(os.environ)
        env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
        self.write_tables(HERMES)
        result = self.run_cli(env=env)
        self.assertEqual(result.returncode, 1)
        self.assertIn("raw adapter layout requires one table per framework", result.stderr)
        self.assertFalse(marker.exists())
        self.assertFalse(self.output.exists())

    def test_cli_archive_checksums_are_deterministic(self) -> None:
        first = self.run_cli()
        self.assertEqual(first.returncode, 0, first.stderr)
        archive = self.output / f"os-skills-{VERSION}-linux-x86_64.tar.gz"
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        second = self.run_cli()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), digest)
        checksum = (self.output / f"{archive.name}.sha256").read_text(encoding="utf-8")
        self.assertEqual(checksum, f"{digest}  {archive.name}\n")

    def test_cli_rejects_unsupported_arch(self) -> None:
        result = self.run_cli("--target-arch", "riscv64")
        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid choice", result.stderr)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
