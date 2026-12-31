#!/usr/bin/env python3
"""Check skipped-install prerequisites before OpenClaw config side effects."""

import argparse
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


class OpenClawPrecheckTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="openclaw-precheck-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        spec = importlib.util.spec_from_file_location("openclaw_precheck", SCRIPT)
        self.installer = importlib.util.module_from_spec(spec)
        with (
            patch.dict(os.environ, {"HOME": str(self.home)}),
            patch.object(sys, "dont_write_bytecode", True),
        ):
            spec.loader.exec_module(self.installer)

    def invoke(
        self,
        config: Path,
        *options: str,
        cli_available: bool = False,
        available: set[str] | None = None,
    ) -> tuple[SystemExit | None, str, dict[str, MagicMock]]:
        if available is None:
            available = {"node", "npm", "sudo", "ps", "lsof"}
        if cli_available:
            available.add("openclaw")
        argv = [
            str(SCRIPT),
            "--config",
            str(config),
            "--api-key",
            "test-placeholder-key",
            "--skip-preflight",
            *options,
        ]

        def command_output(command: list[str], *, require_success: bool = False) -> str:
            argv = command.argv if hasattr(command, "argv") else command
            if argv[0] == "node" and "-p" in argv:
                return "22"
            if argv[0] == "openclaw":
                return "2026.12"
            return "test-version"

        output = io.StringIO()
        actions = {}
        error = None
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"HOME": str(self.home)}))
            stack.enter_context(patch.object(sys, "argv", argv))
            stack.enter_context(redirect_stdout(output))
            stack.enter_context(
                patch.object(
                    self.installer,
                    "command_exists",
                    side_effect=available.__contains__,
                )
            )
            stack.enter_context(
                patch.object(
                    self.installer, "command_output", side_effect=command_output
                )
            )
            stack.enter_context(
                patch.object(
                    self.installer.subprocess,
                    "run",
                    side_effect=AssertionError(
                        "the test must not execute host commands"
                    ),
                )
            )
            for name in (
                "build_config",
                "preflight_model_call",
                "install_openclaw",
                "install_tokenless_plugin",
                "apply_config",
                "install_dingtalk_plugin",
                "start_gateway",
                "print_summary",
            ):
                wraps = (
                    getattr(self.installer, name)
                    if name in {"build_config", "apply_config"}
                    else None
                )
                actions[name] = stack.enter_context(
                    patch.object(self.installer, name, wraps=wraps)
                )
            try:
                self.installer.main()
            except SystemExit as caught:
                error = caught
        return error, output.getvalue(), actions

    def snapshot(self, directory: Path) -> dict[str, bytes | None]:
        return {
            str(path.relative_to(directory)): (
                path.read_bytes() if path.is_file() else None
            )
            for path in directory.rglob("*")
        }

    def test_missing_cli_rejects_required_actions_without_changing_config(self) -> None:
        scenarios = (
            ("gateway", ()),
            ("dingtalk", ("--skip-gateway", "--install-dingtalk-plugin")),
            ("precheck", ("--precheck-only",)),
        )
        for name, options in scenarios:
            for existing in (False, True):
                with self.subTest(action=name, existing=existing):
                    directory = self.root / f"{name}-{existing}"
                    directory.mkdir()
                    config = directory / "config" / "openclaw.json"
                    if existing:
                        config.parent.mkdir()
                        config.write_bytes(b'{"sentinel": "keep existing settings"}\n')
                    before = self.snapshot(directory)

                    error, output, actions = self.invoke(
                        config, "--skip-install-openclaw", *options
                    )

                    self.assertIsNotNone(
                        error, "missing OpenClaw passed dependency precheck"
                    )
                    self.assertNotEqual(error.code, 0)
                    self.assertIn("OpenClaw", output)
                    self.assertIn("--skip-install-openclaw", output)
                    for action in actions.values():
                        action.assert_not_called()
                    self.assertEqual(self.snapshot(directory), before)

    def test_broken_cli_stops_skipped_install_before_setup(self) -> None:
        config = self.home / "openclaw.json"
        config.write_bytes(b'{"sentinel": true}\n')
        config.with_name("openclaw.json.bak").write_bytes(b"previous backup")
        before = self.snapshot(self.home)
        cmd = ["openclaw", "--version"]
        failures = (
            subprocess.CompletedProcess(cmd, 1, "2026.12", ""),
            subprocess.CompletedProcess(cmd, 1, "", "startup failed"),
            subprocess.CompletedProcess(cmd, 0, "", "warning"),
            subprocess.CompletedProcess(cmd, 0, "  \n", ""),
            subprocess.TimeoutExpired(cmd, 8),
        )
        for options in (
            (),
            ("--precheck-only",),
            ("--skip-gateway", "--install-dingtalk-plugin"),
        ):
            for failure in failures:
                with self.subTest(options=options, failure=failure):
                    argv = [
                        str(SCRIPT),
                        "--config",
                        str(config),
                        "--skip-install-openclaw",
                        *options,
                    ]
                    output = io.StringIO()
                    with (
                        patch.object(sys, "argv", argv),
                        patch.object(
                            self.installer,
                            "find_command",
                            side_effect=lambda name, **_: (
                                name if name in {"openclaw", "ps"} else ""
                            ),
                        ),
                        patch.object(subprocess, "run", side_effect=[failure]) as run,
                        patch.object(
                            self.installer,
                            "build_config",
                            side_effect=AssertionError("precheck reached config setup"),
                        ),
                        redirect_stdout(output),
                        self.assertRaisesRegex(
                            SystemExit, "Dependency precheck failed"
                        ),
                    ):
                        self.installer.main()
                    run.assert_called_once()
                    self.assertEqual(run.call_args.args[0], cmd)
                    self.assertIn("openclaw --version", output.getvalue())
                    self.assertEqual(self.snapshot(self.home), before)

    def test_normal_setup_checks_the_launcher_used_after_installation(self) -> None:
        config = self.home / "openclaw.json"
        config.write_bytes(b'{"sentinel": true}\n')
        config.with_name("openclaw.json.bak").write_bytes(b"keep this backup")
        before = self.snapshot(self.home)
        cmd = ["openclaw", "--version"]
        failed = subprocess.CompletedProcess(cmd, 1, "2026.12", "failed")
        empty = subprocess.CompletedProcess(cmd, 0, "", "warning")
        working = subprocess.CompletedProcess(cmd, 0, "2026.12", "")
        for force, probes, succeeds in (
            (False, [failed], False),
            (False, [working, failed], False),
            (True, [failed, failed], False),
            (True, [failed, empty], False),
            (True, [failed, working], True),
        ):
            with self.subTest(force=force, probes=probes):
                argv = [
                    str(SCRIPT),
                    "--config",
                    str(config),
                    "--skip-preflight",
                    "--skip-gateway",
                    "--api-key",
                    "test-placeholder-key",
                ]
                if force:
                    argv.append("--force-install-openclaw")
                versions = iter(probes)

                def probe(
                    command: list[str], **kwargs: object
                ) -> subprocess.CompletedProcess:
                    if command == cmd:
                        return next(versions, probes[-1])
                    self.assertIn(command[0], {"node", "npm"})
                    return subprocess.CompletedProcess(command, 0, "22", "")

                with (
                    patch.object(sys, "argv", argv),
                    patch.object(
                        self.installer, "find_command", side_effect=lambda n, **kw: n
                    ),
                    patch.object(subprocess, "run", side_effect=probe),
                    patch.object(self.installer, "npm_install_openclaw") as install,
                    patch.object(self.installer, "install_tokenless_plugin") as plugin,
                    patch.object(self.installer, "apply_config") as write,
                    redirect_stdout(io.StringIO()),
                ):
                    if succeeds:
                        self.installer.main()
                        plugin.assert_called_once()
                        write.assert_called_once()
                    else:
                        with self.assertRaisesRegex(
                            SystemExit, "Dependency precheck failed|openclaw --version"
                        ):
                            self.installer.main()
                        plugin.assert_not_called()
                        write.assert_not_called()
                self.assertEqual(install.call_count, int(force))
                self.assertEqual(self.snapshot(self.home), before)

    def test_available_cli_supports_skipped_install_actions(self) -> None:
        scenarios = (
            ("gateway", (), "start_gateway"),
            (
                "dingtalk",
                ("--skip-gateway", "--install-dingtalk-plugin"),
                "install_dingtalk_plugin",
            ),
            ("forced", ("--force-install-openclaw",), "start_gateway"),
        )
        for name, options, expected_action in scenarios:
            with self.subTest(action=name):
                config = self.root / name / "openclaw.json"
                error, output, actions = self.invoke(
                    config, "--skip-install-openclaw", *options, cli_available=True
                )

                self.assertIsNone(error, output)
                self.assertIn("models", json.loads(config.read_text(encoding="utf-8")))
                actions[expected_action].assert_called_once()
                actions["install_openclaw"].assert_not_called()
                actions["install_tokenless_plugin"].assert_not_called()

    def test_config_only_needs_no_openclaw_cli(self) -> None:
        config = self.root / "config-only" / "openclaw.json"
        error, output, actions = self.invoke(
            config, "--skip-install-openclaw", "--skip-gateway"
        )

        self.assertIsNone(error, output)
        self.assertIn("models", json.loads(config.read_text(encoding="utf-8")))
        actions["start_gateway"].assert_not_called()
        actions["install_dingtalk_plugin"].assert_not_called()
        actions["install_openclaw"].assert_not_called()

    def test_config_only_skips_host_probes_for_precheck_and_write(self) -> None:
        config = self.root / "openclaw.json"
        argv = [
            str(SCRIPT), "--skip-install-openclaw", "--skip-gateway",
            "--config", str(config),
        ]
        with (
            patch.dict(os.environ, {"HOME": str(self.home)}, clear=True),
            patch.object(
                self.installer, "find_command", side_effect=AssertionError("host tool probe")
            ),
            patch.object(os, "geteuid", side_effect=AssertionError("UID probe"), create=True),
            redirect_stdout(io.StringIO()),
        ):
            with patch.object(sys, "argv", [*argv, "--precheck-only"]):
                self.installer.main()
            self.assertFalse(config.exists())

            offline = [*argv, "--skip-preflight", "--api-key", "test-placeholder-key"]
            with patch.object(sys, "argv", offline):
                self.installer.main()
            self.assertIn("models", json.loads(config.read_bytes()))

    def test_missing_geteuid_does_not_grant_root(self) -> None:
        with (
            patch.object(os, "geteuid", None, create=True),
            patch.object(self.installer, "find_command", return_value=""),
            patch.object(self.installer, "run_command") as run,
        ):
            with self.assertRaisesRegex(SystemExit, "sudo is required"):
                self.installer.sudo_command(["dnf", "install", "nodejs"])
            with self.assertRaisesRegex(SystemExit, "sudo is required"):
                self.installer.npm_install_openclaw(MagicMock(npm_registry=""))
            run.assert_not_called()

    def test_dry_run_previews_missing_cli_actions_without_writing(self) -> None:
        for name, options, expected_action in (
            ("gateway", (), "start_gateway"),
            (
                "dingtalk",
                ("--skip-gateway", "--install-dingtalk-plugin"),
                "install_dingtalk_plugin",
            ),
        ):
            with self.subTest(action=name):
                config = self.root / f"dry-{name}" / "openclaw.json"
                before = self.snapshot(self.root)
                error, output, actions = self.invoke(
                    config, "--skip-install-openclaw", "--dry-run", *options
                )

                self.assertIsNone(error, output)
                self.assertEqual(self.snapshot(self.root), before)
                actions[expected_action].assert_called_once()
                self.assertTrue(actions[expected_action].call_args.args[0].dry_run)
                actions["install_openclaw"].assert_not_called()

    def test_precheck_plans_missing_npm_on_ubuntu(self) -> None:
        config = self.root / "openclaw.json"
        error, output, actions = self.invoke(
            config, "--precheck-only", available={"node", "sudo", "apt-get", "ps"}
        )
        self.assertIsNone(error, output)
        self.assertIn("package_manager=apt-get", output)
        self.assertIn("Install npm with apt-get.", output)
        self.assertIn("Install openclaw@latest with npm.", output)
        for action in actions.values():
            action.assert_not_called()
        self.assertFalse(config.exists())

    def test_missing_package_manager_lists_supported_options(self) -> None:
        error, output, _ = self.invoke(
            self.root / "openclaw.json", "--precheck-only", available={"node", "ps"}
        )
        self.assertIsNotNone(error)
        self.assertIn("package_manager=missing", output)
        self.assertIn("dnf/yum/apt-get", output)

    def test_apt_installs_missing_npm_and_checks_result(self) -> None:
        available = {"node", "sudo", "env", "apt-get"}
        commands = []

        def run(cmd: list[str], *, dry_run: bool) -> None:
            self.assertFalse(dry_run)
            commands.append(cmd)
            if "install" in cmd:
                available.add("npm")

        with (
            patch.dict(os.environ, {"NO_PROXY": "localhost"}, clear=True),
            patch.object(self.installer, "_is_root", return_value=False),
            patch.object(
                self.installer,
                "find_command",
                side_effect=lambda name, **_: (
                    f"/bin/{name}" if name in available else ""
                ),
            ),
            patch.object(self.installer, "command_output", return_value="22"),
            patch.object(self.installer, "run_command", side_effect=run),
        ):
            self.assertTrue(self.installer.has_package_manager())
            args = MagicMock(dry_run=False, no_install_node=False)
            self.installer.ensure_node_and_npm(args)
            self.installer.ensure_node_and_npm(args)
        prefix = [
            "/bin/sudo",
            "--preserve-env=NO_PROXY",
            "/bin/env",
            "DEBIAN_FRONTEND=noninteractive",
            "/bin/apt-get",
        ]
        self.assertEqual(
            commands, [[*prefix, "update"], [*prefix, "install", "-y", "npm"]]
        )

    def test_apt_rechecks_old_node_after_install_as_root(self) -> None:
        available = {"node", "npm", "env", "apt-get"}
        with (
            patch.object(self.installer, "_is_root", return_value=True),
            patch.object(
                self.installer,
                "find_command",
                side_effect=lambda name, **_: name if name in available else "",
            ),
            patch.object(self.installer, "command_output", return_value="18"),
            patch.object(self.installer, "run_command") as run,
            self.assertRaisesRegex(SystemExit, "Node.js v22"),
        ):
            self.installer.ensure_node_and_npm(
                MagicMock(dry_run=False, no_install_node=False)
            )
        prefix = ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get"]
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [[*prefix, "update"], [*prefix, "install", "-y", "nodejs", "npm"]],
        )

    def test_dry_run_can_use_planned_npm(self) -> None:
        for manager in ("dnf", "yum", "apt-get"):
            with self.subTest(manager=manager):
                available = {manager, "sudo", "env"}
                argv = [
                    str(SCRIPT), "--dry-run", "--skip-preflight", "--skip-tokenless",
                    "--skip-gateway", "--api-key", "test-placeholder-key",
                ]
                output = io.StringIO()
                before = self.snapshot(self.root)
                with (
                    patch.dict(os.environ, {"HOME": str(self.home)}, clear=True),
                    patch.object(sys, "argv", argv),
                    patch.object(os, "geteuid", return_value=1000, create=True),
                    patch.object(
                        self.installer,
                        "find_command",
                        side_effect=lambda name, **_: name if name in available else "",
                    ),
                    patch.object(self.installer, "command_output", return_value=""),
                    patch.object(
                        self.installer.subprocess,
                        "run",
                        side_effect=AssertionError("unexpected host command"),
                    ),
                    patch.object(
                        self.installer.urllib.request.OpenerDirector,
                        "open",
                        side_effect=AssertionError("unexpected network call"),
                    ),
                    redirect_stdout(output),
                ):
                    self.installer.main()

                plan = output.getvalue()
                if manager == "apt-get":
                    self.assertIn("apt-get update", plan)
                    self.assertIn("apt-get install -y nodejs npm", plan)
                else:
                    self.assertIn(f"{manager} install -y nodejs nodejs-npm", plan)
                self.assertIn("npm install -g openclaw@latest", plan)
                self.assertIn("would write OpenClaw config", plan)
                self.assertEqual(self.snapshot(self.root), before)

    def test_automatic_install_precheck_can_plan_a_missing_cli(self) -> None:
        config = self.root / "automatic" / "openclaw.json"
        before = self.snapshot(self.root)
        error, output, actions = self.invoke(config, "--precheck-only")

        self.assertIsNone(error, output)
        self.assertIn("Planned automatic fixes:", output)
        self.assertIn("Install openclaw@latest with npm.", output)
        for action in actions.values():
            action.assert_not_called()
        self.assertEqual(self.snapshot(self.root), before)

    def test_invalid_base_url_rejects_before_config_write_and_trimmed_url_succeeds(self) -> None:
        bad_cases = (
            ("--base-url", "   "), ("--base-url", "file:///etc/passwd"),
            ("--base-url", "http://:8080/apps/anthropic"),
            ("--provider-api", "openai-completions", "--base-url", "http://127.0.0.1:notaport/v1"),
        )
        for index, options in enumerate(bad_cases):
            with self.subTest(options=options):
                directory = self.root / f"bad-url-{index}"
                directory.mkdir()
                config = directory / "openclaw.json"
                config.write_bytes(b'{"sentinel": "keep existing settings"}\n')
                before = self.snapshot(directory)
                error, _, actions = self.invoke(config, "--skip-install-openclaw", "--skip-gateway", *options)
                self.assertIsNotNone(error)
                self.assertIn("--base-url", str(error))
                for name in ("apply_config", "preflight_model_call", "start_gateway"):
                    actions[name].assert_not_called()
                self.assertEqual(self.snapshot(directory), before)
        good_config = self.root / "padded-url" / "openclaw.json"
        error, output, actions = self.invoke(good_config, "--skip-install-openclaw", "--skip-gateway", "--base-url", "  https://custom.example.invalid/apps/anthropic \r\n")
        self.assertIsNone(error, output)
        self.assertEqual(json.loads(good_config.read_text(encoding="utf-8"))["models"]["providers"]["bailian"]["baseUrl"], "https://custom.example.invalid/apps/anthropic")
        actions["apply_config"].assert_called_once()


class OpenClawVersionBannerTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="openclaw-version-banner-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name) / "home"
        self.home.mkdir()
        spec = importlib.util.spec_from_file_location("openclaw_version_banner", SCRIPT)
        self.installer = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, {"HOME": str(self.home)}):
            spec.loader.exec_module(self.installer)

    def test_valid_version_banners_are_accepted(self) -> None:
        for banner in (
            "2026.12",
            "2026.2.25",
            "v2026.12.1",
            "openclaw 2026.12",
            "OpenClaw 2026.9.4 (abcdefg)",
            "OpenClaw 2026.8.2 (0965053)",
            "OpenClaw version V2026.9.1-1",
            "OpenClaw CLI version 2026.9.1",
            "2026.9.4+build.7",
            "2026.12 (build 5)",
            "2026.12\nwarning: update available",
        ):
            with self.subTest(banner=banner):
                self.assertTrue(self.installer._valid_openclaw_version(banner))

    def test_non_version_banners_are_rejected(self) -> None:
        for banner in (
            "",
            "  \n",
            "openclaw: command not found",
            "startup failed",
            "warning",
            "2026",
            "2026.12 extra",
        ):
            with self.subTest(banner=banner):
                self.assertFalse(self.installer._valid_openclaw_version(banner))

    def test_openclaw_version_returns_only_a_version_banner(self) -> None:
        args = argparse.Namespace(config=str(self.home / "openclaw.json"))
        with patch.object(
            self.installer,
            "command_output",
            return_value="openclaw: command not found",
        ):
            self.assertEqual(
                self.installer.openclaw_version(args, require_success=True), ""
            )
        with patch.object(
            self.installer, "command_output", return_value="2026.12\nwarning"
        ):
            self.assertEqual(
                self.installer.openclaw_version(args, require_success=True), "2026.12"
            )

    def test_precheck_rejects_launcher_printing_non_version_text(self) -> None:
        config = self.home / "openclaw.json"
        cmd = ["openclaw", "--version"]
        broken = subprocess.CompletedProcess(cmd, 0, "openclaw: command not found", "")
        argv = [
            str(SCRIPT),
            "--config",
            str(config),
            "--skip-install-openclaw",
            "--precheck-only",
        ]
        output = io.StringIO()
        with (
            patch.dict(os.environ, {"HOME": str(self.home)}),
            patch.object(sys, "argv", argv),
            patch.object(
                self.installer,
                "find_command",
                side_effect=lambda name, **_: name if name in {"openclaw", "ps"} else "",
            ),
            patch.object(self.installer.subprocess, "run", return_value=broken),
            patch.object(
                self.installer,
                "build_config",
                side_effect=AssertionError("precheck reached config setup"),
            ),
            redirect_stdout(output),
            self.assertRaisesRegex(SystemExit, "Dependency precheck failed"),
        ):
            self.installer.main()
        self.assertIn("openclaw --version", output.getvalue())
        self.assertFalse(config.exists())


if __name__ == "__main__":
    unittest.main()
