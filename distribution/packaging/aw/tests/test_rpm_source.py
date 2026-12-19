"""Verify AW RPM source staging, candidate spec isolation and Provider bijection."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import Cancellation, digest
import release_version as relver
import rpm_source
import sdk_candidate

REPO_ROOT = Path(__file__).resolve().parents[4]
SPEC_TEMPLATE = REPO_ROOT / "src/aw/packaging/rpm/aw.spec.in"
RPM_BUILD_SCRIPT = REPO_ROOT / "scripts/rpm-build.sh"

FAKE_CARGO = """#!/usr/bin/env python3
import os, pathlib, sys

log_path = os.environ.get("FAKE_CARGO_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(" ".join(sys.argv[1:]) + "\\n")

args = sys.argv[1:]
if args and args[0].startswith("+"):
    if os.environ.get("FAKE_NO_RUSTUP") == "1":
        sys.stderr.write("error: no such command: " + args[0] + "\\n")
        sys.exit(101)
    args = args[1:]

if args == ["--version"]:
    print("cargo 1.97.1")
    sys.exit(0)

assert args[0] == "vendor", f"unexpected cargo subcommand: {args}"
dest = pathlib.Path(args[-1]).resolve()
(dest / "fixture-crate-0.1.0").mkdir(parents=True, exist_ok=True)
(dest / "fixture-crate-0.1.0/Cargo.toml").write_text('[package]\\nname = "fixture"\\n')
print('[source.crates-io]')
print('replace-with = "vendored-sources"')
print()
print('[source.vendored-sources]')
print(f'directory = "{dest}"')
"""


def spec_with_third_provider(
    base_text: str,
    *,
    include_macro: bool = True,
    include_package: bool = True,
    include_files: bool = True,
    macro_role: str = "next-guard",
) -> str:
    text = base_text
    if include_macro:
        text = text.replace(
            "agent-sec-core:sec-core tokenless:tokenless",
            f"agent-sec-core:sec-core tokenless:tokenless next-guard:{macro_role}",
        )
    if include_package:
        text += (
            "\n%package -n %{name}-provider-next-guard\nSummary: Next guard\n"
            "\n%description -n %{name}-provider-next-guard\nNext guard.\n"
        )
    if include_files:
        text += "\n%files -n %{name}-provider-next-guard\n"
    return text


class RpmSourceFixture(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="aw-rpm-source-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.sources = self.root / "SOURCES"
        self.specs = self.root / "SPECS"
        self.tools = self.root / "tools"
        self.tools.mkdir()
        self.cargo_log = self.root / "cargo.log"

        self.cargo_bin = self.tools / "cargo"
        self.cargo_bin.write_text(FAKE_CARGO, encoding="utf-8")
        self.cargo_bin.chmod(0o755)

        self._populate_repo(version="0.2.4")
        self._git("init", "--quiet", "--initial-branch=main")
        self._git("config", "user.name", "AW Packaging Fixture")
        self._git("config", "user.email", "fixture@example.invalid")
        self._commit_all("initial fixture", timestamp="1765152000")

    def _git(self, *args: str, env: dict[str, str] | None = None) -> str:
        merged_env = os.environ.copy()
        if env:
            merged_env.update(env)
        return subprocess.check_output(
            ["git", *args],
            cwd=self.repo,
            env=merged_env,
            text=True,
            stderr=subprocess.PIPE,
            timeout=20,
        ).strip()

    def _commit_all(self, message: str, timestamp: str = "1765152000") -> str:
        env = {
            "GIT_AUTHOR_DATE": f"{timestamp} +0000",
            "GIT_COMMITTER_DATE": f"{timestamp} +0000",
        }
        self._git("add", "-A")
        self._git("commit", "-qm", message, env=env)
        return self._git("rev-parse", "HEAD")

    def _write(self, relpath: str, content: str, mode: int = 0o644) -> Path:
        path = self.repo / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        path.chmod(mode)
        return path

    def _populate_repo(self, version: str, *, include_spec: bool = True) -> None:
        self._write("LICENSE", "Apache-2.0 fixture\n")
        self._write("NOTICE", "ANOLISA AW notice fixture\n")
        toolchain = '[toolchain]\nchannel = "1.97.1"\n'
        self._write("src/aw/rust-toolchain.toml", toolchain)
        self._write(
            "src/aw/Cargo.toml",
            '[workspace]\nmembers = ["crates/aw-cli"]\nresolver = "2"\n',
        )
        self._write(
            "src/aw/crates/aw-cli/Cargo.toml",
            f'[package]\nname = "aw-cli"\nversion = "{version}"\nedition = "2021"\n',
        )
        self._write("src/aw/CHANGELOG.md", "# Changelog\n")
        self._write("src/aw/CHANGELOG_zh.md", "# 更新日志\n")
        if include_spec:
            self._write(
                "src/aw/packaging/rpm/aw.spec.in",
                SPEC_TEMPLATE.read_text(encoding="utf-8"),
            )
        for directory, pkg_name in (
            ("agent-sec-core", "aw-provider-sec-core"),
            ("tokenless", "aw-provider-tokenless"),
        ):
            self._write(f"providers/{directory}/rust-toolchain.toml", toolchain)
            self._write(
                f"providers/{directory}/Cargo.toml",
                f'[package]\nname = "{pkg_name}"\nversion = "{version}"\nedition = "2021"\n',
            )
            self._write(f"providers/{directory}/examples/aw.yaml", "version: 1\n")
        for kind, component, directory in sdk_candidate.SDK_PACKAGES:
            if kind == "npm":
                self._write(
                    f"{directory}/package.json",
                    json.dumps({"name": f"@anolisa/aw-{component}", "version": version}),
                )
            else:
                self._write(
                    f"{directory}/pyproject.toml",
                    f'[project]\nname = "anolisa-aw-{component}"\nversion = "{version}"\n',
                )
        self._write(
            "distribution/packaging/aw/release_version.py",
            (REPO_ROOT / "distribution/packaging/aw/release_version.py").read_text(
                encoding="utf-8"
            ),
        )

    @staticmethod
    def _fake_sdk_builder(count: int = 4) -> rpm_source.SdkBuilder:
        def builder(
            _repo: Path, commit: str, output: Path, _python: str, cancel: Cancellation
        ) -> dict:
            output.mkdir(parents=True, exist_ok=True)
            artifacts = []
            for idx in range(count):
                ext = "tgz" if idx % 2 == 0 else "whl"
                kind = "npm" if ext == "tgz" else "wheel"
                filename = f"aw-sdk-fixture-{idx}.{ext}"
                target = output / filename
                target.write_bytes(f"payload-{commit}-{idx}".encode("utf-8"))
                artifacts.append(
                    {
                        "kind": kind,
                        "component": f"comp-{idx}",
                        "file": filename,
                        "sha256": digest(target, cancel),
                        "files": idx + 1,
                    }
                )
            receipt = {
                "schema": "aw-sdk-candidate/v-extensible",
                "commit": commit,
                "artifacts": artifacts,
                "tools": {"python": "Python 3.12"},
                "acceptance": "package-build-only",
            }
            (output / "sdk-candidate.json").write_text(
                json.dumps(receipt, indent=2) + "\n", encoding="utf-8"
            )
            return receipt

        return builder


class RpmSourceStagingTests(RpmSourceFixture):
    def test_busy_spec_directory_leaves_all_outputs_untouched(self) -> None:
        self.sources.mkdir()
        self.specs.mkdir()
        spec = self.specs / "aw.spec"
        outputs = [
            self.sources / "aw-0.2.4.tar.gz",
            self.sources / "aw-0.2.4-vendor.tar.gz",
            self.sources / "SHA256SUMS",
            spec,
        ]
        for path in outputs:
            path.write_bytes(path.name.encode())

        # Never let a regression block the suite on the lock we hold.
        flock = fcntl.flock

        def try_lock(fd: int, flags: int) -> None:
            self.assertTrue(flags & fcntl.LOCK_NB, "publication must not wait for a lock")
            flock(fd, flags)

        held = os.open(self.specs, os.O_RDONLY | os.O_DIRECTORY)
        try:
            flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(fcntl, "flock", side_effect=try_lock):
                with self.assertRaisesRegex(RuntimeError, "busy.*SPECS"):
                    rpm_source.stage_rpm_inputs(
                        self.repo, self.sources, spec_output=spec, overwrite=True,
                        write_checksums=True, cargo=str(self.cargo_bin),
                        sdk_builder=self._fake_sdk_builder(),
                    )

            # SPECS sorts after SOURCES. Release the first lock on early exit.
            probe = os.open(self.sources, os.O_RDONLY | os.O_DIRECTORY)
            try:
                flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe)
            self.assertCountEqual(self.sources.iterdir(), outputs[:3])
            self.assertEqual(list(self.specs.iterdir()), [spec])
            for path in outputs:
                self.assertEqual(path.read_bytes(), path.name.encode())
        finally:
            os.close(held)

    def test_existing_vendor_archive_leaves_source_unpublished(self) -> None:
        self.sources.mkdir()
        vendor = self.sources / "aw-0.2.4-vendor.tar.gz"
        vendor.write_bytes(b"existing vendor archive")

        with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
            rpm_source.stage_rpm_inputs(
                self.repo, self.sources, cargo=str(self.cargo_bin),
                sdk_builder=self._fake_sdk_builder(),
            )

        self.assertEqual(list(self.sources.iterdir()), [vendor])
        self.assertEqual(vendor.read_bytes(), b"existing vendor archive")

    def test_inaccessible_spec_directory_does_not_block_source_rollback(self) -> None:
        self.sources.mkdir()
        self.specs.mkdir()
        spec = self.specs / "aw.spec"
        targets = [self.sources / name for name in ("source", "vendor", "SHA256SUMS")] + [spec]
        outputs = []
        for target in targets:
            target.write_bytes(b"previous")
            candidate = self.root / target.name
            candidate.write_bytes(b"candidate")
            outputs.append((candidate, target, True))

        replace, exists = os.replace, Path.exists
        inaccessible = False

        def install(source: Path, target: Path) -> None:
            nonlocal inaccessible
            if target == spec:
                inaccessible = True
                raise PermissionError("cannot install spec")
            replace(source, target)

        def check(path: Path) -> bool:
            if inaccessible and path.is_relative_to(self.specs):
                raise PermissionError("cannot inspect spec directory")
            return exists(path)

        with mock.patch.object(os, "replace", install), mock.patch.object(Path, "exists", check):
            with self.assertRaisesRegex(PermissionError, "cannot install spec"):
                rpm_source.publish_outputs(outputs, Cancellation())
        for target in targets:
            self.assertEqual(target.read_bytes(), b"previous", target)
        self.assertCountEqual(self.sources.iterdir(), targets[:-1])

    def test_failed_replacement_preserves_previous_rpm_inputs(self) -> None:
        spec = self.specs / "aw.spec"
        options = {
            "spec_output": spec,
            "cargo": str(self.cargo_bin),
            "write_checksums": True,
            "sdk_builder": self._fake_sdk_builder(),
        }
        first = rpm_source.stage_rpm_inputs(self.repo, self.sources, **options)
        paths = (
            Path(first["source_archive"]),
            Path(first["vendor_archive"]),
            self.sources / "SHA256SUMS",
            spec,
        )

        def checksums() -> list[str]:
            return [digest(path, Cancellation()) for path in paths]

        original = checksums()
        self._write("src/aw/CHANGELOG.md", "# Next candidate\n")
        candidate = self._commit_all("update fixture", "1765180000")
        bad_template = self.root / "previously-rendered.spec"
        bad_template.write_bytes(spec.read_bytes())

        with self.subTest("invalid spec"):
            with self.assertRaisesRegex(ValueError, "missing @VERSION@"):
                rpm_source.stage_rpm_inputs(
                    self.repo, self.sources, candidate=candidate, overwrite=True,
                    spec_template=bad_template, **options,
                )
            self.assertEqual(checksums(), original)

        # Reestablish the baseline before injecting a late failure so both
        # subtests independently exercise the output set.
        rpm_source.stage_rpm_inputs(
            self.repo, self.sources, candidate=first["commit"], overwrite=True, **options
        )
        replace = os.replace

        def fail_spec_install(source, destination):
            if Path(destination) == spec:
                raise OSError("fixture spec installation error")
            return replace(source, destination)

        with self.subTest("late output failure"):
            with mock.patch.object(rpm_source.os, "replace", side_effect=fail_spec_install):
                with self.assertRaisesRegex(OSError, "fixture spec installation error"):
                    rpm_source.stage_rpm_inputs(
                        self.repo, self.sources, candidate=candidate, overwrite=True, **options
                    )
            self.assertEqual(checksums(), original)
            self.assertCountEqual(self.sources.iterdir(), paths[:3])
            self.assertEqual(list(self.specs.iterdir()), [spec])

        retry = rpm_source.stage_rpm_inputs(
            self.repo, self.sources, candidate=candidate, overwrite=True, **options
        )
        self.assertEqual(retry["commit"], candidate)
        self.assertNotEqual(checksums()[0], original[0])
        self.assertEqual(
            (self.sources / "SHA256SUMS").read_text(encoding="utf-8").splitlines(),
            [
                f"{retry['source_sha256']}  {paths[0].name}",
                f"{retry['vendor_sha256']}  {paths[1].name}",
            ],
        )

    def test_tagged_release_records_tag_and_is_bit_reproducible(self) -> None:
        head = self._git("rev-parse", "HEAD")
        self._git("tag", "-a", "aw/v0.2.4", "-m", "AW 0.2.4")

        out_a = self.root / "out-a"
        out_b = self.root / "out-b"
        spec_out = self.specs / "aw.spec"
        with mock.patch.dict(os.environ, {"FAKE_CARGO_LOG": str(self.cargo_log)}):
            report_a = rpm_source.stage_rpm_inputs(
                self.repo,
                out_a,
                require_tag=True,
                spec_output=spec_out,
                cargo=str(self.cargo_bin),
                write_checksums=True,
                sdk_builder=self._fake_sdk_builder(count=9),
            )
            report_b = rpm_source.stage_rpm_inputs(
                self.repo,
                out_b,
                require_tag=True,
                cargo=str(self.cargo_bin),
                sdk_builder=self._fake_sdk_builder(count=9),
            )

        self.assertEqual(report_a["commit"], head)
        self.assertEqual(report_a["tag"], "aw/v0.2.4")
        self.assertEqual(report_a["version"], "0.2.4")
        self.assertEqual(report_a["source_sha256"], report_b["source_sha256"])
        self.assertEqual(report_a["vendor_sha256"], report_b["vendor_sha256"])

        with tarfile.open(out_a / "aw-0.2.4.tar.gz", "r:gz") as archive:
            names = {member.name for member in archive.getmembers()}
            self.assertIn("aw-0.2.4/LICENSE", names)
            self.assertIn("aw-0.2.4/NOTICE", names)
            self.assertIn("aw-0.2.4/source.json", names)
            self.assertIn("aw-0.2.4/sdk/sdk-candidate.json", names)
            self.assertFalse(any(name.startswith("aw-0.2.4/vendor") for name in names))
            self.assertFalse(any(name.startswith("aw-0.2.4/.cargo") for name in names))
            source_json = json.load(archive.extractfile("aw-0.2.4/source.json"))
            sdk_receipt = json.load(
                archive.extractfile("aw-0.2.4/sdk/sdk-candidate.json")
            )

        self.assertEqual(source_json["tag"], "aw/v0.2.4")
        self.assertEqual(sdk_receipt["tag"], "aw/v0.2.4")
        self.assertEqual(len(sdk_receipt["artifacts"]), 9)

        with tarfile.open(out_a / "aw-0.2.4-vendor.tar.gz", "r:gz") as vendor_arc:
            config = vendor_arc.extractfile(".cargo/config.toml").read().decode("utf-8")
            self.assertIn('directory = "vendor"', config)
            self.assertIn("[net]\noffline = true", config)
            self.assertNotIn(str(self.root), config)

        rendered = spec_out.read_text(encoding="utf-8")
        self.assertIn("Version:        0.2.4", rendered)
        self.assertNotIn("@VERSION@", rendered)

    def test_historical_candidate_ignores_newer_head_and_enforces_provider_bijection(self) -> None:
        v024_sha = self._git("rev-parse", "HEAD")
        self._git("tag", "-a", "aw/v0.2.4", "-m", "AW 0.2.4")

        # Advance HEAD to 0.3.0 and admit a third bundled Provider across all 3 points.
        self._populate_repo(version="0.3.0")
        self._write(
            "providers/next-guard/rust-toolchain.toml",
            '[toolchain]\nchannel = "1.97.1"\n',
        )
        self._write(
            "providers/next-guard/Cargo.toml",
            '[package]\nname = "aw-provider-next-guard"\nversion = "0.3.0"\nedition = "2021"\n',
        )
        self._write(
            "distribution/packaging/aw/release_version.py",
            (self.repo / "distribution/packaging/aw/release_version.py")
            .read_text(encoding="utf-8")
            .replace(
                '"providers/tokenless",',
                '"providers/tokenless",\n    "providers/next-guard",',
            ),
        )
        base_spec = SPEC_TEMPLATE.read_text(encoding="utf-8")
        self._write(
            "src/aw/packaging/rpm/aw.spec.in",
            spec_with_third_provider(base_spec),
        )
        v030_sha = self._commit_all("advance HEAD to 0.3.0 with third provider", "1765200000")

        # Both 0.2.4 (historical candidate) and 0.3.0 (HEAD) stage cleanly from their own specs.
        spec_024 = self.specs / "aw-024.spec"
        report_024 = rpm_source.stage_rpm_inputs(
            self.repo,
            self.sources,
            candidate=v024_sha,
            spec_output=spec_024,
            cargo=str(self.cargo_bin),
            sdk_builder=self._fake_sdk_builder(count=8),
        )
        self.assertEqual(report_024["version"], "0.2.4")
        self.assertEqual(report_024["tag"], "aw/v0.2.4")
        self.assertEqual(
            report_024["components"],
            ["src/aw", "providers/agent-sec-core", "providers/tokenless"],
        )
        self.assertNotIn("provider-next-guard", spec_024.read_text(encoding="utf-8"))

        report_030 = rpm_source.stage_rpm_inputs(
            self.repo,
            self.root / "sources-030",
            spec_dir=self.specs,
            cargo=str(self.cargo_bin),
            sdk_builder=self._fake_sdk_builder(count=8),
        )
        self.assertEqual(report_030["version"], "0.3.0")
        self.assertIn("providers/next-guard", report_030["components"])

        self.assertEqual(
            sdk_candidate.expected_rpm_packages(self.repo, v024_sha, Cancellation()),
            {"aw", "aw-provider-sec-core", "aw-provider-tokenless"},
        )
        self.assertEqual(
            sdk_candidate.expected_rpm_packages(self.repo, v030_sha, Cancellation()),
            {"aw", "aw-provider-next-guard", "aw-provider-sec-core", "aw-provider-tokenless"},
        )

        # Drift between BUNDLED_PROVIDER_DIRS, aw_bundled_providers, %package, and %files must fail.
        for bad_name, bad_spec, err_pattern in (
            (
                "missing-macro",
                spec_with_third_provider(base_spec, include_macro=False),
                "aw_bundled_providers .* does not match staged Provider workspaces",
            ),
            (
                "wrong-role",
                spec_with_third_provider(base_spec, macro_role="wrong-role"),
                "aw_bundled_providers .* does not match staged Provider workspaces",
            ),
            (
                "missing-files",
                spec_with_third_provider(base_spec, include_files=False),
                r"%files sections .* do not match %package declarations",
            ),
        ):
            with self.subTest(drift=bad_name):
                bad_tpl = self.root / f"{bad_name}.spec.in"
                bad_tpl.write_text(bad_spec, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, err_pattern):
                    rpm_source.stage_rpm_inputs(
                        self.repo,
                        self.root / f"out-{bad_name}",
                        candidate=v030_sha,
                        spec_template=bad_tpl,
                        spec_output=self.specs / f"{bad_name}.spec",
                        cargo=str(self.cargo_bin),
                        sdk_builder=self._fake_sdk_builder(count=1),
                    )

    def test_candidate_missing_spec_rejects_head_fallback_and_head_missing_spec_uses_candidate(
        self,
    ) -> None:
        cand_with_spec = self._git("rev-parse", "HEAD")

        # Remove spec on a new commit -> candidate lacks spec.
        (self.repo / "src/aw/packaging/rpm/aw.spec.in").unlink()
        cand_without_spec = self._commit_all("remove spec in candidate", "1765160000")

        # Restore a 4-package spec in HEAD so silent fallback would contaminate cand_without_spec.
        self._write(
            "src/aw/packaging/rpm/aw.spec.in",
            spec_with_third_provider(SPEC_TEMPLATE.read_text(encoding="utf-8")),
        )
        self._commit_all("restore different spec in HEAD", "1765170000")

        with self.assertRaisesRegex(ValueError, "pass --spec-template explicitly"):
            rpm_source.stage_rpm_inputs(
                self.repo,
                self.root / "no-fallback",
                candidate=cand_without_spec,
                spec_dir=self.specs,
                cargo=str(self.cargo_bin),
                sdk_builder=self._fake_sdk_builder(count=2),
            )

        # Explicit matching --spec-template succeeds for pre-spec historical candidates.
        report_explicit = rpm_source.stage_rpm_inputs(
            self.repo,
            self.root / "explicit-tpl",
            candidate=cand_without_spec,
            spec_template=SPEC_TEMPLATE,
            spec_dir=self.specs,
            cargo=str(self.cargo_bin),
            sdk_builder=self._fake_sdk_builder(count=2),
        )
        self.assertEqual(report_explicit["spec_file"], str(self.specs / "aw.spec"))

        # Delete spec from HEAD completely; building cand_with_spec must still succeed.
        (self.repo / "src/aw/packaging/rpm/aw.spec.in").unlink()
        self._commit_all("HEAD has no spec", "1765180000")
        self.assertFalse((self.repo / "src/aw/packaging/rpm/aw.spec.in").exists())

        out_specs = self.root / "head-no-spec-out"
        report_cand = rpm_source.stage_rpm_inputs(
            self.repo,
            self.root / "head-no-spec-sources",
            candidate=cand_with_spec,
            spec_dir=out_specs,
            cargo=str(self.cargo_bin),
            sdk_builder=self._fake_sdk_builder(count=2),
        )
        self.assertEqual(report_cand["package_name"], "aw")
        self.assertEqual(report_cand["spec_file"], str(out_specs / "aw.spec"))
        self.assertTrue((out_specs / "aw.spec").is_file())

    def test_unbundled_or_virtual_provider_does_not_couple_versions_or_spec(self) -> None:
        self._write(
            "providers/community-virtual/Cargo.toml",
            '[workspace]\nmembers = ["crates/helper"]\nresolver = "2"\n',
        )
        self._write(
            "providers/independent/rust-toolchain.toml",
            '[toolchain]\nchannel = "1.97.1"\n',
        )
        self._write(
            "providers/independent/Cargo.toml",
            '[package]\nname = "aw-provider-independent"\nversion = "9.9.9"\nedition = "2021"\n',
        )
        self._commit_all("add unbundled providers")

        if sys.version_info >= (3, 11):
            self.assertEqual(relver.release_version(self.repo), "0.2.4")

        with mock.patch.dict(
            os.environ, {"FAKE_CARGO_LOG": str(self.cargo_log), "FAKE_NO_RUSTUP": "1"}
        ):
            report = rpm_source.stage_rpm_inputs(
                self.repo,
                self.sources,
                spec_output=self.specs / "aw.spec",
                cargo=str(self.cargo_bin),
                sdk_builder=self._fake_sdk_builder(count=2),
            )
        self.assertEqual(
            report["components"],
            ["src/aw", "providers/agent-sec-core", "providers/tokenless"],
        )
        cargo_calls = self.cargo_log.read_text(encoding="utf-8")
        self.assertNotIn("independent", cargo_calls)
        self.assertNotIn("+1.97.1 vendor", cargo_calls)

        with self.assertRaisesRegex(ValueError, "no matching %package in RPM spec"):
            rpm_source.stage_rpm_inputs(
                self.repo,
                self.root / "bad-out",
                version="0.2.4",
                components=(
                    "src/aw",
                    "providers/agent-sec-core",
                    "providers/tokenless",
                    "providers/independent",
                ),
                spec_template=SPEC_TEMPLATE,
                spec_output=self.specs / "bad.spec",
                cargo=str(self.cargo_bin),
                sdk_builder=self._fake_sdk_builder(count=2),
            )

    def test_tilde_versions_dirty_tree_and_toolchain_drift(self) -> None:
        for bad in ("0.2.4-rc.1", "0.2.4-nightly.1", "0.2.4~"):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as ctx:
                rpm_source.validate_rpm_version(bad)
            if "-" in bad:
                self.assertIn("use '~'", str(ctx.exception))

        report = rpm_source.stage_rpm_inputs(
            self.repo,
            self.sources,
            version="0.2.4~nightly.20261209.1",
            cargo=str(self.cargo_bin),
            sdk_builder=self._fake_sdk_builder(count=3),
        )
        self.assertIsNone(report["tag"])
        self.assertEqual(report["version"], "0.2.4~nightly.20261209.1")

        self._write("scripts/rpmbuild/SOURCES/other.tar.gz", "unrelated")
        rpm_source.stage_rpm_inputs(
            self.repo,
            self.sources,
            overwrite=True,
            cargo=str(self.cargo_bin),
            sdk_builder=self._fake_sdk_builder(count=2),
        )
        self._write("src/aw/CHANGELOG.md", "# Uncommitted edit\n")
        with self.assertRaisesRegex(ValueError, "uncommitted changes in AW packaging"):
            rpm_source.stage_rpm_inputs(
                self.repo,
                self.sources,
                overwrite=True,
                cargo=str(self.cargo_bin),
                sdk_builder=self._fake_sdk_builder(count=2),
            )
        self._git("checkout", "--", "src/aw/CHANGELOG.md")

        self._write(
            "providers/tokenless/rust-toolchain.toml",
            '[toolchain]\nchannel = "1.93.1"\n',
        )
        self._commit_all("drift toolchain")
        with self.assertRaisesRegex(ValueError, "rust-toolchain.toml mismatch"):
            rpm_source.stage_rpm_inputs(
                self.repo,
                self.sources,
                overwrite=True,
                cargo=str(self.cargo_bin),
                sdk_builder=self._fake_sdk_builder(count=1),
            )


if __name__ == "__main__":
    unittest.main()
