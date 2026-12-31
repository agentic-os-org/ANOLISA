#!/usr/bin/env python3
"""Exercise RPM file ownership with fake binaries, without compiling or installing."""

import fnmatch
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "packaging/rpm/cosh-ng.spec.in"
PORTABLE_SPEC = ROOT / "packaging/rpm/cosh-ng-portable.spec.in"
SECTION = re.compile(
    r"^%(?:package|description|prep|build|install|files|pre|preun|post|postun|posttrans|changelog)(?:\s|$)",
    re.MULTILINE,
)


def section(source: str, header: str) -> str:
    """Read one exact RPM section while preserving scriptlet macro calls."""
    body = source.split(header + "\n", 1)[1]
    match = SECTION.search(body)
    return body[: match.start()] if match else body


def expand(source: str, macros: dict[str, str]) -> str:
    """Expand only the path macros used by the fixture's install recipe."""
    source = re.sub(
        r"(?ms)^%if %\{with login_lifecycle\}\n(.*?)^%endif\n",
        lambda match: match[1] if macros.get("with login_lifecycle") == "1" else "",
        source,
    )
    for _ in range(8):
        updated = re.sub(r"%\{([^}]+)\}", lambda m: macros.get(m[1], m[0]), source)
        if updated == source:
            break
        source = updated
    return source.replace("%%", "%")


def file_entries(source: str, header: str, macros: dict[str, str]) -> list[tuple[str, bool]]:
    """List explicit ownership patterns and recursive directory entries."""
    entries: list[tuple[str, bool]] = []
    for line in section(source, header).splitlines():
        line = expand(line.strip(), macros)
        if not line or line.startswith("#"):
            continue
        path = line.rsplit(None, 1)[-1]
        if path.startswith("/"):
            entries.append((path, "%dir" not in line and path.endswith("/")))
    return entries


class RpmPackageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.source = SPEC.read_text()

    def test_single_package_owns_runtime_lifecycle(self) -> None:
        meta = section(self.source, "Name:           cosh-ng").split("%description", 1)[0]
        self.assertIn("Provides:       anolisa-component(cosh-ng)", meta)
        self.assertIn("%bcond_without login_lifecycle", self.source)
        self.assertNotIn("%package ", self.source)
        self.assertNotIn("Requires:       %{name}-", meta)
        self.assertNotIn("Conflicts:      %{name}", meta)
        self.assertNotIn("Obsoletes:", self.source)
        self.assertRegex(self.source, r"(?m)^%define anolis_release 1$")
        for header in ("%preun", "%post -p <lua>", "%postun", "%posttrans"):
            self.assertIn(header + "\n", self.source)
        self.assertIn('if [ "$1" -eq 0 ]; then', section(self.source, "%preun"))

    def test_install_recipe_owns_every_file_once(self) -> None:
        for custom, enabled in ((False, True), (True, True), (False, False), (True, False)):
            with (
                self.subTest(custom_roles=custom, lifecycle=enabled),
                tempfile.TemporaryDirectory() as temporary,
            ):
                work = Path(temporary)
                source = work / "source"
                source.mkdir()
                stage = work / "buildroot"
                for relative in (
                    "LICENSE",
                    "README.md",
                    "packaging/payload.sh",
                    "packaging/login/login-preflight",
                    "packaging/login/login-capability.json",
                    "packaging/bash/cosh-integration.bash",
                    "packaging/systemd/cosh-gateway@.service.in",
                    "skills/manage-task-checkpoints/SKILL.md",
                ):
                    target = source / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(ROOT / relative, target)
                binaries = source / "target/release"
                binaries.mkdir(parents=True)
                for name in ("cosh-cli", "cosh-core", "cosh-gateway", "cosh-shell"):
                    binary = binaries / name
                    binary.write_text("#!/bin/sh\nexit 0\n")
                    binary.chmod(0o755)
                macros = {
                    "name": "cosh-ng",
                    "with login_lifecycle": "1" if enabled else "0",
                    "buildroot": str(stage),
                    "_bindir": "/usr/bin",
                    "_docdir": "/usr/share/doc",
                    "_libexecdir": "/usr/libexec",
                    "_datadir": "/usr/share",
                    "_unitdir": "/usr/lib/systemd/system",
                    "_libexecdir_cosh": (
                        "/opt/cosh/runtime" if custom else "/usr/libexec/anolisa/cosh-ng"
                    ),
                    "_skilldir_cosh": "/opt/cosh/skills" if custom else "/usr/share/anolisa/skills",
                }
                subprocess.run(
                    ["bash", "-e", "-c", expand(section(self.source, "%install"), macros)],
                    cwd=source,
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                ownership = file_entries(self.source, "%files", macros)
                files = [p for p in stage.rglob("*") if p.is_symlink() or p.is_file()]
                self.assertFalse((stage / "usr/bin/cosh-switch").exists())
                self.assertEqual(len(files), 13 if enabled else 12)
                proof = stage / "usr/share/cosh/login-capability.json"
                self.assertEqual(proof.is_file(), enabled)
                if enabled:
                    self.assertEqual(proof.stat().st_mode & 0o777, 0o644)
                self.assertFalse((stage / "etc/profile.d").exists())
                self.assertFalse((stage / "etc/bashrc").exists())
                for path in files:
                    installed = "/" + str(path.relative_to(stage))
                    matches = sum(
                        (
                            installed.startswith(pattern)
                            if recursive
                            else fnmatch.fnmatchcase(installed, pattern)
                        )
                        for pattern, recursive in ownership
                    )
                    self.assertEqual(matches, 1, installed)
                self.assertFalse((stage / "usr/share/anolisa/components").exists())
                unit = stage / "usr/lib/systemd/system/cosh-gateway@.service"
                self.assertIn(macros["_libexecdir_cosh"] + "/cosh-gateway", unit.read_text())
                self.assertEqual(
                    os.readlink(stage / "usr/bin/cosh"), macros["_libexecdir_cosh"] + "/cosh-shell"
                )
                preflight = stage / "usr/libexec/cosh/login-preflight"
                self.assertIn(macros["_libexecdir_cosh"] + "/cosh-shell", preflight.read_text())
                resources = stage / macros["_libexecdir_cosh"].lstrip("/") / "resources.conf"
                self.assertEqual(
                    resources.read_text().splitlines(),
                    [
                        "profile=system",
                        "skill_dir=" + macros["_skilldir_cosh"],
                        "extension_dir=/usr/share/anolisa/extensions",
                    ],
                )
                self.assertEqual(resources.stat().st_mode & 0o777, 0o644)

    @unittest.skipUnless(
        shutil.which("rpmspec"), "rpmspec is unavailable; fixture inventory is still checked"
    )
    def test_rpmspec_declares_one_binary_package(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            spec = Path(temporary) / "cosh-ng.spec"
            spec.write_text(self.source.replace("@VERSION@", "9.8.7"))
            result = subprocess.run(
                [
                    "rpmspec",
                    "-q",
                    "--rpms",
                    "--qf",
                    "%{NAME}\n",
                    "--define",
                    "_unitdir /usr/lib/systemd/system",
                    "--define",
                    "systemd_preun() %{nil}",
                    str(spec),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.stdout.splitlines(), ["cosh-ng"])
            for enabled in (True, False):
                command = ["rpmspec", "-q", "--rpms", "--provides"]
                if not enabled:
                    command.extend(["--without", "login_lifecycle"])
                command.extend(
                    [
                        "--define", "_unitdir /usr/lib/systemd/system",
                        "--define", "systemd_preun() %{nil}", str(spec),
                    ]
                )
                provides = subprocess.run(
                    command, check=True, capture_output=True, text=True, timeout=30,
                ).stdout.splitlines()
                self.assertEqual("cosh-login-lifecycle-v1" in provides, enabled)


class PortableRpmTests(unittest.TestCase):
    def test_preun_guards_final_erase(self) -> None:
        runtime = "/usr/libexec/anolisa/cosh-ng"
        scriptlet = expand(
            section(PORTABLE_SPEC.read_text(), "%preun"),
            {"_bindir": "/usr/bin", "cosh_libexec": runtime},
        )
        scriptlet = scriptlet.replace("/usr/bin/getent", '"$COSH_TEST_TOOLS/getent"')
        scriptlet = scriptlet.replace("/usr/bin/awk", '"$COSH_TEST_TOOLS/awk"')
        cases = (
            ("public launcher", "0", "/usr/bin/cosh", "0", "0", 1),
            ("bin alias", "0", "/bin/cosh", "0", "0", 1),
            ("private binary", "0", f"{runtime}/cosh-shell", "0", "0", 1),
            ("ordinary shell", "0", "/bin/bash", "0", "0", 0),
            ("similar path", "0", "/usr/bin/cosh-other", "0", "0", 0),
            ("upgrade with active Cosh account", "1", "/usr/bin/cosh", "0", "0", 0),
            ("account lookup fails", "0", "/bin/bash", "2", "0", 1),
            ("account parsing fails", "0", "/bin/bash", "0", "2", 1),
        )
        with tempfile.TemporaryDirectory() as temporary:
            tools = Path(temporary)
            scripts = {
                "getent": 'test "$*" = passwd || exit 64\n'
                'printf "%s\\n" "$COSH_TEST_PASSWD"\n'
                'exit "$COSH_TEST_GETENT_STATUS"\n',
                "awk": 'test "$COSH_TEST_AWK_STATUS" = 0 || exit "$COSH_TEST_AWK_STATUS"\n'
                'exec /usr/bin/awk "$@"\n',
            }
            for name, body in scripts.items():
                helper = tools / name
                helper.write_text("#!/bin/sh\n" + body)
                helper.chmod(0o755)
            for label, remaining, shell, getent_status, awk_status, expected in cases:
                with self.subTest(case=label):
                    result = subprocess.run(
                        ["/bin/sh", "-c", scriptlet, "portable-preun", remaining],
                        env={
                            **os.environ,
                            "COSH_TEST_TOOLS": temporary,
                            "COSH_TEST_PASSWD": f"user:x:1000:1000:User:/home/user:{shell}",
                            "COSH_TEST_GETENT_STATUS": getent_status,
                            "COSH_TEST_AWK_STATUS": awk_status,
                        },
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)

    def test_build_uses_workspace_version_and_actual_rpm_filename(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            result, files = self.run_builder(Path(temporary), "GLIBC_2.17")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                sorted(path.name for path in files),
                ["cosh-ng-portable-9.8.7.tar.gz", "custom-build.rpm"],
            )
            archive = next(path for path in files if path.suffix == ".gz")
            with tarfile.open(archive) as packaged_source:
                root = "cosh-ng-portable-9.8.7/"
                self.assertIn(root + "Cargo.toml", packaged_source.getnames())
                self.assertNotIn(root + "packaging/.env.local", packaged_source.getnames())

    def test_build_rejects_rpm_requiring_newer_glibc(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            result, files = self.run_builder(
                Path(temporary), "GLIBC_2.28", "x86_64/cosh-ng-portable-0.30.3-6.x86_64.rpm"
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("GLIBC_2.28", result.stderr)
            self.assertEqual(files, [])

    def run_builder(
        self, work: Path, glibc: str, rpm_path: str = "relabelled/custom-build.rpm"
    ) -> tuple[subprocess.CompletedProcess[str], list[Path]]:
        tar = shutil.which("gtar") or shutil.which("tar")
        if not tar or "GNU tar" not in subprocess.run(
            [tar, "--version"], capture_output=True, text=True, check=True
        ).stdout:
            self.skipTest("GNU tar is required for the source archive fixture")
        source = work / "source"
        tools = work / "bin"
        output = work / "output"
        tools.mkdir()
        (source / "packaging/rpm").mkdir(parents=True)
        (source / "crates").mkdir()
        (source / ".cargo").mkdir()
        for name in (".cargo/config.toml", "Cargo.lock", "LICENSE", "Makefile", "rust-toolchain.toml"):
            (source / name).touch()
        (source / "Cargo.toml").write_text(
            '[workspace.package]\nversion = "9.8.7"\n[workspace.dependencies]\n'
        )
        (source / "packaging/.env.local").touch()
        rpm_dir = ROOT / "packaging/rpm"
        shutil.copyfile(rpm_dir / "build-portable.sh", source / "packaging/rpm/build-portable.sh")
        for spec in rpm_dir.glob("cosh-ng-portable.spec*"):
            shutil.copyfile(spec, source / "packaging/rpm" / spec.name)
        (tools / "tar").symlink_to(tar)
        scripts = {
            "uname": 'case "$1" in -m) echo x86_64 ;; -s) echo Linux ;; esac',
            "getconf": "echo glibc 2.17",
            "gcc": "exit 0",
            "rustc": "exit 0",
            "cargo": "exit 0",
            "rpm": f"echo 'libc.so.6({glibc})(64bit)'",
            "rpmspec": r"""
for spec; do :; done
awk '/^Name:/ {name=$2} /^Version:/ {version=$2}
    END {print name "-" version}' "$spec"
""",
            "rpmbuild": r"""
for arg; do
    case "$arg" in '_topdir '*) topdir=${arg#_topdir } ;; esac
done
""" + f'\nrpm="$topdir/RPMS/{rpm_path}"\n'
            + 'mkdir -p "$(dirname "$rpm")"\ntouch "$rpm"\n',
        }
        for name, body in scripts.items():
            script = tools / name
            script.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
            script.chmod(0o755)
        result = subprocess.run(
            ["bash", str(source / "packaging/rpm/build-portable.sh"), str(output)],
            env={**os.environ, "PATH": str(tools) + os.pathsep + os.environ["PATH"]},
            capture_output=True,
            text=True,
            timeout=30,
        )
        return result, list(output.iterdir()) if output.exists() else []

    def test_install_payload_excludes_gateway_and_managed_login(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            stage = source / "buildroot"
            target = "aarch64-unknown-linux-gnu"
            runtime = "/usr/libexec/anolisa/cosh-ng"
            shutil.copytree(ROOT / "packaging", source / "packaging")
            binaries = source / f"target/{target}/release"
            binaries.mkdir(parents=True)
            for name in ("cosh-cli", "cosh-core", "cosh-shell"):
                (binaries / name).touch()
            spec = PORTABLE_SPEC.read_text()
            macros = {
                "buildroot": str(stage),
                "rust_target": target,
                "_bindir": "/usr/bin",
                "_libexecdir": "/usr/libexec",
                "cosh_libexec": runtime,
                "cosh_share": "/usr/share/anolisa",
            }
            subprocess.run(
                ["bash", "-e", "-c", expand(section(spec, "%install"), macros)],
                cwd=source,
                env={**os.environ, "CARGO_TARGET_DIR": "target"},
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            paths = {
                "/" + str(path.relative_to(stage))
                for path in stage.rglob("*")
                if path.is_file() or path.is_symlink()
            }
            self.assertEqual(
                paths,
                {"/usr/bin/cosh", "/usr/bin/cosh-cli"}
                | {
                    f"{runtime}/{name}"
                    for name in ("cosh-core", "cosh-shell", "cosh-integration.bash", "resources.conf")
                },
            )
            ownership = file_entries(spec, "%files", macros)
            self.assertTrue(all(ownership.count((path, False)) == 1 for path in paths))
            self.assertEqual(os.readlink(stage / "usr/bin/cosh"), f"{runtime}/cosh-shell")
            self.assertIn("Conflicts:      cosh-ng", spec)
            self.assertIn("Conflicts:      copilot-shell", spec)
            self.assertNotIn("Provides:", spec)


if __name__ == "__main__":
    unittest.main()
