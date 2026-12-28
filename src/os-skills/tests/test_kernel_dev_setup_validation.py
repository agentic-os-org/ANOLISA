#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check the exact bytes reported for physical kernel build directories."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Optional

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops" / "kernel-dev" / "scripts" / "setup.sh"
)
BASH = shutil.which("bash")
ERROR = b"Kernel build directory path must not contain newlines or control characters"
LABEL = b"Kernel build directory: "


@unittest.skipUnless(os.name == "posix" and BASH, "requires POSIX links and Bash")
class SetupPathValidation(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.link = self.root / "build"
        self.release = self.root / "os-release"
        self.release.write_text("ID=alinux\n")
        (self.bin / "dirname").symlink_to(shutil.which("dirname"))
        if shutil.which("readlink"):
            (self.bin / "readlink").symlink_to(shutil.which("readlink"))
        self.stub("uname", 'case "$1" in -m) echo x86_64;; -r) echo 6.6.1;; esac')
        self.stub("sudo", 'exec "$@"')
        self.stub("yum", "exit 0")
        self.stub("gcc", "echo 'gcc (GCC) 12.1'")
        self.stub("make", "echo 'GNU Make 4.3'")
        self.stub("kmod", "echo 'kmod version 30'")

    def stub(self, name: str, body: str) -> None:
        exe = self.bin / name
        if exe.is_symlink():
            exe.unlink()
        exe.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        exe.chmod(0o755)

    def tree(self, name: str) -> Path:
        directory = self.root / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "Makefile").touch()
        return directory

    def point_to(self, target: Path) -> None:
        if self.link.is_symlink():
            self.link.unlink()
        self.link.symlink_to(target)

    def setup_result(
        self, path: str = "build", cwd: Optional[Path] = None, **extra: str
    ) -> subprocess.CompletedProcess:
        env = {
            "PATH": str(self.bin),
            "HOME": str(self.root),
            "LC_ALL": "C",
            "OS_RELEASE_FILE": str(self.release),
            "KERNEL_BUILD_DIR": path,
        }
        env.update(extra)
        # Text mode folds CR into LF and cannot represent malformed UTF-8.
        return subprocess.run(
            [BASH, str(SCRIPT)], cwd=str(cwd or self.root), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=30,
        )

    def assert_rejected(self, proc: subprocess.CompletedProcess, hidden: bytes) -> None:
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(b"Step 5: Verification", proc.stdout)
        self.assertEqual(proc.stderr.count(ERROR), 1, proc.stderr)
        self.assertNotIn(hidden, proc.stdout + proc.stderr)
        self.assertNotIn(LABEL, proc.stdout)
        self.assertNotIn(b"Compiler:", proc.stdout)
        self.assertNotIn(b"Setup Complete!", proc.stdout)

    def assert_ready(self, proc: subprocess.CompletedProcess, target: Path) -> None:
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, b"")
        self.assertEqual(proc.stdout.count(LABEL), 1)
        self.assertIn(LABEL + os.fsencode(target) + b"\n", proc.stdout)
        self.assertIn(b"Setup Complete!", proc.stdout)

    def test_line_breaks_in_directory_names(self) -> None:
        for separator in ("\n", "\r", "\r\n"):
            with self.subTest(separator=separator):
                target = self.tree("headers" + separator + "next")
                self.point_to(target)
                self.assert_rejected(self.setup_result(), os.fsencode(target))

    def test_trailing_newlines_do_not_select_an_existing_namesake(self) -> None:
        clean = self.tree("headers")
        for suffix in ("\n", "\n\n"):
            with self.subTest(suffix=suffix):
                self.point_to(self.tree(clean.name + suffix))
                self.assert_rejected(self.setup_result(), os.fsencode(clean))

    def test_c0_and_delete_in_targets(self) -> None:
        for char in ("\x01", "\t", "\x1b", "\x1f", "\x7f"):
            with self.subTest(char=char):
                target = self.tree("linux" + char + "debug")
                self.point_to(target)
                self.assert_rejected(self.setup_result(), os.fsencode(target.name))

    def test_utf8_c1_range_in_targets(self) -> None:
        for char in ("\u0080", "\u009b", "\u009f"):
            with self.subTest(char=char):
                target = self.tree("tree-" + char)
                self.point_to(target)
                self.assert_rejected(self.setup_result(), os.fsencode(target.name))

    def test_non_utf8_resolver_output(self) -> None:
        # Some filesystems cannot store these names. Supply bytes at the resolver.
        self.point_to(self.tree("headers"))
        for raw in (b"\x9b", b"\xff", b"\xe2\x82", b"\xc0\xaf"):
            with self.subTest(raw=raw):
                octets = "".join("\\%03o" % byte for byte in raw)
                self.stub("readlink", "printf '/tree-" + octets + "'")
                self.assert_rejected(self.setup_result(), b"/tree-")

    def test_relative_directory_in_a_multiline_working_directory(self) -> None:
        for path in ("build", "./build/"):
            with self.subTest(path=path):
                target = self.tree("work\nspace/build")
                proc = self.setup_result(path, cwd=target.parent)
                self.assert_rejected(proc, os.fsencode(target.parent.name))

    def test_control_in_an_ancestor_of_a_regular_directory(self) -> None:
        for name in ("usr\nlocal", "usr\tlocal"):
            with self.subTest(name=name):
                target = self.tree(name + "/src/kernel")
                self.point_to(target.parent.parent)
                proc = self.setup_result("build/src/kernel")
                self.assert_rejected(proc, os.fsencode(name))

    def test_mixed_relative_and_absolute_link_chain(self) -> None:
        middle = self.root / "middle"
        target = self.tree("linux\nheaders")
        middle.symlink_to(target.name)
        for destination in (middle, Path(middle.name)):
            with self.subTest(destination=destination):
                self.point_to(destination)
                self.assert_rejected(self.setup_result(), os.fsencode(target))

    def test_alternate_spellings_of_a_link(self) -> None:
        target = self.tree("source\tdebug")
        self.point_to(target)
        for path in (str(self.link), "./build/", "build//."):
            with self.subTest(path=path):
                self.assert_rejected(self.setup_result(path), os.fsencode(target))

    def test_printable_multibyte_names_survive_byte_validation(self) -> None:
        for name in ("linux-\u00a0", "内核", "tree-\U0001f680"):
            with self.subTest(name=name):
                target = self.tree(name)
                self.point_to(target)
                self.assert_ready(self.setup_result(), target)

    def test_literal_escapes_and_format_characters(self) -> None:
        for name in (r"headers\n\t", r"headers\c", "tree-%s %b"):
            with self.subTest(name=name):
                target = self.tree(name)
                self.point_to(target)
                self.assert_ready(self.setup_result(), target)

    def test_marker_and_trailing_spaces_are_part_of_the_name(self) -> None:
        for name in ("kernel.", "kernel..", "kernel  "):
            with self.subTest(name=name):
                target = self.tree(name)
                self.point_to(target)
                self.assert_ready(self.setup_result(), target)

    def test_failed_resolver_cannot_prepend_partial_output(self) -> None:
        target = self.tree("linux headers")
        self.point_to(target)
        for code in (1, 2):
            with self.subTest(code=code):
                self.stub("readlink", "printf 'partial\\tresult'; exit %d" % code)
                proc = self.setup_result()
                self.assert_ready(proc, target)
                self.assertNotIn(b"partial", proc.stdout + proc.stderr)

    def test_missing_absolute_result_requires_physical_lookup(self) -> None:
        target = self.tree("actual")
        self.point_to(target)
        for record in ("", "relative", "./other"):
            with self.subTest(record=record):
                self.stub("readlink", "printf '" + record + "'")
                self.assert_ready(self.setup_result(), target)

    def test_no_readlink_still_checks_the_target(self) -> None:
        resolver = self.bin / "readlink"
        if resolver.exists():
            resolver.unlink()
        for name in ("kernel\n", "kernel\n\n", "source\tdebug"):
            with self.subTest(name=name):
                target = self.tree(name)
                self.point_to(target)
                self.assert_rejected(self.setup_result(), os.fsencode(target))

    def test_fallback_ignores_cdpath(self) -> None:
        self.stub("readlink", "exit 1")
        other = self.tree("elsewhere/build")
        for name in ("kernel", "linux headers"):
            with self.subTest(name=name):
                target = self.tree(name)
                self.point_to(target)
                proc = self.setup_result(CDPATH=str(other.parent))
                self.assert_ready(proc, target)
                self.assertNotIn(os.fsencode(other), proc.stdout)

    def test_fallback_treats_dash_names_as_directories(self) -> None:
        self.stub("readlink", "exit 1")
        target = self.tree("dest")
        for name in ("-", "--", "--help"):
            with self.subTest(name=name):
                (self.root / name).symlink_to(target)
                proc = self.setup_result(name, OLDPWD=str(self.root))
                self.assert_ready(proc, target)

    def test_parent_after_link_uses_physical_traversal(self) -> None:
        self.tree("headers")
        self.point_to(self.tree("prefix/child"))
        target = self.tree("prefix/headers")
        for resolver in ("native", "fallback"):
            with self.subTest(resolver=resolver):
                if resolver == "fallback":
                    self.stub("readlink", "exit 1")
                self.assert_ready(self.setup_result("build/../headers"), target)

    def test_disappearing_directory_stops_verification(self) -> None:
        target = self.tree("dest")
        self.stub("readlink", '/bin/mv "$HOME/build" "$HOME/moved"; exit 1')
        for path in ("build", str(self.link)):
            with self.subTest(path=path):
                self.point_to(target)
                proc = self.setup_result(path)
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn(b"Cannot resolve kernel build directory", proc.stderr)
                self.assertNotIn(b"Setup Complete!", proc.stdout)
                (self.root / "moved").unlink()

    def test_invalid_input_is_rejected_before_resolution(self) -> None:
        self.stub("readlink", 'echo called > "$HOME/calls"')
        for name in ("bad\talias", "bad\nalias"):
            with self.subTest(name=name):
                (self.root / name).symlink_to(self.tree("valid"))
                self.assert_rejected(self.setup_result(name), os.fsencode(name))
                self.assertFalse((self.root / "calls").exists())

    def test_broken_and_looping_links_keep_their_diagnostic(self) -> None:
        self.stub("readlink", 'echo called > "$HOME/calls"')
        for destination in ("missing", "build"):
            with self.subTest(destination=destination):
                self.point_to(Path(destination))
                proc = self.setup_result()
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn(b"directory symlink is broken: build", proc.stderr)
                self.assertFalse((self.root / "calls").exists())


if __name__ == "__main__":
    unittest.main()
