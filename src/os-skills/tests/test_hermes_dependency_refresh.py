# SPDX-License-Identifier: Apache-2.0
"""Exercise editable updates against a local Git remote without installing packages."""

import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


@unittest.skipUnless(
    os.name == "posix" and shutil.which("git") and shutil.which("bash"), "POSIX tools"
)
class HermesDependencyRefreshTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.remote = self.root / "upstream"
        self.checkout = self.root / "working copy"
        self.calls = self.root / "calls"
        self.env = dict(
            os.environ,
            HOME=tmp.name,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_ALLOW_PROTOCOL="file",
            CALLS=str(self.calls),
            ANDROID_API_LEVEL="24",
        )
        self.remote.mkdir()
        self.git("init", "-q", "-b", "main")
        (self.remote / ".gitignore").write_text("venv/\n")
        self.publish("pyproject.toml", "[project]\ndependencies = []\n")
        self.git("clone", "-q", str(self.remote), str(self.checkout))

        # Both the shallow import and pip check still pass against old metadata.
        bin_dir = self.checkout / "venv/bin"
        bin_dir.mkdir(parents=True)
        (self.checkout / "venv/pyvenv.cfg").write_text(
            "home = /usr/bin\n", encoding="utf-8"
        )
        (bin_dir / "hermes").touch(mode=0o755)
        python = bin_dir / "python"
        python.write_text(
            "#!/bin/sh\n"
            'case "$*" in\n'
            '  "-I -c import hermes_cli"|"-I -m pip check") exit 0 ;;\n'
            '  "-m pip install -e "*) echo "$4 $5 $6 $7" >> "$CALLS"; [ "$5" = ".[termux]" ] && [ -n "${FAIL_TERMUX_EXTRA:-}" ] && exit 1 ;;\n'
            '  "-m pip install --upgrade "*)\n'
            '    [ -n "${UPGRADE_CALLS:-}" ] && echo "$*" >> "$UPGRADE_CALLS"\n'
            '    exit "${UPGRADE_FAIL:-0}" ;;\n'
            "  *) exit 10 ;;\n"
            "esac\n"
            'exit "$FAIL"\n'
        )
        python.chmod(0o755)

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.remote, env=self.env, check=True, timeout=10)

    def publish(self, name: str, contents: str) -> None:
        (self.remote / name).write_text(contents)
        self.git("add", ".")
        self.git(
            "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", name
        )

    def rerun(
        self,
        *,
        fail: bool = False,
        distro: str = "test",
        branch: str = "main",
        interrupted: bool = False,
    ) -> list[str]:
        self.calls.write_text("")
        script = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(script.endswith("\nmain"))
        harness = script.removesuffix("main") + r"""
uv() {
    [[ "$1 $2 $3" == "pip install -e" ]] || exit 11
    echo "$4" >> "$CALLS"
    return "$FAIL"
}
UV_CMD=uv
clone_repo
setup_venv
install_deps
"""
        result = subprocess.run(
            ["bash", "-s", "--", "--dir", str(self.checkout), "--branch", branch],
            input=harness,
            env=dict(self.env, FAIL=str(int(fail)), DISTRO=distro),
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if interrupted:
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertEqual(result.returncode, int(fail), result.stdout + result.stderr)
        self.assertTrue((self.checkout / "venv/bin/hermes").exists())
        self.last_result = result
        return self.calls.read_text().splitlines()

    def fail_marker_mkdir(self) -> None:
        fake_bin = self.root / "fake-bin"
        fake_bin.mkdir()
        mkdir = shutil.which("mkdir")
        self.assertIsNotNone(mkdir)
        stub = fake_bin / "mkdir"
        stub.write_text(
            "#!/bin/sh\n"
            "for arg do\n"
            '  case "$arg" in\n'
            "    venv/.hermes-deps-pending|*/venv/.hermes-deps-pending)\n"
            "      echo 'simulated marker mkdir failure' >&2; exit 1 ;;\n"
            "  esac\n"
            "done\n"
            f'exec {shlex.quote(mkdir)} "$@"\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        self.env["PATH"] = str(fake_bin) + os.pathsep + self.env["PATH"]

    def test_refresh_only_after_package_metadata_changes(self) -> None:
        self.publish("README.md", "docs\n")
        self.assertEqual(self.rerun(), [])
        self.publish("pyproject.toml", '[project]\ndependencies = ["example"]\n')
        self.assertEqual(self.rerun(), ["."])
        self.assertEqual(self.rerun(), [])

    def test_restored_manifest_refreshes_once_and_again_when_reverted(self) -> None:
        manifest = self.checkout / "pyproject.toml"
        manifest.write_text('[project]\ndependencies = ["local"]\n')
        self.git("-C", str(self.checkout), "add", "pyproject.toml")
        self.publish("README.md", "docs only\n")
        self.assertEqual(self.rerun(), ["."])
        self.assertIn('"local"', manifest.read_text())
        self.assertEqual(self.rerun(), [])
        self.git("-C", str(self.checkout), "restore", "--staged", "--worktree", "pyproject.toml")
        self.assertEqual(self.rerun(), ["."])
        self.assertEqual(self.rerun(), [])

    def test_failed_install_does_not_record_new_local_inputs(self) -> None:
        manifest = self.checkout / "pyproject.toml"
        manifest.write_text('[project]\ndependencies = ["one"]\n')
        self.assertEqual(self.rerun(), ["."])
        manifest.write_text('[project]\ndependencies = ["two"]\n')
        self.assertTrue(self.rerun(fail=True))
        self.assertEqual(self.rerun(), ["."])
        self.assertEqual(self.rerun(), [])

    def test_restored_termux_constraints_are_scoped_to_termux(self) -> None:
        self.publish("constraints-termux.txt", "sample==1\n")
        self.assertEqual(self.rerun(), [])
        (self.checkout / "constraints-termux.txt").write_text("sample==2\n")
        self.assertEqual(self.rerun(), [])
        self.assertTrue(self.rerun(distro="termux"))
        self.assertEqual(self.rerun(distro="termux"), [])

    def test_occupied_record_path_does_not_abort_a_refresh(self) -> None:
        record = self.checkout / "venv/.hermes-deps-inputs"
        record.mkdir()
        self.publish("pyproject.toml", '[project]\ndependencies = ["updated"]\n')
        self.assertEqual(self.rerun(), ["."])
        self.assertIn("Could not record", self.last_result.stdout + self.last_result.stderr)
        self.assertEqual(list(record.iterdir()), [])
        self.assertEqual(list(record.parent.glob(".hermes-deps-inputs.*")), [])

    def test_manifest_change_leaves_unrecognized_venv_untouched(self) -> None:
        occupied = self.checkout / "venv"
        (occupied / "bin/python").unlink()
        (occupied / "pyvenv.cfg").unlink()
        notes = occupied / "notes"
        notes.write_text("keep me")
        self.publish("pyproject.toml", '[project]\ndependencies = ["example"]\n')

        self.assertEqual(self.rerun(interrupted=True), [])
        self.assertEqual(notes.read_text(), "keep me")
        self.assertFalse((occupied / ".hermes-deps-pending").exists())

    def test_retry_failed_refresh_after_the_pull_already_succeeded(self) -> None:
        local = self.checkout / "local.txt"
        local.write_text("user changes\n")
        self.publish("pyproject.toml", '[project]\ndependencies = ["example"]\n')
        self.assertTrue(self.rerun(fail=True))
        self.assertEqual(local.read_text(), "user changes\n")
        self.assertEqual(self.rerun(), ["."])
        self.assertEqual(self.rerun(), [])
        self.assertEqual(local.read_text(), "user changes\n")

    def test_retry_after_local_changes_conflict_with_the_update(self) -> None:
        manifest = self.checkout / "pyproject.toml"
        manifest.write_text('[project]\ndependencies = ["local"]\n')
        self.publish("pyproject.toml", '[project]\ndependencies = ["incoming"]\n')
        self.assertEqual(self.rerun(interrupted=True), [])
        self.assertIn("<<<<<<<", manifest.read_text())
        self.git(
            "-C", str(self.checkout), "restore", "--source=HEAD", "--staged", "--worktree",
            "pyproject.toml",
        )
        self.assertEqual(manifest.read_text(), (self.remote / "pyproject.toml").read_text())
        self.assertEqual(self.rerun(), ["."])
        self.assertEqual(self.rerun(), [])

    def test_retry_after_checkout_succeeds_but_pull_fails(self) -> None:
        self.publish("pyproject.toml", '[project]\ndependencies = ["incoming"]\n')
        self.git("-C", str(self.checkout), "fetch", "-q", "origin")
        self.git("-C", str(self.checkout), "branch", "trial", "origin/main")
        self.assertEqual(self.rerun(branch="trial", interrupted=True), [])
        self.assertEqual(
            (self.checkout / "pyproject.toml").read_text(),
            (self.remote / "pyproject.toml").read_text(),
        )
        self.git("branch", "trial")
        self.assertEqual(self.rerun(branch="trial"), ["."])
        self.assertEqual(self.rerun(branch="trial"), [])

    def test_update_rejects_symlinked_venv_without_executing_python(self) -> None:
        for kind in ("venv", "pyvenv.cfg"):
            with self.subTest(kind=kind):
                self.setUp()
                executed = self.root / "untrusted-python-executed"
                target = self.checkout / "venv"
                external = self.root / "external-venv"
                bin_dir = external / "bin"
                bin_dir.mkdir(parents=True)
                (external / "pyvenv.cfg").write_text(
                    "home = /usr/bin\n", encoding="utf-8"
                )
                python = bin_dir / "python"
                python.write_text(
                    f"#!/bin/sh\necho called >> '{executed}'\nexit 0\n",
                    encoding="utf-8",
                )
                python.chmod(0o755)
                (bin_dir / "hermes").touch(mode=0o755)
                if kind == "venv":
                    shutil.rmtree(target)
                    target.symlink_to(external, target_is_directory=True)
                else:
                    (target / "pyvenv.cfg").unlink()
                    (target / "pyvenv.cfg").symlink_to(external / "pyvenv.cfg")
                    (target / "bin/python").unlink()
                    (target / "bin/python").symlink_to(python)
                self.publish(
                    "pyproject.toml", '[project]\ndependencies = ["example"]\n'
                )

                self.rerun(interrupted=True)

                self.assertFalse(executed.exists(), "untrusted interpreter was executed")
                self.assertFalse((target / ".hermes-deps-pending").exists())

    def test_marker_mkdir_failure_still_restores_autostash(self) -> None:
        self.fail_marker_mkdir()
        local = self.checkout / "local.txt"
        local.write_text("user changes\n", encoding="utf-8")
        self.publish("pyproject.toml", '[project]\ndependencies = ["example"]\n')

        self.assertEqual(self.rerun(), ["."])

        self.assertEqual(local.read_text(encoding="utf-8"), "user changes\n")
        self.assertFalse((self.checkout / "venv/.hermes-deps-pending").exists())
        output = self.last_result.stdout + self.last_result.stderr
        self.assertIn("Could not create dependency refresh marker", output)
        self.assertIn("simulated marker mkdir failure", output)

    def test_marker_mkdir_failure_keeps_failed_update_stash_hint(self) -> None:
        self.fail_marker_mkdir()
        self.publish("pyproject.toml", '[project]\ndependencies = ["incoming"]\n')
        self.git("-C", str(self.checkout), "fetch", "-q", "origin")
        self.git("-C", str(self.checkout), "branch", "trial", "origin/main")
        local = self.checkout / "local.txt"
        local.write_text("user changes\n", encoding="utf-8")

        self.rerun(branch="trial", interrupted=True)

        output = self.last_result.stdout + self.last_result.stderr
        self.assertIn("Could not create dependency refresh marker", output)
        self.assertIn("Update failed; your local changes are preserved in git stash.", output)
        self.assertIn("Restore manually with git stash apply --index ", output)
        self.assertFalse(local.exists())
        self.assertFalse((self.checkout / "venv/.hermes-deps-pending").exists())

    def test_termux_uses_its_constraints(self) -> None:
        self.publish("constraints-termux.txt", "example==1\n")
        self.assertEqual(self.rerun(distro="termux"), ["-e .[termux] -c constraints-termux.txt"])
        self.assertEqual(self.rerun(distro="termux"), [])

    def test_termux_base_fallback_is_retried_on_rerun(self) -> None:
        # The .[termux] install fails and only the base package lands. That
        # degraded install must not be recorded as satisfying the inputs:
        # fixing the cause and rerunning has to retry the extras.
        self.publish("constraints-termux.txt", "example==1\n")
        self.env["FAIL_TERMUX_EXTRA"] = "1"
        self.assertEqual(
            self.rerun(distro="termux"),
            [
                "-e .[termux] -c constraints-termux.txt",
                "-e . -c constraints-termux.txt",
            ],
        )
        del self.env["FAIL_TERMUX_EXTRA"]
        self.assertEqual(
            self.rerun(distro="termux"), ["-e .[termux] -c constraints-termux.txt"]
        )
        self.assertEqual(self.rerun(distro="termux"), [])

    def test_pip_upgrade_failure_keeps_mirror_fallback_and_pending_marker(self) -> None:
        upgrade_log = self.root / "upgrade-calls"
        self.publish("pyproject.toml", '[project]\ndependencies = ["example"]\n')
        self.env.update(UPGRADE_CALLS=str(upgrade_log), UPGRADE_FAIL="1")
        script = SCRIPT.read_text(encoding="utf-8").rstrip().removesuffix("main")
        harness = script + "uv() { return 1; }\nUV_CMD=uv\nclone_repo\nsetup_venv\ninstall_deps\n"
        mirror, pending = "https://mirrors.aliyun.com/pypi/simple/", self.checkout / "venv/.hermes-deps-pending"
        for pip_fail in ("1", "0"):
            self.calls.write_text("")
            upgrade_log.write_text("")
            result = subprocess.run(
                ["bash", "-s", "--", "--dir", str(self.checkout), "--branch", "main"],
                input=harness, env=dict(self.env, FAIL=pip_fail, DISTRO="test"),
                cwd=self.root, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, int(pip_fail), result.stdout + result.stderr)
            self.assertIn(f"-i {mirror}", upgrade_log.read_text())
            self.assertIn("Could not upgrade pip/setuptools/wheel", result.stdout + result.stderr)
            self.assertEqual(pending.exists(), pip_fail == "1")
            expected = [f"-e . -i {mirror}"] * (2 if pip_fail == "1" else 1)
            self.assertEqual(self.calls.read_text().splitlines(), expected)

    def test_termux_pip_upgrade_failure_still_installs_with_constraints(self) -> None:
        upgrade_log = self.root / "upgrade-termux-calls"
        self.publish("constraints-termux.txt", "example==1\n")
        self.env.update(UPGRADE_CALLS=str(upgrade_log), UPGRADE_FAIL="1")
        self.assertEqual(self.rerun(distro="termux"), ["-e .[termux] -c constraints-termux.txt"])
        self.assertNotIn("mirrors.aliyun.com", upgrade_log.read_text())
