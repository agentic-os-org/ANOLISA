"""Verify publication and recovery of staged AW RPM inputs."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[0]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import Cancellation, digest
import rpm_source
from test_rpm_source import RpmSourceFixture


class RpmPublicationTests(RpmSourceFixture):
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
        targets = [
            self.sources / "aw-0.2.4.tar.gz",
            self.sources / "aw-0.2.4-vendor.tar.gz",
            self.sources / "SHA256SUMS",
            spec,
        ]
        for target in targets:
            target.write_bytes(b"previous")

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
                rpm_source.stage_rpm_inputs(
                    self.repo, self.sources, spec_output=spec, overwrite=True,
                    write_checksums=True, cargo=str(self.cargo_bin),
                    sdk_builder=self._fake_sdk_builder(),
                )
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


if __name__ == "__main__":
    unittest.main()
