"""Exercise CLI discovery from a non-login shell."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
BASH = shutil.which("/opt/homebrew/bin/bash") or shutil.which("bash") or "/bin/bash"
MIN_PATH = "/usr/bin:/bin"


class TestScriptFallbackPath(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.state = self.home / "custom state"
        self.log = self.home / "calls"
        # Exercise the OpenClaw version probe without a built plugin or Node.
        skill = self.home / "share/anolisa/skills/ws-ckpt"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").touch()

    def run_script(
        self,
        cli: str,
        action: str,
        rc: int = 0,
        cwd: Path | None = None,
        drop: tuple[str, ...] = (),
        **extra: str,
    ) -> str:
        env = {
            "HOME": str(self.home),
            "PATH": MIN_PATH,
            "HERMES_HOME": f"{self.state}/",
            "OPENCLAW_STATE_DIR": f"{self.state}/",
            "ANOLISA_TARGET_DIR": str(self.home),
            "ANOLISA_PROJECT_ROOT": str(SCRIPTS.parents[2]) if cli == "hermes" else "",
            **extra,
        }
        for key in drop:
            env.pop(key, None)
        result = subprocess.run(
            [BASH, SCRIPTS / cli / f"{action}-{cli}.sh"],
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=10,
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, rc, output)
        return output

    def stub(self, binary: Path) -> Path:
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text(
            f'#!/bin/sh\necho "$0 $*" >> "{self.log}"\n'
            'if [ "$1" = --version ]; then echo 2026.6.1; else echo "[]"; fi\n'
        )
        binary.chmod(0o755)
        return binary

    def check_lookup(self, cli: str, action: str, call: str) -> None:
        def check(binary: Path, **env: str) -> None:
            with self.subTest(binary=binary, override=env):
                self.log.write_text("")
                preview = self.run_script(cli, action, ANOLISA_DRY_RUN="1", **env)
                self.assertIn("DRY-RUN:", preview)
                self.assertEqual(self.log.read_text(), "")
                output = self.run_script(cli, action, **env)
                calls = self.log.read_text().splitlines()
                self.assertIn(f"{binary} {call}", calls, output)
                if cli == "hermes":
                    self.assertIn(f"{binary} {call}", preview)
                elif action == "uninstall":
                    self.assertIn(f"{binary} config get tools.allow --json", calls)

        local = self.stub(self.home / ".local/bin" / cli)
        check(local)
        local.unlink()
        check(self.stub(self.state / "bin" / cli))

        key = f"{cli.upper()}_BIN"
        custom = self.stub(self.home / "bin/custom-cli")
        check(custom, **{key: str(custom)})
        self.stub(self.state / "bin" / custom.name)
        check(custom, PATH=f"{custom.parent}:{MIN_PATH}", **{key: custom.name})

    def test_hermes_install(self) -> None:
        self.check_lookup("hermes", "install", "plugins enable ws-ckpt")

    def test_hermes_uninstall(self) -> None:
        self.check_lookup("hermes", "uninstall", "plugins disable ws-ckpt")

    def test_openclaw_install(self) -> None:
        self.check_lookup("openclaw", "install", "--version")

    def test_openclaw_uninstall(self) -> None:
        self.check_lookup("openclaw", "uninstall", "plugins uninstall ws-ckpt --force")

    def test_missing_cli(self) -> None:
        for cli in ("hermes", "openclaw"):
            if shutil.which(cli, path=f"/usr/local/bin:{MIN_PATH}"):
                self.skipTest(f"system {cli} is installed")
        for action in ("install", "uninstall"):
            preview = self.run_script("hermes", action, ANOLISA_DRY_RUN="1")
            self.assertIn("DRY-RUN: hermes CLI not found", preview)
            preview = self.run_script("openclaw", action, ANOLISA_DRY_RUN="1")
            self.assertIn("DRY-RUN:", preview)
        self.assertIn("hermes CLI not found", self.run_script("hermes", "install"))
        self.assertIn(
            "ERROR: openclaw is not installed, please install openclaw first",
            self.run_script("openclaw", "install", rc=1),
        )
        self.assertIn(
            "WARN: openclaw CLI ('openclaw') not found; "
            "skipping plugin unregister and allowlist cleanup",
            self.run_script("openclaw", "uninstall"),
        )

    def test_inherited_path_wins_over_fallback(self) -> None:
        for cli, call in (("hermes", "plugins enable ws-ckpt"), ("openclaw", "--version")):
            with self.subTest(cli=cli):
                self.log.write_text("")
                fallback = self.stub(self.home / ".local/bin" / cli)
                selected = self.stub(self.home / "path-bin" / cli)
                output = self.run_script(cli, "install", PATH=f"{selected.parent}:{MIN_PATH}")
                calls = self.log.read_text().splitlines()
                self.assertIn(f"{selected} {call}", calls, output)
                self.assertNotIn(f"{fallback} {call}", calls, output)

    def test_empty_path_ignores_cwd_decoy(self) -> None:
        for cli in ("hermes", "openclaw"):
            with self.subTest(cli=cli):
                self.log.write_text("")
                self.stub(self.home / cli)
                fallback = self.stub(self.home / ".local/bin" / cli)
                script = f'source "{SCRIPTS / cli / "lib-discover.sh"}"; find_cli {cli} "{self.state}"'
                env = {"PATH": "", "HOME": str(self.home)}
                result = subprocess.run(
                    [BASH, "-c", script], cwd=self.home, env=env, capture_output=True, text=True, timeout=10
                )
                self.assertEqual(result.stdout.strip(), str(fallback), result.stderr)
                fallback.unlink()
                result = subprocess.run(
                    [BASH, "-c", script], cwd=self.home, env=env, capture_output=True, text=True, timeout=10
                )
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.log.read_text(), "")

    def test_unset_home_and_path_under_set_u(self) -> None:
        for cli, action, call in (
            ("hermes", "install", "plugins enable ws-ckpt"),
            ("hermes", "uninstall", "plugins disable ws-ckpt"),
            ("openclaw", "install", "--version"),
            ("openclaw", "uninstall", "plugins uninstall ws-ckpt --force"),
        ):
            with self.subTest(cli=cli, action=action):
                self.log.write_text("")
                binary = self.stub(self.state / "bin" / cli)
                output = self.run_script(
                    cli, action, drop=("HOME", "PATH"), OPENCLAW_HOME=str(self.state)
                )
                self.assertIn(f"{binary} {call}", self.log.read_text().splitlines(), output)

    def test_dry_run_uninstall_preserves_existing_dirs(self) -> None:
        for cli, plugin_rel in (("hermes", "plugins/ws-ckpt"), ("openclaw", "extensions/ws-ckpt")):
            with self.subTest(cli=cli):
                plugin_dir = self.state / plugin_rel
                skill_dir = self.state / "skills/ws-ckpt"
                for directory in (plugin_dir, skill_dir):
                    directory.mkdir(parents=True, exist_ok=True)
                    (directory / "marker").write_text("keep")
                preview = self.run_script(cli, "uninstall", ANOLISA_DRY_RUN="1")
                self.assertIn(f"rm -rf {plugin_dir}", preview)
                self.assertIn(f"rm -rf {skill_dir}", preview)
                for directory in (plugin_dir, skill_dir):
                    self.assertEqual((directory / "marker").read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
