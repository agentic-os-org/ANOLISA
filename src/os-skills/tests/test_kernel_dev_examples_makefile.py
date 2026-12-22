"""Regression tests for kernel-dev example Makefiles."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

EXAMPLES_ROOT = (
    Path(__file__).resolve().parents[1] / "devops" / "kernel-dev" / "examples"
)
EXAMPLES = ("char_device", "hello_module", "param_module", "proc_module")

FAKE_KBUILD_MAKEFILE = """\
.PHONY: clean modules

clean:
\t@sleep 0.1
\t@printf 'clean-end:%s\\n' "$(M)" >> "$(TRACE_FILE)"

modules:
\t@printf 'modules-start:%s\\n' "$(M)" >> "$(TRACE_FILE)"
"""


@unittest.skipUnless(shutil.which("make"), "make is required")
class KernelDevExamplesMakefileTests(unittest.TestCase):
    def _run_make(self, makefile: Path, cwd: Path, goals: list[str]) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_kdir = tmp_path / "kbuild"
            fake_kdir.mkdir()
            (fake_kdir / "Makefile").write_text(FAKE_KBUILD_MAKEFILE, encoding="utf-8")
            trace_file = tmp_path / "trace.log"

            cmd = [
                "make",
                "-j4",
                "-f",
                str(makefile),
                f"KERNEL_DIR={fake_kdir}",
                f"TRACE_FILE={trace_file}",
                *goals,
            ]
            result = subprocess.run(
                cmd,
                cwd=cwd,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                result.returncode,
                0,
                f"make failed for {makefile} ({goals}):\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
            )
            return trace_file.read_text(encoding="utf-8").splitlines()

    def test_parallel_clean_all_and_rebuild_serialize_clean_before_modules(self) -> None:
        for example in EXAMPLES:
            example_dir = (EXAMPLES_ROOT / example).resolve()
            makefile = example_dir / "Makefile"
            for goals in (["clean", "all"], ["rebuild"]):
                with self.subTest(example=example, goals=goals):
                    events = self._run_make(makefile, example_dir, goals)
                    self.assertEqual(
                        events,
                        [f"clean-end:{example_dir}", f"modules-start:{example_dir}"],
                    )

    def test_out_of_directory_make_f_resolves_module_dir(self) -> None:
        with tempfile.TemporaryDirectory() as outside:
            outside_dir = Path(outside).resolve()
            for example in EXAMPLES:
                example_dir = (EXAMPLES_ROOT / example).resolve()
                makefile = example_dir / "Makefile"
                with self.subTest(example=example):
                    events = self._run_make(makefile, outside_dir, ["clean", "all"])
                    self.assertEqual(
                        events,
                        [f"clean-end:{example_dir}", f"modules-start:{example_dir}"],
                    )

    def _run_make_with_stubs(
        self, makefile: Path, cwd: Path, goals: list[str]
    ) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_kdir = tmp_path / "kbuild"
            fake_kdir.mkdir()
            (fake_kdir / "Makefile").write_text(FAKE_KBUILD_MAKEFILE, encoding="utf-8")
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            call_log = tmp_path / "calls.log"
            for tool in ("sudo", "modinfo"):
                stub = bin_dir / tool
                stub.write_text(
                    "#!/bin/sh\n"
                    f"printf '{tool}:%s\\n' \"$*\" >> '{call_log}'\n"
                    "exit 0\n",
                    encoding="utf-8",
                )
                stub.chmod(0o755)
            env = {
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "LC_ALL": "C",
            }
            result = subprocess.run(
                ["make", "-f", str(makefile), f"KERNEL_DIR={fake_kdir}", *goals],
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                result.returncode,
                0,
                f"make failed for {makefile} ({goals}):\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
            )
            return call_log.read_text(encoding="utf-8").splitlines()

    def test_out_of_directory_install_info_and_load_custom_use_module_dir_ko(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as outside:
            outside_dir = Path(outside).resolve()
            for example in EXAMPLES:
                example_dir = (EXAMPLES_ROOT / example).resolve()
                makefile = example_dir / "Makefile"
                expected_ko = example_dir / f"{example}.ko"
                # A same-named decoy in cwd must not be passed to insmod or modinfo.
                (outside_dir / f"{example}.ko").write_bytes(b"")
                with self.subTest(example=example, target="install"):
                    calls = self._run_make_with_stubs(
                        makefile, outside_dir, ["install"]
                    )
                    self.assertEqual(calls, [f"sudo:insmod {expected_ko}"])
                with self.subTest(example=example, target="info"):
                    calls = self._run_make_with_stubs(makefile, outside_dir, ["info"])
                    expected = [f"modinfo:{expected_ko}"]
                    if example == "param_module":
                        expected.append(f"modinfo:-p {expected_ko}")
                    self.assertEqual(calls, expected)

            param_dir = (EXAMPLES_ROOT / "param_module").resolve()
            param_ko = param_dir / "param_module.ko"
            with self.subTest(example="param_module", target="load-custom"):
                calls = self._run_make_with_stubs(
                    param_dir / "Makefile", outside_dir, ["load-custom"]
                )
                self.assertEqual(
                    calls,
                    [f"sudo:insmod {param_ko} greeting=Welcome repeat_count=3"],
                )


if __name__ == "__main__":
    unittest.main()
