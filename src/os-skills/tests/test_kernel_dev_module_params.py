#!/usr/bin/env python3
"""Regression tests for kernel-dev parameter passing and module-name matching.

The script joined its parameter arguments into a string and re-expanded that
string unquoted into ``insmod``, so a quoted value containing a space was
word-split into two arguments (the kernel rejects the trailing word as an
unknown parameter) and a value containing a glob was expanded against the
current directory.

These tests drive the real script through a stubbed toolchain
(insmod/lsmod/rmmod/modinfo/dmesg/sleep) on a sandboxed PATH, so they need no
root, no kernel module support and no network. Only the root check is
neutralised in the temporary copy; the argument handling under test is
byte-identical to the shipped script.

The same sandbox checks normalized kernel module names while retaining the
original filename and parameter arguments.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import List, Optional

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "test-module.sh"
)

MODULE_NAME = "mymod"

# The shipped script refuses to run unprivileged; the tests stub every
# privileged command, so only this guard has to be lifted in the temp copy.
ROOT_CHECK = re.compile(r'^if \[ "\$EUID" -ne 0 \]; then[ \t]*$', re.MULTILINE)


@unittest.skipIf(shutil.which("bash") is None, "bash is required")
class TestModuleParameterPassing(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)
        self._build_sandbox()

    # --- sandbox ---------------------------------------------------------
    def _build_sandbox(self):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        self.capture = self.tmp / "insmod-args"
        self.commands = self.tmp / "module-commands"
        self.dmesg_log = self.tmp / "dmesg.log"
        self.loaded = self.tmp / "loaded"
        self.script = self.tmp / "test-module.sh"

        stubs = {
            # insmod records every parameter NUL-separated and only accepts
            # key=value words, like the kernel's module parameter parser.
            "insmod": (
                "#!/bin/bash\n"
                f'printf \'insmod:%s\\n\' "$1" >> "{self.commands}"\n'
                f'[ ! -f "{self.loaded}" ] || exit 1\n'
                f': >> "{self.capture}"  # record the call even with no params\n'
                'shift  # the module file\n'
                'for arg in "$@"; do\n'
                '    case "$arg" in\n'
                "        *=*) ;;\n"
                '        *) echo "insmod: unknown parameter \'$arg\'" >&2; exit 1 ;;\n'
                "    esac\n"
                "done\n"
                'for arg in "$@"; do printf \'%s\\0\' "$arg" >> '
                f'"{self.capture}"; done\n'
                f': > "{self.loaded}"\n'
            ),
            "lsmod": (
                "#!/bin/bash\n"
                f'if [ -f "{self.loaded}" ]; then\n'
                '    printf \'%s 16384 0 - Live\\n\' "$KERNEL_TEST_MODULE_NAME"\n'
                "fi\n"
                'if [ -n "$KERNEL_TEST_NEIGHBOR" ]; then\n'
                '    printf \'%s 16384 0 - Live\\n\' "$KERNEL_TEST_NEIGHBOR"\n'
                "fi\n"
            ),
            "rmmod": (
                "#!/bin/bash\n"
                f'printf \'rmmod:%s\\n\' "$1" >> "{self.commands}"\n'
                '[ "${1//-/_}" = "$KERNEL_TEST_MODULE_NAME" ] || exit 1\n'
                'if [ "$KERNEL_TEST_KEEP_LOADED" = 0 ]; then\n'
                f'    rm -f "{self.loaded}"\n'
                "fi\n"
            ),
            "modinfo": "#!/bin/bash\nexit 0\n",
            "dmesg": f'#!/bin/bash\nif [ -f "{self.dmesg_log}" ]; then cat "{self.dmesg_log}"; fi\nexit 0\n',
            "sleep": "#!/bin/bash\nexit 0\n",
        }
        for name, body in stubs.items():
            stub = bin_dir / name
            stub.write_text(body, encoding="utf-8")
            stub.chmod(0o755)

        source = SCRIPT.read_text(encoding="utf-8")
        unprivileged, count = ROOT_CHECK.subn("if false; then", source)
        self.assertEqual(
            count, 1, "root check not found in test-module.sh; update ROOT_CHECK"
        )
        self.script.write_text(unprivileged, encoding="utf-8")
        self.script.chmod(0o755)

    def _run(
        self,
        params: List[str],
        *,
        module_name: str = MODULE_NAME,
        kernel_name: str = MODULE_NAME,
        neighbor: str = "",
        keep_loaded: bool = False,
        dmesg_lines: Optional[List[str]] = None,
    ) -> subprocess.CompletedProcess:
        # The requested filename remains distinct from the kernel's module name.
        (self.tmp / f"{module_name}.ko").write_bytes(b"")
        self.capture.unlink(missing_ok=True)
        self.commands.unlink(missing_ok=True)
        if dmesg_lines is not None:
            self.dmesg_log.write_text("\n".join(dmesg_lines) + "\n", encoding="utf-8")
        else:
            self.dmesg_log.unlink(missing_ok=True)
        env = dict(os.environ)
        env["PATH"] = f"{self.tmp / 'bin'}{os.pathsep}{env.get('PATH', '/usr/bin:/bin')}"
        env["KERNEL_TEST_MODULE_NAME"] = kernel_name
        env["KERNEL_TEST_NEIGHBOR"] = neighbor
        env["KERNEL_TEST_KEEP_LOADED"] = "1" if keep_loaded else "0"
        return subprocess.run(
            ["bash", str(self.script), module_name, *params],
            cwd=self.tmp,
            env=env,
            capture_output=True,
            text=True,
        )

    def _insmod_params(self):
        if not self.capture.exists():
            return None
        raw = self.capture.read_bytes().decode("utf-8", "replace")
        if not raw:
            return []
        return raw.split("\0")[:-1]

    def _report(self, proc):
        return f"exit={proc.returncode}\n--- stdout ---\n{proc.stdout}--- stderr ---\n{proc.stderr}"

    # --- tests -----------------------------------------------------------
    def test_quoted_value_with_space_reaches_insmod_as_one_argument(self):
        params = ["greeting=Hello World", "repeat_count=3"]
        proc = self._run(params)
        self.assertEqual(self._insmod_params(), params, self._report(proc))
        self.assertEqual(proc.returncode, 0, self._report(proc))
        self.assertIn("All tests passed", proc.stdout)

    def test_glob_value_is_not_expanded_against_the_cwd(self):
        # A matching file in the cwd makes the buggy re-globbing deterministic.
        (self.tmp / "pattern=glob-marker").write_bytes(b"")
        (self.tmp / "other.ko").write_bytes(b"")
        params = ["pattern=*", "firmware=*.ko"]
        proc = self._run(params)
        self.assertEqual(self._insmod_params(), params, self._report(proc))
        self.assertEqual(proc.returncode, 0, self._report(proc))

    def test_parameters_are_reported_verbatim(self):
        proc = self._run(["greeting=Hello World", "pattern=*"])
        self.assertEqual(proc.returncode, 0, self._report(proc))
        self.assertIn(
            "Loading with parameters: greeting=Hello World pattern=*", proc.stdout
        )

    def test_parameterless_invocation_is_unchanged(self):
        proc = self._run([])
        self.assertEqual(proc.returncode, 0, self._report(proc))
        self.assertEqual(self._insmod_params(), [], self._report(proc))
        self.assertIn("Module loaded", proc.stdout)
        self.assertNotIn("Params:", proc.stdout)
        self.assertIn("All tests passed", proc.stdout)

    def test_hyphenated_names_keep_original_filename_and_complete_unload(self) -> None:
        cases = [
            ("hello-module", "hello_module"),
            ("hello--module", "hello__module"),
            ("hello-module_name", "hello_module_name"),
        ]
        for module_name, kernel_name in cases:
            with self.subTest(module_name=module_name):
                self.loaded.unlink(missing_ok=True)
                params = ["greeting=Hello World", "pattern=*"]
                proc = self._run(
                    params,
                    module_name=module_name,
                    kernel_name=kernel_name,
                    neighbor=f"{kernel_name}2",
                )
                self.assertEqual(proc.returncode, 0, self._report(proc))
                self.assertFalse(self.loaded.exists())
                self.assertEqual(self._insmod_params(), params, self._report(proc))
                self.assertEqual(
                    self.commands.read_text().splitlines(),
                    [
                        f"insmod:{self.tmp / (module_name + '.ko')}",
                        f"rmmod:{module_name}",
                    ],
                )
                self.assertNotIn("Module is already loaded", proc.stdout)

    def test_underscore_name_does_not_match_a_longer_neighbor(self) -> None:
        proc = self._run(
            [],
            module_name="hello_module",
            kernel_name="hello_module",
            neighbor="hello_module2",
        )
        self.assertEqual(proc.returncode, 0, self._report(proc))
        self.assertFalse(self.loaded.exists())
        self.assertNotIn("Module is already loaded", proc.stdout)

    def test_hyphenated_already_loaded_module_is_unloaded_before_insmod(self) -> None:
        self.loaded.touch()
        proc = self._run([], module_name="hello-module", kernel_name="hello_module")
        self.assertEqual(proc.returncode, 0, self._report(proc))
        self.assertIn("Module is already loaded", proc.stdout)
        self.assertFalse(self.loaded.exists())
        self.assertEqual(
            self.commands.read_text().splitlines(),
            [
                "rmmod:hello-module",
                f"insmod:{self.tmp / 'hello-module.ko'}",
                "rmmod:hello-module",
            ],
        )

    def test_hyphenated_module_still_loaded_after_rmmod_is_reported(self) -> None:
        proc = self._run(
            [],
            module_name="hello-module",
            kernel_name="hello_module",
            keep_loaded=True,
        )
        self.assertEqual(proc.returncode, 1, self._report(proc))
        self.assertIn("Module failed to unload", proc.stdout)
        self.assertNotIn("Module failed to load", proc.stdout)
        self.assertTrue(self.loaded.exists())

    def test_preloaded_module_that_stays_loaded_aborts_before_insmod(self) -> None:
        self.loaded.touch()
        proc = self._run(
            [],
            module_name="hello-module",
            kernel_name="hello_module",
            keep_loaded=True,
        )
        self.assertEqual(proc.returncode, 1, self._report(proc))
        self.assertIn("still loaded", proc.stderr)
        self.assertNotIn("Module is not loaded", proc.stdout)
        self.assertEqual(
            self.commands.read_text().splitlines(),
            ["rmmod:hello-module"],
        )

    def test_preloaded_module_rmmod_error_aborts_before_insmod(self) -> None:
        self.loaded.touch()
        (self.tmp / "bin" / "rmmod").write_text(
            "#!/bin/bash\n"
            f'printf \'rmmod:%s\\n\' "$1" >> "{self.commands}"\n'
            'echo "rmmod: ERROR: Module is in use" >&2\n'
            "exit 1\n",
            encoding="utf-8",
        )
        (self.tmp / "bin" / "rmmod").chmod(0o755)

        proc = self._run([], module_name="hello-module", kernel_name="hello_module")
        self.assertEqual(proc.returncode, 1, self._report(proc))
        self.assertIn("Module is in use", proc.stderr)
        self.assertIn("Failed to unload existing module", proc.stderr)
        self.assertNotIn("Module is not loaded", proc.stdout)
        self.assertEqual(
            self.commands.read_text().splitlines(),
            ["rmmod:hello-module"],
        )

    def test_invalid_module_name_is_rejected_before_loading(self) -> None:
        env = os.environ.copy()
        env["PATH"] = f"{self.tmp / 'bin'}:{env.get('PATH', '')}"
        for bad_name in ("../../evil", "sub/mod", ".", "..", "hello.mod", "bad*"):
            with self.subTest(bad_name=bad_name):
                proc = subprocess.run(
                    ["bash", str(self.script), bad_name],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(proc.returncode, 1, self._report(proc))
                self.assertIn("Invalid module name", proc.stderr)
                self.assertFalse(self.commands.exists())

    def test_parameterized_run_preserves_module_dmesg_behind_unrelated_burst(self) -> None:
        params = ["greeting=Hello World", "pattern=*"]
        dmesg_lines = ["[  10.100] mymod: loaded with greeting='Hello World'", "[  10.200] mymod: parameter validation complete"] + [
            f"[  11.{i:03d}] netdev: unrelated burst line {i}" for i in range(20)
        ]
        proc = self._run(params, dmesg_lines=dmesg_lines)
        self.assertEqual(proc.returncode, 0, self._report(proc))
        self.assertEqual(self._insmod_params(), params, self._report(proc))
        self.assertIn("mymod: loaded with greeting='Hello World'", proc.stdout)
        self.assertIn("mymod: parameter validation complete", proc.stdout)
        self.assertNotIn("No logs found", proc.stdout)

    def test_hyphenated_module_dmesg_ignores_longer_neighbor_logs(self) -> None:
        dmesg_lines = [
            "[  20.100] hello_module2: neighbor module chatter",
            "[  20.200] hello-module-extra: suffix neighbor chatter",
            "[  20.300] hello_module: normalized kernel log entry",
            "[  20.400] hello-module: dashed user log entry",
        ] + [f"[  21.{i:03d}] usb 2-1: unrelated kernel event {i}" for i in range(15)]
        proc = self._run([], module_name="hello-module", kernel_name="hello_module", neighbor="hello_module2", dmesg_lines=dmesg_lines)
        self.assertEqual(proc.returncode, 0, self._report(proc))
        self.assertIn("hello_module: normalized kernel log entry", proc.stdout)
        self.assertIn("hello-module: dashed user log entry", proc.stdout)
        self.assertNotIn("neighbor module chatter", proc.stdout)
        self.assertNotIn("suffix neighbor chatter", proc.stdout)
        self.assertNotIn("No logs found", proc.stdout)


if __name__ == "__main__":
    sys.exit(0 if unittest.main(exit=False).result.wasSuccessful() else 1)
