# SPDX-License-Identifier: Apache-2.0
"""Verify kernel-dev example Makefiles invoke Kbuild via $(MAKE)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "devops/kernel-dev/examples"
EXAMPLES = ("char_device", "hello_module", "param_module", "proc_module")

FAKE_KBUILD_MAKEFILE = """\
.PHONY: modules clean

modules:
\t@printf 'target=modules M=%s MAKE=%s MAKEFLAGS=%s\\n' "$(M)" "$(MAKE)" "$(MAKEFLAGS)" >> "$(TRACE_FILE)"

clean:
\t@printf 'target=clean M=%s MAKE=%s MAKEFLAGS=%s\\n' "$(M)" "$(MAKE)" "$(MAKEFLAGS)" >> "$(TRACE_FILE)"
"""


def _resolve_real_make() -> str | None:
    make_bin = shutil.which("make")
    xcrun = shutil.which("xcrun") if make_bin and sys.platform == "darwin" else None
    if not xcrun:
        return make_bin
    try:
        proc = subprocess.run([xcrun, "-f", "make"], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return make_bin
    candidate = proc.stdout.strip() if proc.returncode == 0 else ""
    if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return make_bin


@unittest.skipUnless(shutil.which("make"), "make is required")
class KernelDevExampleMakefileSubmakeTests(unittest.TestCase):
    def _run(
        self,
        module: str,
        make_cmd: str,
        goals: list[str],
        *,
        extra_args: list[str] | None = None,
        env_override: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], list[str], Path]:
        example_dir = (EXAMPLES_DIR / module).resolve()
        makefile = example_dir / "Makefile"
        with tempfile.TemporaryDirectory(prefix="kernel-dev-submake-") as tmp:
            root = Path(tmp)
            kdir = root / "kdir"
            kdir.mkdir()
            (kdir / "Makefile").write_text(FAKE_KBUILD_MAKEFILE, encoding="utf-8")
            trace = root / "trace.log"

            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"}
            if env_override:
                env.update(env_override)

            cmd = [make_cmd, *(extra_args or []), "-f", str(makefile), f"KERNEL_DIR={kdir}", f"TRACE_FILE={trace}", *goals]
            result = subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, timeout=15, check=False)
            lines = trace.read_text(encoding="utf-8").splitlines() if trace.exists() else []
            return result, lines, example_dir

    def test_parallel_modules_and_clean_preserve_jobserver(self) -> None:
        make_bin = _resolve_real_make()
        assert make_bin is not None
        for module in EXAMPLES:
            for target in ("modules", "clean"):
                with self.subTest(module=module, target=target):
                    result, lines, example_dir = self._run(
                        module, make_bin, [target], extra_args=["-j4"]
                    )
                    self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                    self.assertNotIn("jobserver unavailable", result.stderr)
                    self.assertEqual(len(lines), 1)
                    self.assertIn(f"target={target}", lines[0])
                    self.assertIn(f"M={example_dir}", lines[0])
                    self.assertRegex(lines[0], r"jobserver-(auth|fds)=")

    def test_custom_make_binary_is_used_instead_of_path_make(self) -> None:
        make_bin = _resolve_real_make()
        assert make_bin is not None
        with tempfile.TemporaryDirectory(prefix="kernel-dev-custom-make-") as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            poison_make = fake_bin / "make"
            poison_make.write_text("#!/bin/sh\necho poisoned-path-make >&2\nexit 99\n", encoding="utf-8")
            poison_make.chmod(0o755)
            custom_make = root / "custom-gmake"
            custom_make.symlink_to(make_bin)

            probe = subprocess.run([str(custom_make), "--version"], capture_output=True, text=True, timeout=10, check=False)
            if probe.returncode != 0:
                detail = (probe.stderr or probe.stdout).strip() or "relocating shim"
                self.skipTest(f"resolved make ({make_bin}) failed via renamed symlink (exit {probe.returncode}: {detail})")

            env_override = {"PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
            for module in EXAMPLES:
                for target in ("modules", "clean"):
                    with self.subTest(module=module, target=target):
                        result, lines, example_dir = self._run(
                            module, str(custom_make), [target], env_override=env_override
                        )
                        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                        self.assertNotIn("poisoned-path-make", result.stderr)
                        self.assertEqual(len(lines), 1)
                        self.assertIn(f"target={target}", lines[0])
                        self.assertIn(f"M={example_dir}", lines[0])
                        self.assertIn(f"MAKE={custom_make}", lines[0])

    def test_resolve_real_make_uses_xcrun_on_darwin(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kernel-dev-xcrun-") as tmp:
            real_make = Path(tmp) / "real-make"
            real_make.write_text("#!/bin/sh\n", encoding="utf-8")
            real_make.chmod(0o755)
            ok = subprocess.CompletedProcess(["/usr/bin/xcrun", "-f", "make"], 0, f"{real_make}\n", "")
            fail = subprocess.CompletedProcess(["/usr/bin/xcrun", "-f", "make"], 1, "", "xcrun error")
            with (
                mock.patch.object(sys, "platform", "darwin"),
                mock.patch.object(shutil, "which", side_effect=lambda c: f"/usr/bin/{c}" if c in {"make", "xcrun"} else None),
            ):
                with mock.patch.object(subprocess, "run", return_value=ok):
                    self.assertEqual(_resolve_real_make(), str(real_make))
                with mock.patch.object(subprocess, "run", return_value=fail):
                    self.assertEqual(_resolve_real_make(), "/usr/bin/make")

    def test_custom_make_skips_when_symlink_is_relocating_shim(self) -> None:
        shim = subprocess.CompletedProcess(["custom-gmake", "--version"], 72, "", "Failed to locate 'custom-gmake'\n")
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.object(shutil, "which", side_effect=lambda c: "/usr/bin/make" if c == "make" else None),
            mock.patch.object(subprocess, "run", return_value=shim),
            self.assertRaises(unittest.SkipTest) as ctx,
        ):
            self.test_custom_make_binary_is_used_instead_of_path_make()
        self.assertIn("Failed to locate", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
