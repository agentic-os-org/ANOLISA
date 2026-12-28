#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""CLI regression tests for current-config cert key cleanup in build-kernel.sh."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

BUILD_KERNEL_SH = Path(__file__).resolve().parents[1] / "devops/kernel-dev/scripts/build-kernel.sh"
REAL_TOOLS = (
    "awk", "bash", "cat", "cp", "cut", "dirname", "grep", "make",
    "mkdir", "mktemp", "mv", "rm", "sed", "sh", "tee", "tr",
)

# Mimic Linux certs/Makefile: fail if CONFIG_SYSTEM_TRUSTED_KEYS or
# CONFIG_SYSTEM_REVOCATION_KEYS names a PEM file that does not exist.
KBUILD_CERT_MAKEFILE = (
    "EXPECTED_CONFIG ?= .config\n"
    ".PHONY: defconfig olddefconfig bzImage Image modules\n"
    "defconfig olddefconfig:\n"
    '\t@echo "target:$@" >> "$(MAKE_LOG)"\n'
    '\t@if [ -f "$(EXPECTED_CONFIG)" ]; then cp "$(EXPECTED_CONFIG)" "$(CONFIG_SNAPSHOT)"; fi\n'
    "bzImage Image:\n"
    '\t@echo "target:$@" >> "$(MAKE_LOG)"\n'
    "\t@for k in CONFIG_SYSTEM_TRUSTED_KEYS CONFIG_SYSTEM_REVOCATION_KEYS; do \\\n"
    "\t  val=$$(awk -v k=\"$$k\" 'index($$0, k \"=\") == 1 { v = substr($$0, length(k) + 2) } END { print v }' \"$(EXPECTED_CONFIG)\" 2>/dev/null); \\\n"
    '\t  val=$${val#\\"}; val=$${val%\\"}; \\\n'
    '\t  if [ -n "$$val" ] && [ ! -f "$$val" ]; then \\\n'
    "\t    echo \"No rule to make target '$$val', needed by 'certs/x509_list'. Stop.\" >&2; exit 2; \\\n"
    "\t  fi; \\\n"
    "\tdone\n"
    "modules:\n"
    '\t@echo "target:$@" >> "$(MAKE_LOG)"\n'
)

SCRIPTS_CONFIG_STUB = (
    "#!/usr/bin/env bash\nset -euo pipefail\n"
    'file=".config"; [ "${1:-}" = "--file" ] && { file="$2"; shift 2; }\n'
    '[ "${1:-}" = "--set-str" ] || { echo "unexpected args: $*" >&2; exit 2; }\n'
    'key="$2"; val="$3"; case "$key" in CONFIG_*) ;; *) key="CONFIG_$key" ;; esac\n'
    'tmp=$(mktemp "${file}.sc.XXXXXX")\n'
    'awk -v k="$key" -v v="$val" \'index($0, k "=") == 1 { print k "=\\"" v "\\""; next } { print }\' "$file" > "$tmp"\n'
    'mv -f "$tmp" "$file"\n'
)


def _write_file(path: Path, body: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(body)
    if executable:
        path.chmod(0o755)


def _prepare_env(
    root: Path, *, boot_config: str | None, with_scripts_config: bool = True,
    relative_boot_dir: bool = False, extra_files: dict[str, str] | None = None,
) -> tuple[dict[str, str], Path, Path]:
    bindir, boot_dir, work_dir = root / "bin", root / "boot-configs", root / "upstream-kernel"
    src_dir = work_dir / "linux-6.12.9"
    for d in (bindir, boot_dir, src_dir):
        d.mkdir(parents=True)
    make_log, config_snapshot, os_release = root / "make.log", root / "config.snapshot", root / "os-release"
    _write_file(make_log, "")
    _write_file(os_release, 'ID="alinux"\nPRETTY_NAME="Alibaba Cloud Linux 4"\n')
    kernel_rel = "6.6.102-5.3.alnx4.x86_64"
    if boot_config is not None:
        _write_file(boot_dir / f"config-{kernel_rel}", boot_config)
    _write_file(work_dir / "linux-6.12.9.tar.xz", "cached\n")
    _write_file(src_dir / "Makefile", KBUILD_CERT_MAKEFILE)
    if with_scripts_config:
        _write_file(src_dir / "scripts/config", SCRIPTS_CONFIG_STUB, executable=True)
    for rel_path, content in (extra_files or {}).items():
        _write_file(src_dir / rel_path, content)

    for name, body in {
        "uname": f'#!/bin/sh\n[ "$1" = "-m" ] && echo x86_64 || echo {kernel_rel}\n',
        "nproc": "#!/bin/sh\necho 4\n", "sudo": '#!/bin/sh\nexec "$@"\n', "yum": "#!/bin/sh\nexit 0\n",
    }.items():
        _write_file(bindir / name, body, executable=True)
    for tool in REAL_TOOLS:
        real = shutil.which(tool)
        if real and not (bindir / tool).exists():
            os.symlink(real, bindir / tool)

    env = {
        "PATH": str(bindir), "HOME": str(root), "LC_ALL": "C", "TERM": "dumb",
        "OS_RELEASE_FILE": str(os_release), "OUTPUT_DIR": str(root / "rpmbuild"),
        "WORK_DIR": str(work_dir), "LOG_FILE": str(root / "build.log"),
        "BOOT_CONFIG_DIR": "boot-configs" if relative_boot_dir else str(boot_dir),
        "MAKE_LOG": str(make_log), "CONFIG_SNAPSHOT": str(config_snapshot),
    }
    return env, make_log, config_snapshot


def _run(bash: str, cwd: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [bash, str(BUILD_KERNEL_SH), *args], cwd=str(cwd), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", timeout=30,
    )


@unittest.skipUnless(
    os.name == "posix" and shutil.which("bash") and shutil.which("make"),
    "requires POSIX bash and GNU make",
)
class KernelDevBuildCurrentConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash") or "bash"

    def test_current_config_clears_missing_distro_certs_with_scripts_config(self) -> None:
        distro_cfg = (
            'CONFIG_SYSTEM_TRUSTED_KEYS="debian/canonical-certs.pem"\n'
            'CONFIG_SYSTEM_REVOCATION_KEYS="debian/canonical-revoked-certs.pem"\n'
            'CONFIG_MODULE_SIG_KEY="certs/signing_key.pem"\nCONFIG_LOCALVERSION_AUTO=y\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, make_log, snapshot = _prepare_env(root, boot_config=distro_cfg)
            proc = _run(self.bash, root, env, "upstream", "6.12.9", "2", "current")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            targets = make_log.read_text(encoding="utf-8").splitlines()
            cfg = snapshot.read_text(encoding="utf-8")

        self.assertEqual(targets, ["target:olddefconfig", "target:bzImage", "target:modules"])
        for expected in ('CONFIG_SYSTEM_TRUSTED_KEYS=""', 'CONFIG_SYSTEM_REVOCATION_KEYS=""',
                         'CONFIG_MODULE_SIG_KEY="certs/signing_key.pem"', "CONFIG_LOCALVERSION_AUTO=y"):
            self.assertIn(expected, cfg)
        self.assertIn("Clearing missing certificate path for CONFIG_SYSTEM_TRUSTED_KEYS", proc.stdout)

    def test_current_config_clears_missing_certs_without_scripts_config_and_relative_boot(self) -> None:
        distro_cfg = (
            'CONFIG_SYSTEM_TRUSTED_KEYS="certs/rhel.pem"\n'
            'CONFIG_SYSTEM_REVOCATION_KEYS="/nonexistent/revoked.pem"\nCONFIG_NET=y\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, make_log, snapshot = _prepare_env(
                root, boot_config=distro_cfg, with_scripts_config=False, relative_boot_dir=True
            )
            proc = _run(self.bash, root, env, "upstream", "6.12.9", "2", "current")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            targets, cfg = make_log.read_text(encoding="utf-8").splitlines(), snapshot.read_text(encoding="utf-8")
        self.assertEqual(targets, ["target:olddefconfig", "target:bzImage", "target:modules"])
        for expected in ('CONFIG_SYSTEM_TRUSTED_KEYS=""', 'CONFIG_SYSTEM_REVOCATION_KEYS=""', "CONFIG_NET=y"):
            self.assertIn(expected, cfg)

    def test_current_config_preserves_existing_relative_and_absolute_cert_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            abs_revoked = root / "host-revoked.pem"
            _write_file(abs_revoked, "-----BEGIN CERTIFICATE-----\n")
            distro_cfg = (
                'CONFIG_SYSTEM_TRUSTED_KEYS="certs/custom-trusted.pem"\n'
                f'CONFIG_SYSTEM_REVOCATION_KEYS="{abs_revoked}"\n'
            )
            env, make_log, snapshot = _prepare_env(
                root, boot_config=distro_cfg,
                extra_files={"certs/custom-trusted.pem": "-----BEGIN CERTIFICATE-----\n"},
            )
            proc = _run(self.bash, root, env, "upstream", "6.12.9", "2", "current")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            targets, cfg = make_log.read_text(encoding="utf-8").splitlines(), snapshot.read_text(encoding="utf-8")
        self.assertEqual(targets, ["target:olddefconfig", "target:bzImage", "target:modules"])
        self.assertIn('CONFIG_SYSTEM_TRUSTED_KEYS="certs/custom-trusted.pem"', cfg)
        self.assertIn(f'CONFIG_SYSTEM_REVOCATION_KEYS="{abs_revoked}"', cfg)
        self.assertNotIn("Clearing missing certificate path", proc.stdout)

    def test_current_seeds_the_config_read_by_kbuild(self) -> None:
        boot = (
            'CONFIG_LOCALVERSION="-from-boot"\n'
            'CONFIG_SYSTEM_TRUSTED_KEYS="distro/not-shipped.pem"\n'
            "# CONFIG_MODULES is not set\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            for index, (output, name) in enumerate((
                ("", "board.config"),
                ("../out", ""),
                ("out", "board.config"),
                (str(base / "output"), str(base / "configs" / "board.config")),
            )):
                with self.subTest(output=output, name=name):
                    root = base / str(index)
                    env, log, snapshot = _prepare_env(root, boot_config=boot)
                    src = Path(env["WORK_DIR"]) / "linux-6.12.9"
                    if output:
                        env["KBUILD_OUTPUT"] = output
                    if name:
                        env["KCONFIG_CONFIG"] = name
                    env["EXPECTED_CONFIG"] = str((src / output / (name or ".config")).resolve())

                    proc = _run(self.bash, root, env, "upstream", "6.12.9", "2", "current")

                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertFalse((src / ".config").exists())
                    config = snapshot.read_text(encoding="utf-8")
                    self.assertIn('CONFIG_LOCALVERSION="-from-boot"', config)
                    self.assertIn('CONFIG_SYSTEM_TRUSTED_KEYS=""', config)
                    self.assertIn(f"Kernel image: {src / output}/arch/x86/boot/bzImage", proc.stdout)
                    self.assertEqual(
                        log.read_text(encoding="utf-8").splitlines(),
                        ["target:olddefconfig", "target:bzImage"],
                    )

    def test_current_rejects_a_link_instead_of_overwriting_its_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, log, _ = _prepare_env(root, boot_config="CONFIG_NET=y\n")
            saved = root / "saved"
            saved.write_bytes(b"original")
            link = root / "board.config"
            link.symlink_to(saved)
            env["KCONFIG_CONFIG"] = str(link)

            proc = _run(self.bash, root, env, "upstream", "6.12.9", "2", "current")

            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(saved.read_bytes(), b"original")
            self.assertEqual(log.read_bytes(), b"")

    def test_current_config_missing_boot_config_falls_back_to_defconfig(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env, make_log, _ = _prepare_env(root, boot_config=None)
            proc = _run(self.bash, root, env, "upstream", "6.12.9", "2", "current")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            targets = make_log.read_text(encoding="utf-8").splitlines()

        self.assertIn("Current config not found, falling back to defconfig", proc.stdout)
        self.assertEqual(targets, ["target:defconfig", "target:bzImage", "target:modules"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
