"""Regression tests for kernel-dev example Makefiles."""

from __future__ import annotations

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


if __name__ == "__main__":
    unittest.main()
