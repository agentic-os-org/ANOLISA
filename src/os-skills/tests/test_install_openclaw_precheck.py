#!/usr/bin/env python3
"""Check skipped-install prerequisites before OpenClaw config side effects."""

import importlib.util
import io
import json
import os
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
        self, config: Path, *options: str, cli_available: bool = False
    ) -> tuple[SystemExit | None, str, dict[str, MagicMock]]:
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

        def command_output(command: list[str]) -> str:
            return "22" if command[0] == "node" and "-p" in command else "test-version"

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
            stack.enter_context(patch.object(self.installer, "successful_command_output", side_effect=command_output))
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

    def test_dry_run_can_use_planned_npm(self) -> None:
        for manager in ("dnf", "yum"):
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
                    patch.object(self.installer, "successful_command_output", return_value=""),
                    patch.object(
                        self.installer.subprocess,
                        "run",
                        side_effect=AssertionError("unexpected host command"),
                    ),
                    patch.object(
                        self.installer.urllib.request,
                        "urlopen",
                        side_effect=AssertionError("unexpected network call"),
                    ),
                    redirect_stdout(output),
                ):
                    self.installer.main()

                plan = output.getvalue()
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

    def test_precheck_rejects_failed_and_stderr_only_node_version_probes(self) -> None:
        scenarios = (("nonzero-stdout-22", 1, "22\n", ""), ("nonzero-stderr-22", 1, "", "22\n"), ("zero-stderr-only-22", 0, "", "22\n"))
        available = {"node", "npm", "openclaw", "sudo", "ps", "lsof"}
        for label, status, stdout, stderr in scenarios:
            with self.subTest(case=label):
                argv = [str(SCRIPT), "--precheck-only", "--no-install-node", "--skip-gateway", "--config", str(self.root / f"probe-{label}" / "openclaw.json")]
                fake_run = lambda cmd, **_kw: self.installer.subprocess.CompletedProcess(
                    cmd, status if Path(str(cmd[0])).name == "node" else 0, stdout if Path(str(cmd[0])).name == "node" else "10.0.0\n", stderr if Path(str(cmd[0])).name == "node" else ""
                )
                output = io.StringIO()
                with (
                    patch.dict(os.environ, {"HOME": str(self.home)}),
                    patch.object(sys, "argv", argv),
                    patch.object(self.installer, "find_command", side_effect=lambda name, **_: name if name in available else ""),
                    patch.object(self.installer.subprocess, "run", side_effect=fake_run),
                    redirect_stdout(output),
                ):
                    with self.assertRaisesRegex(SystemExit, "Dependency precheck failed"):
                        self.installer.main()
                text = output.getvalue()
                self.assertIn("node=unavailable major=0", text, f"failed probe {label} leaked into node_status")
                self.assertIn("--no-install-node was passed", text)
                self.assertNotIn("Dependency precheck passed.", text)


if __name__ == "__main__":
    unittest.main()
