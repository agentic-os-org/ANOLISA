# SPDX-License-Identifier: Apache-2.0
"""Payload reads must not follow a path swapped to a symlink after validation."""

import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packaging/raw/package.py"


def load_package_module():
    spec = importlib.util.spec_from_file_location("raw_package_under_test", PACKAGE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(
    os.name == "posix" and shutil.which("bash") and hasattr(os, "O_NOFOLLOW"),
    "POSIX O_NOFOLLOW support is required",
)
class RawPackagingPayloadReadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_package_module()

    def test_regular_payload_is_read_through_no_follow_dir_fd_walk(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "source"
            payload = root / "ai/example/SKILL.md"
            payload.parent.mkdir(parents=True)
            payload.write_bytes(b"regular payload\n")
            original_open = os.open
            calls = []

            def tracking_open(path, flags, *args, **kwargs):
                calls.append((path, flags, kwargs.get("dir_fd")))
                return original_open(path, flags, *args, **kwargs)

            with mock.patch("os.open", side_effect=tracking_open):
                data = self.module._read_payload_file(
                    os.fsencode(root), b"ai/example/SKILL.md", "ai/example/SKILL.md"
                )

            self.assertEqual(data, b"regular payload\n")
            self.assertEqual(
                [os.fspath(call[0]) for call in calls],
                [os.fsencode(root), b"ai", b"example", b"SKILL.md"],
            )
            self.assertIsNone(calls[0][2])
            for _, flags, _ in calls:
                self.assertTrue(flags & os.O_NOFOLLOW)
                self.assertTrue(flags & os.O_CLOEXEC)
            for _, flags, dir_fd in calls[:3]:
                self.assertTrue(flags & os.O_DIRECTORY)
                if dir_fd is not None:
                    self.assertIsInstance(dir_fd, int)
            self.assertIsInstance(calls[1][2], int)
            self.assertIsInstance(calls[2][2], int)
            self.assertFalse(calls[-1][1] & os.O_DIRECTORY)
            self.assertIsInstance(calls[-1][2], int)

    def test_symbolic_link_replacement_before_open_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source_root = Path(directory) / "source"
            payload = source_root / "ai/example/references/notes.txt"
            payload.parent.mkdir(parents=True)
            payload.write_bytes(b"safe tracked payload\n")
            secret = Path(directory) / "outside-secret.txt"
            secret.write_bytes(b"must not be packaged\n")
            original_open = os.open
            swapped = False

            def swapping_open(path, flags, *args, **kwargs):
                nonlocal swapped
                if path == b"notes.txt" and kwargs.get("dir_fd") is not None and not swapped:
                    swapped = True
                    payload.unlink()
                    payload.symlink_to(secret)
                return original_open(path, flags, *args, **kwargs)

            with mock.patch("os.open", side_effect=swapping_open):
                with self.assertRaisesRegex(ValueError, "skill payload must be a regular file"):
                    self.module._read_payload_file(
                        os.fsencode(source_root),
                        b"ai/example/references/notes.txt",
                        "ai/example/references/notes.txt",
                    )
            self.assertTrue(swapped)

    def test_parent_directory_replacement_before_open_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_root = root / "source"
            example = source_root / "ai/example"
            example.mkdir(parents=True)
            (example / "SKILL.md").write_bytes(b"safe tracked payload\n")
            outside = root / "outside"
            outside.mkdir()
            (outside / "SKILL.md").write_bytes(b"must not be packaged\n")
            original_open = os.open
            swapped = False

            def swapping_open(path, flags, *args, **kwargs):
                nonlocal swapped
                if path == b"example" and kwargs.get("dir_fd") is not None and not swapped:
                    swapped = True
                    example.rename(example.parent / "original-example")
                    example.symlink_to(outside, target_is_directory=True)
                return original_open(path, flags, *args, **kwargs)

            with mock.patch("os.open", side_effect=swapping_open):
                with self.assertRaisesRegex(ValueError, "skill payload must be a regular file"):
                    self.module._read_payload_file(
                        os.fsencode(source_root), b"ai/example/SKILL.md", "ai/example/SKILL.md"
                    )
            self.assertTrue(swapped)

    def test_existing_symlink_directory_and_fifo_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_root = root / "source"
            source_root.mkdir()
            target = root / "target.txt"
            target.write_text("outside", encoding="utf-8")
            link = source_root / "ai/link.txt"
            link.parent.mkdir()
            link.symlink_to(target)
            folder = source_root / "ai/folder"
            folder.mkdir()
            outside_dir = root / "outside-dir"
            outside_dir.mkdir()
            (outside_dir / "SKILL.md").write_text("outside", encoding="utf-8")
            linked_parent = source_root / "ai/linked-parent"
            linked_parent.symlink_to(outside_dir, target_is_directory=True)
            cases = [
                (b"ai/link.txt", "ai/link.txt"),
                (b"ai/folder", "ai/folder"),
                (b"ai/linked-parent/SKILL.md", "ai/linked-parent/SKILL.md"),
            ]
            if hasattr(os, "mkfifo"):
                fifo = source_root / "ai/pipe"
                os.mkfifo(fifo)
                cases.append((b"ai/pipe", "ai/pipe"))
            for relative_path, display_path in cases:
                with self.subTest(display_path=display_path):
                    with self.assertRaisesRegex(
                        ValueError, "skill payload must be a regular file"
                    ):
                        self.module._read_payload_file(
                            os.fsencode(source_root), relative_path, display_path
                        )

    def test_package_rejects_parent_directory_swap_after_validation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            example = source / "ai/example"
            example.mkdir(parents=True)
            contract = (ROOT / "component.toml").read_bytes()
            (source / "component.toml").write_bytes(contract)
            version = self.module.tomllib.loads(contract.decode("utf-8"))["component"]["version"]
            (source / "packaging").mkdir()
            (source / "packaging/released-skills.txt").write_text(
                "ai/example\n", encoding="utf-8"
            )
            (example / "SKILL.md").write_bytes(b"safe tracked payload\n")
            subprocess.run(["git", "init", "-q", str(source)], check=True)
            subprocess.run(
                ["git", "-C", str(source), "add", "component.toml", "packaging", "ai"],
                check=True,
            )
            outside = root / "outside"
            outside.mkdir()
            (outside / "SKILL.md").write_bytes(b"outside payload must not be packaged\n")
            output = root / "artifacts"
            original_check_payload = self.module.check_payload
            swapped = False

            def check_then_swap(source_arg, released):
                nonlocal swapped
                result = original_check_payload(source_arg, released)
                example.rename(example.parent / "original-example")
                example.symlink_to(outside, target_is_directory=True)
                swapped = True
                return result

            with mock.patch.object(
                self.module, "check_payload", side_effect=check_then_swap
            ):
                with self.assertRaisesRegex(
                    ValueError,
                    "skill payload must be a regular file: ai/example/SKILL.md",
                ):
                    self.module.package(
                        source, output, version, "x86_64", 1234567890
                    )
            self.assertTrue(swapped)
            self.assertEqual(list(output.glob("*.tar.gz")), [])


if __name__ == "__main__":
    unittest.main()
