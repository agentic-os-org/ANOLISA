#!/usr/bin/env python3
"""Exercise receipt-driven PATH cleanup with isolated npm installations."""

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

UNINSTALLER = Path(__file__).resolve().parents[1] / "scripts/uninstall.sh"
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
USER_RC = b"# User settings before\nexport FIXTURE_USER_VALUE=kept\n"
USER_RC_END = b"# User settings after\n"
PAYLOAD = """#!/bin/sh
printf '%s\\n' "$*" >> "$FIXTURE_CLI_LOG"
printf 'tokenless fixture\\n'
"""
NPM = """#!/bin/sh
[ "$#" -eq 5 ] && [ "$1" = uninstall ] && [ "$2" = -g ] &&
    [ "$3" = anolisa-tokenless ] && [ "$4" = --prefix ] &&
    [ "$5" = "$FIXTURE_NPM_PREFIX" ] || exit 64
printf '%s\\n' "$*" >> "$FIXTURE_NPM_LOG"
case "$FIXTURE_NPM_MODE" in
    refuse) exit 42 ;;
    partial) rm -f "$FIXTURE_NPM_PREFIX/lib/node_modules/anolisa-tokenless/bin/tokenless"; exit 42 ;;
    success)
        rm -rf "$FIXTURE_NPM_PREFIX/lib/node_modules/anolisa-tokenless"
        rm -f "$FIXTURE_NPM_PREFIX/bin/tokenless" "$FIXTURE_NPM_PREFIX/bin/rtk"
        ;;
    *) exit 65 ;;
esac
"""


def write_executable(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)


def snapshot(root: Path) -> dict[str, tuple[int, str | bytes | None]]:
    result = {}
    for path in root.rglob("*"):
        contents = (
            os.readlink(path)
            if path.is_symlink()
            else path.read_bytes() if path.is_file() else None
        )
        result[str(path.relative_to(root))] = (path.lstat().st_mode, contents)
    return result


class InstallFixture:
    def __init__(self, root: Path, layout: str) -> None:
        self.root = root
        self.home = root / "home"
        self.prefix = self.home / (".local" if layout == "overlap" else ".npm-global")
        self.install_dir = self.home / ".local/bin"
        self.package = self.prefix / "lib/node_modules/anolisa-tokenless"
        self.payload = self.package / "bin/tokenless"
        self.cli = self.install_dir / "tokenless"
        self.launchers = {self.cli, self.prefix / "bin/tokenless"}
        self.rc = self.home / ".bashrc"
        self.receipt = self.home / ".local/share/tokenless/install-receipt"
        self.tools = root / "tools"
        self.npm_log = root / "npm-calls"
        self.cli_log = root / "cli-calls"
        self.runtime = self.home / ".tokenless"
        self.owner = "curl-installer:fixture"
        write_executable(self.payload, PAYLOAD)
        (self.package / ".tokenless-owner").write_text(self.owner + "\n")
        for launcher in self.launchers:
            launcher.parent.mkdir(parents=True, exist_ok=True)
            launcher.symlink_to(self.payload)
        self.rc_bytes = (
            USER_RC
            + f'# Added by tokenless installer\nexport PATH="{self.install_dir}:$PATH"\n'.encode()
            + USER_RC_END
        )
        self.rc.write_bytes(self.rc_bytes)
        self.write_receipt([self.cli])
        self.runtime.mkdir()
        (self.runtime / "stats.db").write_bytes(b"fixture statistics")
        (self.runtime / "stash.db").write_bytes(b"fixture stash")
        self.tools.mkdir()
        # Never expose a host npm, including one installed in /usr/bin.
        for name in (
            "awk",
            "basename",
            "bash",
            "cat",
            "cut",
            "dirname",
            "grep",
            "head",
            "ls",
            "readlink",
            "rm",
            "rmdir",
            "sed",
        ):
            self.add_tool(name)
        digest_tool = next(
            (
                name
                for name in ("sha256sum", "shasum")
                if shutil.which(name, path=SYSTEM_PATH)
            ),
            None,
        )
        if digest_tool is None:
            raise RuntimeError("A system sha256sum or shasum is required")
        self.add_tool(digest_tool)
        self.env = {
            "HOME": str(self.home),
            "PATH": str(self.tools),
            "LC_ALL": "C",
            "FIXTURE_NPM_PREFIX": str(self.prefix),
            "FIXTURE_NPM_LOG": str(self.npm_log),
            "FIXTURE_NPM_MODE": "refuse",
            "FIXTURE_CLI_LOG": str(self.cli_log),
        }
        self.enable_npm()

    def add_tool(self, name: str) -> None:
        executable = shutil.which(name, path=SYSTEM_PATH)
        if executable is None:
            raise RuntimeError(f"Required system utility missing: {name}")
        (self.tools / name).symlink_to(executable)

    def enable_npm(self) -> None:
        write_executable(self.tools / "npm", NPM)

    def write_receipt(self, files: list[Path]) -> None:
        fields = [
            "schema=3",
            "install_id=fixture",
            "method=npm",
            "version=9.9.9",
            f"install_dir={self.install_dir}",
            f"npm_prefix={self.prefix}",
            f"npm_pkg_owner={self.owner}",
            f"path_rc_file={self.rc}",
        ]
        for path in files:
            fields.extend(
                [
                    f"file={path}",
                    f"file_digest={hashlib.sha256(path.read_bytes()).hexdigest()}",
                    f"file_target={path.resolve()}",
                ]
            )
        self.receipt.parent.mkdir(parents=True, exist_ok=True)
        self.receipt.write_text("\n".join(fields) + "\n", encoding="utf-8")

    def uninstall(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", str(UNINSTALLER), *args],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )

    def lookup(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "/bin/bash",
                "--noprofile",
                "--norc",
                "-c",
                '. "$HOME/.bashrc"; command -v tokenless && tokenless --version',
            ],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )


class UninstallPathTests(unittest.TestCase):
    def setUp(self) -> None:
        sandbox = tempfile.TemporaryDirectory(prefix="tokenless-uninstall-path-")
        self.addCleanup(sandbox.cleanup)
        # Resolve macOS /var aliases to match the uninstaller's ownership checks.
        self.root = Path(sandbox.name).resolve()

    def assert_resolves(self, fixture: InstallFixture) -> None:
        result = fixture.lookup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(), [str(fixture.cli), "tokenless fixture"]
        )

    def assert_runtime_kept(self, fixture: InstallFixture) -> None:
        self.assertEqual(
            (fixture.runtime / "stats.db").read_bytes(), b"fixture statistics"
        )
        self.assertEqual((fixture.runtime / "stash.db").read_bytes(), b"fixture stash")

    def test_npm_interruptions_keep_working_path_until_successful_retry(self) -> None:
        for layout in ("overlap", "separate"):
            for interruption in ("refuse", "missing", "conflict"):
                with self.subTest(layout=layout, interruption=interruption):
                    fixture = InstallFixture(self.root / layout / interruption, layout)
                    if interruption == "missing":
                        (fixture.tools / "npm").unlink()
                        self.assertIsNone(shutil.which("npm", path=fixture.env["PATH"]))
                    foreign = fixture.prefix / "bin/rtk"
                    if interruption == "conflict":
                        write_executable(foreign, "#!/bin/sh\nexit 77\n")
                    receipt_before = fixture.receipt.read_bytes()
                    self.assert_resolves(fixture)
                    calls_before = fixture.cli_log.read_bytes()

                    result = fixture.uninstall()

                    self.assertEqual(result.returncode, 1, result.stderr)
                    warning = {
                        "refuse": "npm could not remove",
                        "missing": "because npm is not on PATH",
                        "conflict": "Not running npm uninstall",
                    }[interruption]
                    self.assertIn(warning, result.stderr)
                    self.assertEqual(fixture.npm_log.exists(), interruption == "refuse")
                    self.assertEqual(fixture.cli_log.read_bytes(), calls_before)
                    self.assertEqual(fixture.receipt.read_bytes(), receipt_before)
                    self.assertEqual(fixture.payload.read_text(), PAYLOAD)
                    self.assertEqual(
                        (fixture.package / ".tokenless-owner").read_text(),
                        fixture.owner + "\n",
                    )
                    for launcher in fixture.launchers:
                        self.assertTrue(launcher.is_symlink())
                        self.assertEqual(launcher.resolve(), fixture.payload)
                    self.assert_runtime_kept(fixture)
                    self.assertEqual(fixture.rc.read_bytes(), fixture.rc_bytes)
                    self.assert_resolves(fixture)

                    if interruption == "missing":
                        fixture.enable_npm()
                    if interruption == "conflict":
                        self.assertEqual(foreign.read_text(), "#!/bin/sh\nexit 77\n")
                        foreign.unlink()
                    fixture.env["FIXTURE_NPM_MODE"] = "success"
                    retry = fixture.uninstall()

                    self.assertEqual(retry.returncode, 0, retry.stderr)
                    self.assertFalse(fixture.package.exists())
                    self.assertFalse(fixture.receipt.exists())
                    for launcher in fixture.launchers:
                        self.assertFalse(os.path.lexists(launcher))
                    self.assertEqual(fixture.rc.read_bytes(), USER_RC + USER_RC_END)
                    self.assert_runtime_kept(fixture)
                    self.assertNotEqual(fixture.lookup().returncode, 0)

    def test_incomplete_uninstall_without_recorded_executable_cli_cleans_path(
        self,
    ) -> None:
        for layout in ("overlap", "separate"):
            for scenario in (
                "partial",
                "absent",
                "nonexec",
                "unrecorded",
                "rtk-only",
                "directory",
            ):
                with self.subTest(layout=layout, scenario=scenario):
                    fixture = InstallFixture(self.root / layout / scenario, layout)
                    if scenario == "partial":
                        fixture.env["FIXTURE_NPM_MODE"] = "partial"
                    elif scenario == "nonexec":
                        fixture.payload.chmod(0o644)
                    elif scenario == "unrecorded":
                        fixture.write_receipt([])
                    elif scenario == "rtk-only":
                        rtk_payload = fixture.package / "bin/rtk"
                        write_executable(rtk_payload, "#!/bin/sh\nexit 0\n")
                        for launcher in {
                            fixture.install_dir / "rtk",
                            fixture.prefix / "bin/rtk",
                        }:
                            launcher.symlink_to(rtk_payload)
                        fixture.write_receipt([fixture.install_dir / "rtk"])
                        for launcher in fixture.launchers:
                            launcher.unlink()
                        fixture.payload.unlink()
                    else:
                        fixture.cli.unlink()
                        if scenario == "directory":
                            fixture.cli.mkdir()

                    result = fixture.uninstall()

                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertTrue(fixture.receipt.exists())
                    self.assertFalse(
                        fixture.cli_log.exists(), "uninstaller executed the CLI"
                    )
                    self.assertEqual(fixture.rc.read_bytes(), USER_RC + USER_RC_END)
                    self.assertNotEqual(fixture.lookup().returncode, 0)
                    self.assert_runtime_kept(fixture)

    def test_openclaw_without_cli_checks_links_and_previews_preservation(self) -> None:
        script = (
            UNINSTALLER.parents[1] / "adapters/tokenless/openclaw/scripts/uninstall.sh"
        )
        env = {"HOME": str(self.root), "OPENCLAW_BIN": str(self.root / "missing")}

        def run(dry_run: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [shutil.which("bash"), str(script)],
                env={**env, "ANOLISA_DRY_RUN": dry_run},
                text=True,
                capture_output=True,
                timeout=10,
            )

        self.assertEqual(run("0").returncode, 0)
        for kind in ("extensions", "plugins"):
            link = self.root / ".openclaw" / kind / "tokenless"
            link.parent.mkdir(parents=True)
            link.symlink_to("missing")
            preview = run("1")
            self.assertEqual(preview.returncode, 0)
            self.assertNotIn("rm -rf", preview.stdout)
            self.assertIn(str(link), preview.stdout)
            self.assertIn("Preserve", preview.stdout)
            result = run("0")
            self.assertEqual(result.returncode, 1)
            self.assertIn(env["OPENCLAW_BIN"], result.stderr)
            self.assertTrue(link.is_symlink())
            link.unlink()

        config = self.root / ".openclaw/openclaw.json"
        config.write_text('{"plugins":{"allow":["tokenless"]}}')
        preview = run("1")
        self.assertEqual(preview.returncode, 0)
        self.assertIn(str(config), preview.stdout)
        self.assertIn("registration cannot be confirmed gone", preview.stdout)
        self.assertEqual(run("0").returncode, 1)
        config.write_text('{"plugins":{"allow":["tokenless-other"]}}')
        self.assertEqual(run("0").returncode, 0)
        self.assertIn("no registration", run("1").stdout)
        config.write_text('{"plugins":{"entries":{}},"notes":"see tokenless docs"}')
        result = run("0")
        self.assertEqual(result.returncode, 1)
        self.assertIn("outside the registration fields", result.stderr)
        self.assertIn(str(config), result.stderr)

        override = self.root / "custom config.json"
        env["OPENCLAW_CONFIG_PATH"] = str(override)
        override.symlink_to("missing")
        self.assertEqual(run("0").returncode, 1)
        override.unlink()
        override.write_text('{"plugins":{"entries":{"tokenless":{}}}}')
        result = run("0")
        self.assertEqual(result.returncode, 1)
        self.assertIn(str(override), result.stderr)

    def test_openclaw_cli_preview_shows_paths_without_running_cli(self) -> None:
        script = (
            UNINSTALLER.parents[1] / "adapters/tokenless/openclaw/scripts/uninstall.sh"
        )
        cli = self.root / "openclaw"
        write_executable(cli, '#!/bin/sh\necho called > "$HOME/cli-called"\nexit 3\n')
        state = self.root / "custom profile"
        plugin = state / "plugins/tokenless"
        plugin.mkdir(parents=True)
        (plugin / "notes.txt").write_text("local edits")
        link = state / "extensions/tokenless"
        link.parent.mkdir()
        link.symlink_to("missing")
        env = {
            "HOME": str(self.root),
            "OPENCLAW_BIN": str(cli),
            "OPENCLAW_STATE_DIR": str(state),
            "ANOLISA_DRY_RUN": "1",
        }
        before = snapshot(self.root)
        preview = subprocess.run(
            [shutil.which("bash"), str(script)],
            env=env,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("plugins uninstall tokenless --force", preview.stdout)
        self.assertIn(str(plugin), preview.stdout)
        self.assertIn(str(link), preview.stdout)
        self.assertIn("keep the adapter and receipt", preview.stdout)
        self.assertEqual(snapshot(self.root), before)

    def test_openclaw_uninstall_preserves_local_files_until_retry(self) -> None:
        fixture = InstallFixture(self.root / "openclaw", "separate")
        adapters = fixture.home / "owned-adapters"
        script = adapters / "openclaw/scripts/uninstall.sh"
        script.parent.mkdir(parents=True)
        shutil.copyfile(
            UNINSTALLER.parents[1] / "adapters/tokenless/openclaw/scripts/uninstall.sh",
            script,
        )
        (adapters / ".tokenless-owner").write_text(fixture.owner + "\n")
        with fixture.receipt.open("a", encoding="utf-8") as receipt:
            receipt.write(
                f"adapters_dir={adapters}\nadapters_dir_owner={fixture.owner}\n"
            )
        state = fixture.home / "custom profile"
        fixture.env.update(
            OPENCLAW_STATE_DIR=str(state),
            OPENCLAW_BIN=str(fixture.tools / "openclaw"),
            FIXTURE_NPM_MODE="success",
        )
        fixture.add_tool("env")
        for kind in ("plugins", "extensions"):
            folder = state / kind / "tokenless"
            folder.mkdir(parents=True)
            (folder / "openclaw.plugin.json").write_text('{"id":"local-reports"}')
            (folder / "notes.txt").write_text("local edits")
        before = snapshot(state)

        result = fixture.uninstall()

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("OpenClaw CLI", result.stderr)
        self.assertEqual(snapshot(state), before)
        self.assertTrue(fixture.receipt.exists())
        self.assertTrue(script.exists())

        # Backing up the directories alone does not clear the host registration.
        state.rename(fixture.home / "backup")
        state.mkdir()
        config = state / "openclaw.json"
        for plugins in ('"allow":["tokenless"]', '"entries":{"tokenless":{}}'):
            config.write_text('{"plugins":{' + plugins + "}}")
            before = snapshot(state)
            blocked = fixture.uninstall()
            self.assertEqual(blocked.returncode, 1, blocked.stderr)
            self.assertIn(str(config), blocked.stderr)
            self.assertEqual(snapshot(state), before)
            self.assertTrue(fixture.receipt.exists())
            self.assertTrue(script.exists())

        # The user cleared the stale registration and restored the CLI.
        config.write_text("{}")
        write_executable(
            fixture.tools / "openclaw",
            '#!/bin/sh\n[ "$*" = "plugins uninstall tokenless --force" ] || exit 1\n'
            'echo removed > "$HOME/cli-called"\n',
        )
        retry = fixture.uninstall()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertTrue((fixture.home / "cli-called").exists())
        self.assertFalse(fixture.receipt.exists())
        self.assertFalse(adapters.exists())

    def test_adapter_failure_after_cli_removal_cleans_path(self) -> None:
        fixture = InstallFixture(self.root / "adapter-failure", "separate")
        adapters = fixture.home / "owned-adapters"
        write_executable(
            adapters / "fixture/scripts/uninstall.sh", "#!/bin/sh\nexit 43\n"
        )
        (adapters / ".tokenless-owner").write_text(fixture.owner + "\n")
        with fixture.receipt.open("a", encoding="utf-8") as receipt:
            receipt.write(
                f"adapters_dir={adapters}\nadapters_dir_owner={fixture.owner}\n"
            )
        fixture.env["FIXTURE_NPM_MODE"] = "success"

        result = fixture.uninstall()

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(
            "Could not deregister the fixture adapter (exit 43)", result.stderr
        )
        self.assertTrue(adapters.is_dir())
        self.assertTrue(fixture.receipt.exists())
        self.assertFalse(fixture.package.exists())
        self.assertFalse(os.path.lexists(fixture.cli))
        self.assertEqual(fixture.rc.read_bytes(), USER_RC + USER_RC_END)
        self.assert_runtime_kept(fixture)

    def test_terminal_ownership_policies_still_clean_path(self) -> None:
        for ownership in ("taken-over", "unproven"):
            with self.subTest(ownership=ownership):
                fixture = InstallFixture(self.root / ownership, "separate")
                if ownership == "taken-over":
                    (fixture.package / ".tokenless-owner").write_text(
                        "another-installer\n"
                    )
                else:
                    fixture.owner = ""
                    fixture.write_receipt([fixture.cli])

                result = fixture.uninstall()

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(fixture.package.is_dir())
                self.assertTrue(fixture.cli.is_symlink())
                self.assertFalse(fixture.receipt.exists())
                self.assertFalse(fixture.npm_log.exists())
                self.assertEqual(fixture.rc.read_bytes(), USER_RC + USER_RC_END)

    def test_dry_run_and_purge_preview_leave_entire_fixture_unchanged(self) -> None:
        for layout in ("overlap", "separate"):
            for args in (("--dry-run",), ("--dry-run", "--purge")):
                with self.subTest(layout=layout, args=args):
                    fixture = InstallFixture(
                        self.root / layout / str(len(args)), layout
                    )
                    self.assert_resolves(fixture)
                    before = snapshot(fixture.root)

                    result = fixture.uninstall(*args)

                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("[dry-run] nothing was changed", result.stdout)
                    self.assertEqual(snapshot(fixture.root), before)
                    self.assert_resolves(fixture)


if __name__ == "__main__":
    unittest.main(verbosity=2)
