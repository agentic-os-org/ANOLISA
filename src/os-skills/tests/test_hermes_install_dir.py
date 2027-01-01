"""Hermes checkout and data paths must survive changes to the working directory."""

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash")


@unittest.skipUnless(BASH, "requires Bash")
class HermesInstallDirTests(unittest.TestCase):
    def test_update_keeps_the_selected_checkout_after_cd(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(source.endswith("\nmain"))
        # Run the real option parser and checkout logic with no network or setup.
        harness = source.removesuffix("main") + r"""
git() {
    case "$1" in
        status|fetch|checkout|pull) return 0 ;;
        *) exit 90 ;;
    esac
}
start=$PWD
[[ -d "$INSTALL_DIR/.git" ]] || exit 91
clone_repo
[[ "$PWD" -ef "$start/sample agent" ]] || exit 92
[[ "$INSTALL_DIR" -ef "$PWD" ]] || exit 93
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sample agent" / ".git").mkdir(parents=True)
            for args in (["--dir", "sample agent"], []):
                with self.subTest(args=args):
                    env = dict(os.environ, HERMES_INSTALL_DIR="unused" if args else "sample agent")
                    env.pop("BASH_ENV", None)
                    env.pop("CDPATH", None)
                    result = subprocess.run(
                        [BASH, "-s", "--", *args],
                        cwd=root,
                        input=harness.encode("utf-8"),
                        capture_output=True,
                        env=env,
                        timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_configuration_stays_in_the_selected_home_after_cd(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(source.endswith("\nmain"))
        harness = (
            source.removesuffix("main")
            + '\ncd "$INSTALL_DIR"\ncopy_config_templates\n'
            + "DISTRO=ubuntu HAS_NODE=true HAS_RIPGREP=true\nprint_success\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            checkout = root / "checkout"
            checkout.mkdir()
            template = b"example: true\n"
            (checkout / "cli-config.yaml.example").write_bytes(template)
            for name, args in (
                ("option home", ["--hermes-home", "option home"]),
                ("team's data [甲]", ["--hermes-home", "team's data [甲]"]),
                ("env home", []),
                ("absolute", ["--hermes-home", str(root / "absolute")]),
            ):
                with self.subTest(name=name):
                    env = {
                        "LC_ALL": "C",
                        "HOME": directory,
                        "PATH": os.environ["PATH"],
                        "HERMES_HOME": "unused" if args else name,
                    }
                    result = subprocess.run(
                        [BASH, "-s", "--", "--dir", str(checkout), *args],
                        cwd=root,
                        input=harness.encode("utf-8"),
                        capture_output=True,
                        env=env,
                        check=False,
                        timeout=15,
                    )
                    self.assertEqual(
                        result.returncode, 0, result.stdout + result.stderr
                    )
                    self.assertFalse((checkout / name).exists())
                    self.assertTrue((root / name / "sessions").is_dir())
                    self.assertEqual(
                        (root / name / "config.yaml").read_bytes(), template
                    )
                    home = root / name
                    output = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout.decode())
                    self.assertNotIn("~/.hermes/", output)
                    self.assertIn(f"Created {home}/config.yaml from template", output)
                    for label, path in (
                        ("Config", home / "config.yaml"),
                        ("API Keys", home / ".env"),
                        ("Data", home / "cron"),
                        ("Code", checkout),
                    ):
                        self.assertRegex(output, rf"{label}:\s+{re.escape(str(path))}")
                    command = next(
                        line.partition("Open config in editor")[0]
                        for line in output.splitlines() if "Open config in editor" in line
                    )
                    self.assertEqual(
                        shlex.split(command),
                        [f"HERMES_HOME={home}", "hermes", "config", "edit"],
                    )

    def test_custom_checkout_keeps_default_home_in_summary(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(source.endswith("\nmain"))
        harness = source.removesuffix("main") + (
            "\nDISTRO=ubuntu HAS_NODE=true HAS_RIPGREP=true\nprint_success\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            result = subprocess.run(
                [BASH, "-s", "--"], cwd=root, input=harness, text=True,
                env={"HOME": str(root), "PATH": os.environ["PATH"],
                     "HERMES_INSTALL_DIR": "custom checkout/"},
                capture_output=True, timeout=15, check=True,
            )
            output = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
            self.assertIn("~/.hermes/config.yaml", output)
            self.assertIn(f"{root}/custom checkout/", output)
            self.assertNotIn("~/.hermes/hermes-agent", output)
            self.assertNotIn("HERMES_HOME=", output)

    def test_rejects_missing_or_empty_option_values(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(source.endswith("\nmain"))
        harness = source.removesuffix("main") + "\nexit 0\n"
        for flag in ("--branch", "--dir", "--hermes-home"):
            for args in ([flag], [flag, ""]):
                with self.subTest(args=args):
                    result = subprocess.run(
                        [BASH, "-s", "--", *args],
                        input=harness.encode("utf-8"),
                        capture_output=True,
                        timeout=15,
                    )
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(f"{flag} requires a non-empty value", result.stderr.decode("utf-8"))

    def test_branch_rejects_leading_dashes_before_setup(self) -> None:
        # Stop at --help even if the parser accepts the invalid branch.
        for branch in ("-f", "--detach", "-"):
            with self.subTest(branch=branch):
                result = subprocess.run(
                    [BASH, str(SCRIPT), "--branch", branch, "--help"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("--branch must not start with '-'", result.stderr)

    def _run_path_probe(self, root: Path, args: list, extra_env: dict, body: str) -> dict:
        source = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(source.endswith("\nmain"))
        result = subprocess.run(
            [BASH, "-s", "--", *args], cwd=root, input=(source.removesuffix("main") + body).encode("utf-8"),
            capture_output=True, env={"HOME": str(root), "PATH": os.environ["PATH"], **extra_env}, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return dict(line.split("=", 1) for line in result.stdout.decode("utf-8").splitlines() if "=" in line)

    def test_hermes_home_flag_derives_default_checkout_dir(self) -> None:
        body = (
            '\ngit() { case "$1" in status|fetch|checkout|pull) return 0 ;; *) exit 90 ;; esac; }\n'
            'clone_repo\nprintf "HOME=%s\\nDIR=%s\\nPWD=%s\\n" "$HERMES_HOME" "$INSTALL_DIR" "$PWD"\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for label, arg, expected_home in (
                ("relative with spaces", "custom home", root / "custom home"),
                ("absolute with trailing slash", str(root / "slashed home") + "/", root / "slashed home"),
            ):
                with self.subTest(case=label):
                    expected_dir = expected_home / "hermes-agent"
                    (expected_dir / ".git").mkdir(parents=True, exist_ok=True)
                    parsed = self._run_path_probe(root, ["--hermes-home", arg], {}, body)
                    self.assertEqual(Path(parsed["HOME"]).resolve(), expected_home)
                    self.assertEqual(Path(parsed["DIR"]).resolve(), expected_dir)
                    self.assertEqual(Path(parsed["PWD"]).resolve(), expected_dir)

    def test_explicit_install_dir_precedes_hermes_home_flag(self) -> None:
        body = '\nprintf "HOME=%s\\nDIR=%s\\n" "$HERMES_HOME" "$INSTALL_DIR"\n'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            custom_home, custom_dir = root / "selected home", root / "explicit checkout"
            for label, args, extra_env in (
                ("dir before home", ["--dir", str(custom_dir), "--hermes-home", str(custom_home)], {}),
                ("dir after home", ["--hermes-home", str(custom_home), "--dir", str(custom_dir)], {}),
                ("env install dir", ["--hermes-home", str(custom_home)], {"HERMES_INSTALL_DIR": str(custom_dir)}),
            ):
                with self.subTest(scenario=label):
                    parsed = self._run_path_probe(root, args, extra_env, body)
                    self.assertEqual(Path(parsed["HOME"]).resolve(), custom_home)
                    self.assertEqual(Path(parsed["DIR"]).resolve(), custom_dir)

    def test_check_git_rejects_broken_shim_before_clone_with_custom_dirs(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(source.endswith("\nmain"))
        harness = (
            source.removesuffix("main")
            + '\nOS="macos"\nDISTRO="macos"\n'
            + 'git() { echo "xcode-select: missing developer tools" >&2; return 1; }\n'
            + 'check_git\necho "REACHED_AFTER_CHECK_GIT"\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            custom_home, custom_dir = root / "custom home", root / "custom checkout"
            result = subprocess.run(
                [BASH, "-s", "--", "--hermes-home", str(custom_home), "--dir", str(custom_dir)],
                cwd=root, input=harness.encode("utf-8"), capture_output=True,
                env={"HOME": str(root), "PATH": os.environ["PATH"]}, timeout=15, check=False,
            )
            stdout = result.stdout.decode("utf-8")
            self.assertEqual(result.returncode, 1, stdout + result.stderr.decode("utf-8"))
            self.assertNotIn("REACHED_AFTER_CHECK_GIT", stdout)
            self.assertIn("Git on PATH is not usable", stdout)
            self.assertIn("xcode-select --install", stdout)
            self.assertFalse(custom_dir.exists())

    def test_check_python_rejects_broken_post_install_interpreter_before_clone_with_custom_dirs(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(source.endswith("\nmain"))
        for label, body in (("version_exit_127", "#!/bin/sh\nexit 127\n"), ("empty_version_stdout", '#!/bin/sh\nprintf "  \\r\\n"\nexit 0\n')):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                custom_home, custom_dir, broken_py = root / "custom home", root / "custom checkout", root / "broken-python3.11"
                broken_py.write_text(body, encoding="utf-8"); broken_py.chmod(0o755)
                harness = source.removesuffix("main") + f'\nOS="linux"; DISTRO="ubuntu"; UV_CMD=uv\nuv() {{ if [ "$1" = "python" ] && [ "$2" = "find" ]; then echo "{broken_py}"; return 0; fi; [ "$1" = "python" ] && [ "$2" = "install" ] && return 0; return 1; }}\ncheck_python\necho "REACHED_AFTER_CHECK_PYTHON"\n'
                result = subprocess.run([BASH, "-s", "--", "--hermes-home", str(custom_home), "--dir", str(custom_dir)], cwd=root, input=harness.encode("utf-8"), capture_output=True, env={"HOME": str(root), "PATH": os.environ["PATH"]}, timeout=15, check=False)
                stdout = result.stdout.decode("utf-8")
                self.assertEqual(result.returncode, 1, stdout + result.stderr.decode("utf-8"))
                self.assertNotIn("REACHED_AFTER_CHECK_PYTHON", stdout)
                self.assertIn("no usable interpreter could be executed", stdout)
                self.assertIn("uv python install 3.11", stdout)
                self.assertFalse(custom_dir.exists())

    def test_detect_os_preserves_cli_branch_and_custom_paths_from_os_release(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(source.endswith("\nmain"))
        body = (
            '\nuname() { echo Linux; }\nis_termux() { return 1; }\ndetect_os\n'
            'printf "OS=%s\\nDISTRO=%s\\nBRANCH=%s\\nHOME=%s\\nDIR=%s\\n" "$OS" "$DISTRO" "$BRANCH" "$HERMES_HOME" "$INSTALL_DIR"\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            custom_home, custom_dir, marker, hostile = root / "custom home", root / "custom checkout", root / "os_release_ran", root / "os-release-hostile"
            hostile.write_text(
                f'OS=hijacked\nBRANCH=evil-branch\nINSTALL_DIR="{root}/evil-dir"\nHERMES_HOME="{root}/evil-home"\n$(touch "{marker}")\nID="ubuntu"\n',
                encoding="utf-8",
            )
            args = ["--branch", "release-2026", "--hermes-home", str(custom_home), "--dir", str(custom_dir)]
            for label, os_rel_path, expected_distro in (("hostile_assignments", hostile, "ubuntu"), ("missing_os_release", root / "missing-os-release", "unknown")):
                with self.subTest(case=label):
                    harness = source[:-len("main")].replace("/etc/os-release", str(os_rel_path)) + body
                    result = subprocess.run(
                        [BASH, "-s", "--", *args], cwd=root, input=harness.encode("utf-8"), capture_output=True,
                        env={"HOME": str(root), "PATH": os.environ["PATH"]}, timeout=15, check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    parsed = dict(line.split("=", 1) for line in result.stdout.decode("utf-8").splitlines() if "=" in line)
                    self.assertFalse(marker.exists(), "hostile os-release must not execute shell commands")
                    self.assertEqual((parsed["OS"], parsed["DISTRO"], parsed["BRANCH"]), ("linux", expected_distro, "release-2026"))
                    self.assertEqual((Path(parsed["HOME"]).resolve(), Path(parsed["DIR"]).resolve()), (custom_home, custom_dir))
