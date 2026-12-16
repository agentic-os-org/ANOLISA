"""Keep independent delivery in maintainer Make targets and test its CI command wiring."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import textwrap
import unittest

from test_ci_checks import AW, GateFixture


class PackageSelectionTests(GateFixture):
    def test_native_checkout_includes_provider_manifests_and_sdk_header(self) -> None:
        workflow = (AW.parents[1] / ".github/workflows/aw-integration.yml").read_text()
        native = workflow.split("\n  native:\n", 1)[1].split("\n  resident-image:\n", 1)[0]
        checkout = native.split("sparse-checkout: |\n", 1)[1].split("\n      - ", 1)[0]
        paths = {Path(line.strip()) for line in checkout.splitlines() if line.strip()}
        for name in (
            "providers/agent-sec-core/capabilities.json",
            "providers/agent-sec-core/include/tid_session_abi.h",
            "providers/tokenless/capabilities.json",
        ):
            self.assertTrue(paths.intersection(Path(name).parents), name)

    def test_delivery_uses_maintainer_make_targets(self) -> None:
        workflow = (AW.parents[1] / ".github/workflows/aw-integration.yml").read_text()
        step = workflow.split(
            "      - name: Test installer and build independent artifacts\n", 1
        )[1]
        step = step.split("      - name: Stage the same build for native acceptance\n", 1)[0]
        script = textwrap.dedent(step.split("        run: |\n", 1)[1])
        binary = self.root / "bin"
        binary.mkdir()
        git = binary / "git"
        git.write_text("#!/bin/sh\nexit 0\n")
        git.chmod(0o700)
        cargo = binary / "cargo"
        cargo.write_text(
            "#!/bin/sh\n"
            'printf \'%s\\000\' "$@" >> "$AW_PACKAGE_COMMANDS"\n'
            'printf \'\\000\' >> "$AW_PACKAGE_COMMANDS"\n'
        )
        cargo.chmod(0o700)
        make = binary / "make"
        make.write_text(
            "#!/bin/sh\n"
            "printf 'make\\000' >> \"$AW_PACKAGE_COMMANDS\"\n"
            "printf '%s\\000' \"$@\" >> \"$AW_PACKAGE_COMMANDS\"\n"
            "printf '\\000' >> \"$AW_PACKAGE_COMMANDS\"\n"
        )
        make.chmod(0o700)
        capture = self.root / "commands"
        output = self.root / "package output"
        evidence = output / "test-evidence"
        evidence.mkdir(parents=True)
        provenance = self.root / "src/aw/target/rtk-provenance.json"
        provenance.parent.mkdir(parents=True)
        provenance.write_text("{}")
        (binary / "cp").symlink_to(shutil.which("cp"))
        release = (AW.parents[1] / ".github/workflows/aw-release.yml").read_text()
        self.assertIn("release_version: ${{ needs.candidate.outputs.version }}", release)
        self.assertIn("RELEASE_VERSION: ${{ inputs.release_version }}", step)
        for version in ("", "3.2.1"):
            with self.subTest(release_version=version):
                capture.write_bytes(b"")
                subprocess.run(
                    ["/bin/sh", "-eu", "-c", script],
                    cwd=self.root,
                    env={
                        "PATH": str(binary),
                        "GITHUB_WORKSPACE": str(self.root / "container workspace"),
                        "AW_PACKAGE_DIR": str(output),
                        "AW_PACKAGE_COMMANDS": str(capture),
                        "RELEASE_VERSION": version,
                    },
                    check=True,
                    timeout=10,
                )
                commands = [
                    row.decode().split("\0") for row in capture.read_bytes().split(b"\0\0") if row
                ]
                version_args = [f"VERSION={version}"] if version else []
                self.assertEqual(commands, [
                    ["make", "-C", "distribution", "test-aw-packages"],
                    ["make", "-C", "distribution", "aw-packages", *version_args,
                     "OUTPUT=" + str(output / "packages"), "COMPONENTS=core sec-core tokenless ws-ckpt"],
                    ["make", "-C", "distribution", "aw-integration-backends",
                     "BACKENDS=sec-core tokenless ws-ckpt"],
                ])
                self.assertFalse(any("packages_pty" in command for command in commands))
                self.assertEqual((evidence / provenance.name).read_text(), "{}")

    def test_python_free_installer_precedes_python_enabled_make_builds(self) -> None:
        workflow = (AW.parents[1] / ".github/workflows/aw-integration.yml").read_text()
        name = "      - name: Test installer without Python\n"
        stage = workflow.split(name, 1)[1].split("      - name:", 1)[0]
        script = textwrap.dedent(stage.split("        run: |\n", 1)[1])
        self.assertLess(workflow.index(name), workflow.index("- name: Install packaging prerequisite"))
        self.assertLess(
            workflow.index("- name: Install packaging prerequisite"),
            workflow.index("- name: Test installer and build independent artifacts"),
        )
        prerequisites = workflow.split("- name: Install build prerequisites", 1)[1]
        self.assertNotIn("python3", prerequisites.split("- uses:", 1)[0])
        binary = self.root / "bin"
        binary.mkdir()
        (binary / "bash").symlink_to(shutil.which("bash"))
        capture = self.root / "commands"
        for command in ("git", "cargo"):
            executable = binary / command
            executable.write_text(
                "#!/bin/sh\nexit 0\n" if command == "git" else
                '#!/bin/sh\nprintf "%s\\n" "$*" >> "$AW_PACKAGE_COMMANDS"\n'
            )
            executable.chmod(0o700)
        helper = self.root / "src/aw/scripts/check_packages.sh"
        helper.parent.mkdir(parents=True)
        # The real bounded helper is exercised by PackageEvidenceTests on Linux.
        helper.write_text('#!/bin/sh\ncargo fixture-installer-gate "$1"\n')
        output = self.root / "package output"
        environment = {
            "PATH": str(binary), "GITHUB_WORKSPACE": str(self.root),
            "AW_PACKAGE_DIR": str(output), "AW_PACKAGE_COMMANDS": str(capture),
        }
        subprocess.run(
            ["/bin/sh", "-eu", "-c", script], cwd=self.root, env=environment,
            check=True, timeout=10,
        )
        self.assertIn("fixture-installer-gate " + str(output / "test-evidence"), capture.read_text())
        # Installing Python before this stage must fail before Cargo can run.
        python = binary / "python3"
        python.write_text("#!/bin/sh\nexit 0\n")
        python.chmod(0o700)
        before = capture.read_bytes()
        result = subprocess.run(
            ["/bin/sh", "-eu", "-c", script],
            cwd=self.root,
            env=environment,
            capture_output=True, text=True, timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Python-free environment", result.stderr)
        self.assertEqual(capture.read_bytes(), before)

    def test_terminal_target_remains_required_in_the_python_enabled_gate(self) -> None:
        matrix = json.loads((AW / "tests/regression-matrix.json").read_text())
        target = "aw-cli/test/packages_pty"
        self.assertIn(target, matrix["required_targets"])
        self.assertNotIn(target, matrix["opt_in_targets"])


class WsCkptCleanupTests(GateFixture):
    def test_fixture_deletion_requires_successful_teardown_and_mount_check(self) -> None:
        script = (AW.parents[1] / "providers/ws-ckpt/tests/btrfs-integration.sh").read_text()
        cleanup = script.split("\ncleanup() {\n", 1)[1].split("\ntrap cleanup EXIT\n", 1)[0]
        harness = textwrap.dedent("""
            set -euo pipefail
            root=$1
            mode=$2
            loop=/dev/test-loop
            daemon=
            btrfs_mounted=true
            private_state=true
            private_etc=true
            umount() {
                case "$mode:$1" in
                    btrfs_unmount:-R | state_unmount:/var/lib | etc_unmount:/etc) return 1 ;;
                esac
            }
            losetup() { test "$mode" != loop_detach; }
            findmnt() {
                case "$mode" in
                    bad_query) return 1 ;;
                    root_mount) printf '%s\\n' "$root" ;;
                    child_mount) printf '%s\\n' "$root/workspace" ;;
                    *) printf '%s\\n' "$root-other/workspace" ;;
                esac
            }
        """)
        cases = (
            ("success", 0, 0), ("test_failed", 17, 17),
            ("btrfs_unmount", 0, 1), ("state_unmount", 0, 1),
            ("etc_unmount", 0, 1), ("loop_detach", 0, 1),
            ("bad_query", 0, 1), ("root_mount", 0, 1), ("child_mount", 0, 1),
        )
        command = harness + "cleanup() {\n" + cleanup + '\ntrap cleanup EXIT\nexit "$3"'
        for mode, original, expected in cases:
            with self.subTest(mode=mode):
                fixture = self.root / mode
                fixture.mkdir()
                sentinel = fixture / "sentinel"
                sentinel.write_text("fixture data")
                result = subprocess.run(
                    ["bash", "-c", command, "fixture-test", str(fixture), mode, str(original)],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, expected, result.stderr)
                if expected == 1:
                    self.assertTrue(sentinel.is_file(), result.stderr)
                    self.assertEqual(sentinel.read_text(), "fixture data")
                    self.assertIn(str(fixture), result.stderr)
                else:
                    self.assertFalse(fixture.exists())


@unittest.skipUnless(sys.platform == "linux", "cgroup and GNU timeout evidence requires Linux")
class PackageEvidenceTests(GateFixture):
    def setUp(self) -> None:
        super().setUp()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.output = self.root / "evidence"
        self.calls = self.root / "calls"
        self.environment = {
            **os.environ, "PATH": str(self.bin) + ":" + os.environ["PATH"],
            "PACKAGE_CALLS": str(self.calls),
        }

    def executable(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text("#!/bin/bash\nset -eu\n" + body)
        path.chmod(0o700)

    def run_gate(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(AW / "scripts/check_packages.sh"), str(self.output)],
            cwd=AW.parents[1], env=self.environment, capture_output=True, text=True, timeout=15,
        )

    def test_failed_cargo_retains_diagnostics_and_stops_following_suite(self) -> None:
        self.executable("cargo", 'echo "$*" >> "$PACKAGE_CALLS"\necho fixture-failure\nexit 37\n')
        result = self.run_gate()
        self.assertEqual(result.returncode, 37, result.stderr)
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)
        self.assertIn("fixture-failure", (self.output / "package.log").read_text())
        self.assertIn("exit_code=37", (self.output / "package-command.log").read_text())
        for phase in ("before", "after"):
            self.assertTrue((self.output / f"package-{phase}.log").stat().st_size)
        self.assertFalse((self.output / "cli-command.log").exists())

    def test_success_runs_both_suites_and_log_failure_remains_failure(self) -> None:
        self.executable("cargo", 'echo "$*" >> "$PACKAGE_CALLS"\necho fixture-success\n')
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls.read_text().splitlines()
        self.assertEqual(len(calls), 2)
        self.assertTrue(all("--test-threads=2" in call for call in calls))
        self.assertIn("--test packages -- --test-threads=2 --show-output", calls[1])
        self.assertIn("exit_code=0", (self.output / "cli-command.log").read_text())
        (self.output / "package.log").unlink()
        (self.output / "package.log").mkdir()
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.calls.read_text().splitlines()), 3)

    def test_expired_deadline_fails_and_reaps_the_owned_command(self) -> None:
        pid = self.root / "pid"
        self.environment["PACKAGE_PID"] = str(pid)
        self.executable("cargo", 'echo "$*" >> "$PACKAGE_CALLS"\necho $$ > "$PACKAGE_PID"\nexec sleep 60\n')
        self.executable(
            "timeout",
            'test "$1" = --signal=INT\ntest "$2" = --kill-after=15s\ntest "$3" = 600\n'
            'shift 3\nexec /usr/bin/timeout --signal=INT --kill-after=1s 1 "$@"\n',
        )
        result = self.run_gate()
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertIn("exit_code=124", (self.output / "package-command.log").read_text())
        self.assertFalse(Path("/proc", pid.read_text().strip()).exists())
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)


class UnavailableMetricTests(PackageEvidenceTests):
    def setUp(self) -> None:
        super().setUp()
        self.executable(
            "cat",
            'if test "$1" = /sys/fs/cgroup/cpu.pressure; then\n'
            '  echo "cat: $1: Operation not supported" >&2\n'
            '  exit 1\nfi\nexec /bin/cat "$@"\n',
        )

    def run_gate(self) -> subprocess.CompletedProcess[str]:
        result = super().run_gate()
        for phase in ("before", "after"):
            snapshot = (self.output / f"package-{phase}.log").read_text()
            self.assertIn("unavailable (exit_code=1)", snapshot)
            self.assertIn("/sys/fs/cgroup/cpu.pressure: Operation not supported", snapshot)
        return result


if __name__ == "__main__":
    unittest.main()
