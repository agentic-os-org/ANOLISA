#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for forwarding KBUILD_OUTPUT and KCONFIG_CONFIG in kernel install."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BUILD_KERNEL_SH = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "build-kernel.sh"
)
REAL_TOOLS = ("dirname", "env", "grep", "tee")


def _write_exe(path: Path, body: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(body)
    path.chmod(0o755)


def _write_text(path: Path, body: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(body)


def _parse_make_log(log_path: Path) -> List[Dict[str, object]]:
    if not log_path.exists():
        return []
    calls: List[Dict[str, object]] = []
    current: Optional[Dict[str, object]] = None
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if line == "CALL":
            current = {"args": []}
        elif line == "END":
            if current is not None:
                calls.append(current)
                current = None
        elif current is not None:
            if line.startswith("CWD="):
                current["cwd"] = line[4:]
            elif line.startswith("ENV_KBUILD_OUTPUT="):
                current["env_kbuild_output"] = line[len("ENV_KBUILD_OUTPUT=") :]
            elif line.startswith("ENV_KCONFIG_CONFIG="):
                current["env_kconfig_config"] = line[len("ENV_KCONFIG_CONFIG=") :]
            elif line.startswith("ARG="):
                args = current["args"]
                assert isinstance(args, list)
                args.append(line[4:])
    return calls


def _prepare_env(
    root: Path,
    *,
    version: str = "6.12.9",
    use_real_make: bool = False,
    makefile_body: str = "modules_install:\n\t@true\ninstall:\n\t@true\n",
) -> Tuple[Dict[str, str], Path, Path, Path]:
    bindir = root / "bin"
    bindir.mkdir()
    make_log = root / "make.log"
    sudo_log = root / "sudo.log"
    _write_text(make_log, "")
    _write_text(sudo_log, "")

    out_dir = root / "rpmbuild"
    work_dir = root / "upstream-kernel"
    log_file = root / "kernel-build.log"
    src_dir = work_dir / f"linux-{version}"
    src_dir.mkdir(parents=True)
    _write_text(src_dir / "Makefile", makefile_body)

    os_release = root / "os-release"
    _write_text(
        os_release,
        'ID="alinux"\nPRETTY_NAME="Alibaba Cloud Linux 4"\n',
    )

    env_bin = shutil.which("env") or "/usr/bin/env"
    stubs = {
        "uname": '#!/bin/sh\n[ "$1" = "-m" ] && echo x86_64 || echo 6.6.102-5.3.alnx4.x86_64\n',
        "nproc": "#!/bin/sh\necho 4\n",
        # Mimic sudo's default `Defaults env_reset`, stripping KBUILD_OUTPUT and KCONFIG_CONFIG.
        "sudo": (
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$*\" >> {shlex.quote(str(sudo_log))}\n"
            f"exec {shlex.quote(env_bin)} -i PATH=\"$PATH\" \"$@\"\n"
        ),
        "grub2-mkconfig": "#!/bin/sh\nexit 0\n",
    }
    if not use_real_make:
        stubs["make"] = (
            "#!/bin/sh\n"
            "{\n"
            "  printf 'CALL\\n'\n"
            "  printf 'CWD=%s\\n' \"$PWD\"\n"
            "  printf 'ENV_KBUILD_OUTPUT=%s\\n' \"${KBUILD_OUTPUT-__UNSET__}\"\n"
            "  printf 'ENV_KCONFIG_CONFIG=%s\\n' \"${KCONFIG_CONFIG-__UNSET__}\"\n"
            "  for arg in \"$@\"; do\n"
            "    printf 'ARG=%s\\n' \"$arg\"\n"
            "  done\n"
            "  printf 'END\\n'\n"
            f"}} >> {shlex.quote(str(make_log))}\n"
            "exit 0\n"
        )

    for name, body in stubs.items():
        _write_exe(bindir / name, body)

    tools = REAL_TOOLS + (("make", "sh") if use_real_make else ())
    for tool in tools:
        real = shutil.which(tool)
        if real and not (bindir / tool).exists():
            os.symlink(real, bindir / tool)

    env = {
        "PATH": str(bindir),
        "HOME": str(root),
        "LC_ALL": "C",
        "TERM": "dumb",
        "OS_RELEASE_FILE": str(os_release),
        "OUTPUT_DIR": str(out_dir),
        "WORK_DIR": str(work_dir),
        "LOG_FILE": str(log_file),
    }
    return env, src_dir, make_log, sudo_log


def _run(
    bash: str, cwd: Path, env: Dict[str, str], *args: str
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [bash, str(BUILD_KERNEL_SH), *args],
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


@unittest.skipUnless(
    os.name == "posix" and shutil.which("bash"), "requires POSIX bash"
)
class KernelDevInstallKbuildVarsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash") or "bash"

    def test_non_root_install_forwards_kbuild_vars_across_sudo_env_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            cases = (
                (
                    "absolute_output_and_relative_config",
                    str(base / "abs-out"),
                    "board.config",
                    [f"O={base / 'abs-out'}", "KCONFIG_CONFIG=board.config"],
                ),
                (
                    "absolute_output_and_absolute_config",
                    str(base / "abs-out-2"),
                    str(base / "configs" / "custom.config"),
                    [
                        f"O={base / 'abs-out-2'}",
                        f"KCONFIG_CONFIG={base / 'configs' / 'custom.config'}",
                    ],
                ),
                (
                    "relative_output_and_relative_config",
                    "build-out",
                    "board.config",
                    ["O=build-out", "KCONFIG_CONFIG=board.config"],
                ),
                (
                    "kbuild_output_only",
                    "../out-tree",
                    None,
                    ["O=../out-tree"],
                ),
                (
                    "kconfig_config_only",
                    None,
                    "minimal.config",
                    ["KCONFIG_CONFIG=minimal.config"],
                ),
                (
                    "spaces_preserved_as_single_args",
                    str(base / "out dir"),
                    "my board.config",
                    [f"O={base / 'out dir'}", "KCONFIG_CONFIG=my board.config"],
                ),
            )
            for label, kbuild_output, kconfig_config, expected_prefix in cases:
                with self.subTest(case=label):
                    root = base / label
                    root.mkdir()
                    env, src_dir, make_log, sudo_log = _prepare_env(root)
                    if kbuild_output is not None:
                        env["KBUILD_OUTPUT"] = kbuild_output
                    if kconfig_config is not None:
                        env["KCONFIG_CONFIG"] = kconfig_config

                    proc = _run(self.bash, root, env, "install", "upstream", "6.12.9")
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

                    calls = _parse_make_log(make_log)
                    self.assertEqual(len(calls), 2, calls)
                    self.assertEqual(
                        [call["args"] for call in calls],
                        [
                            expected_prefix + ["modules_install"],
                            expected_prefix + ["install"],
                        ],
                    )
                    for call in calls:
                        self.assertEqual(call["cwd"], str(src_dir))
                        if os.geteuid() != 0:
                            self.assertEqual(call["env_kbuild_output"], "__UNSET__")
                            self.assertEqual(call["env_kconfig_config"], "__UNSET__")
                    if os.geteuid() != 0:
                        sudo_lines = sudo_log.read_text(encoding="utf-8").splitlines()
                        self.assertGreaterEqual(len(sudo_lines), 2, sudo_lines)

    def test_sourced_install_kernel_forwards_kbuild_vars_when_sudo_resets_env(
        self,
    ) -> None:
        """Exercise SUDO_CMD=sudo explicitly even if the test runner executes as uid 0."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, src_dir, make_log, sudo_log = _prepare_env(root)
            out_dir = root / "kernel-out"
            env["KBUILD_OUTPUT"] = str(out_dir)
            env["KCONFIG_CONFIG"] = "board.config"
            body = (
                f'set -eo pipefail; source {shlex.quote(str(BUILD_KERNEL_SH))}; '
                'SUDO_CMD="sudo"; install_kernel "upstream" "6.12.9"'
            )
            proc = subprocess.run(
                [self.bash, "-c", body],
                cwd=str(root),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                timeout=30,
            )

            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            calls = _parse_make_log(make_log)
            self.assertEqual(
                [call["args"] for call in calls],
                [
                    [f"O={out_dir}", "KCONFIG_CONFIG=board.config", "modules_install"],
                    [f"O={out_dir}", "KCONFIG_CONFIG=board.config", "install"],
                ],
            )
            for call in calls:
                self.assertEqual(call["cwd"], str(src_dir))
                self.assertEqual(call["env_kbuild_output"], "__UNSET__")
                self.assertEqual(call["env_kconfig_config"], "__UNSET__")
            sudo_lines = sudo_log.read_text(encoding="utf-8").splitlines()
            self.assertGreaterEqual(len(sudo_lines), 2, sudo_lines)

    def test_out_of_tree_modules_disabled_on_old_makefile_skips_modules_install_and_forwards_install_vars(
        self,
    ) -> None:
        old_makefile = (
            "modules modules_install:\n"
            "\t@exit 1\n"
            "install:\n"
            "\t@true\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            for label, kbuild_output in (
                ("absolute_out", str(base / "abs-out")),
                ("relative_out", "build-out"),
            ):
                with self.subTest(case=label):
                    root = base / label
                    root.mkdir()
                    env, src_dir, make_log, _ = _prepare_env(
                        root, version="6.1.196", makefile_body=old_makefile
                    )
                    # Stale in-tree config has modules enabled; out-of-tree config disables them.
                    _write_text(src_dir / ".config", "CONFIG_MODULES=y\n")
                    resolved_out = (
                        Path(kbuild_output)
                        if os.path.isabs(kbuild_output)
                        else src_dir / kbuild_output
                    )
                    resolved_out.mkdir(parents=True, exist_ok=True)
                    _write_text(
                        resolved_out / "board.config",
                        "# CONFIG_MODULES is not set\n",
                    )
                    env["KBUILD_OUTPUT"] = kbuild_output
                    env["KCONFIG_CONFIG"] = "board.config"

                    proc = _run(self.bash, root, env, "install", "upstream", "6.1.196")
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn("Skipping unsupported modules_install", proc.stdout)

                    calls = _parse_make_log(make_log)
                    self.assertEqual(len(calls), 1, calls)
                    self.assertEqual(
                        calls[0]["args"],
                        [f"O={kbuild_output}", "KCONFIG_CONFIG=board.config", "install"],
                    )
                    self.assertEqual(calls[0]["cwd"], str(src_dir))
                    if os.geteuid() != 0:
                        self.assertEqual(calls[0]["env_kbuild_output"], "__UNSET__")
                        self.assertEqual(calls[0]["env_kconfig_config"], "__UNSET__")

    def test_default_in_tree_install_passes_no_extra_make_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            for label, extra_env in (
                ("unset_vars", {}),
                ("empty_vars", {"KBUILD_OUTPUT": "", "KCONFIG_CONFIG": ""}),
            ):
                with self.subTest(case=label):
                    root = base / label
                    root.mkdir()
                    env, src_dir, make_log, _ = _prepare_env(root)
                    env.update(extra_env)

                    proc = _run(self.bash, root, env, "install", "upstream", "6.12.9")
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

                    calls = _parse_make_log(make_log)
                    self.assertEqual(
                        [call["args"] for call in calls],
                        [["modules_install"], ["install"]],
                    )
                    for call in calls:
                        self.assertEqual(call["cwd"], str(src_dir))

    @unittest.skipUnless(shutil.which("make"), "requires GNU make")
    def test_real_kbuild_style_makefile_receives_o_and_kconfig_after_sudo_env_reset(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            out_dir = root / "kernel-out"
            out_dir.mkdir()
            record_file = root / "kbuild-record.txt"
            # Mimic top-level Linux Kbuild Makefile handling of O= and KCONFIG_CONFIG.
            kbuild_makefile = (
                'ifeq ("$(origin O)", "command line")\n'
                "  KBUILD_OUTPUT := $(O)\n"
                "endif\n"
                "KCONFIG_CONFIG ?= .config\n"
                ".PHONY: modules_install install\n"
                "modules_install install:\n"
                f'\t@printf "%s|%s|%s\\n" "$@" "$(KBUILD_OUTPUT)" "$(KCONFIG_CONFIG)" >> {shlex.quote(str(record_file))}\n'
                '\t@test -n "$(KBUILD_OUTPUT)" && test -f "$(KBUILD_OUTPUT)/$(KCONFIG_CONFIG)"\n'
            )
            env, _, _, _ = _prepare_env(
                root, use_real_make=True, makefile_body=kbuild_makefile
            )
            _write_text(out_dir / "board.config", "CONFIG_MODULES=y\n")
            env["KBUILD_OUTPUT"] = str(out_dir)
            env["KCONFIG_CONFIG"] = "board.config"

            body = (
                f'set -eo pipefail; source {shlex.quote(str(BUILD_KERNEL_SH))}; '
                'SUDO_CMD="sudo"; install_kernel "upstream" "6.12.9"'
            )
            proc = subprocess.run(
                [self.bash, "-c", body],
                cwd=str(root),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                timeout=30,
            )

            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(
                record_file.read_text(encoding="utf-8").splitlines(),
                [
                    f"modules_install|{out_dir}|board.config",
                    f"install|{out_dir}|board.config",
                ],
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
