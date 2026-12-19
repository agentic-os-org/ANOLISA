#!/usr/bin/env python3
"""Exercise Qwen Code installation against an isolated CLI and profile."""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = (
    Path(__file__).resolve().parents[1]
    / "adapters/tokenless/qwencode/scripts/install.sh"
)
UNINSTALLER = (
    Path(__file__).resolve().parents[1]
    / "adapters/tokenless/qwencode/scripts/uninstall.sh"
)
DETECTOR = (
    Path(__file__).resolve().parents[1]
    / "adapters/tokenless/qwencode/scripts/detect.sh"
)
PUBLIC_UNINSTALLER = Path(__file__).resolve().parents[1] / "scripts/uninstall.sh"


class QwenCodeInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sandbox = tempfile.TemporaryDirectory(prefix="tokenless-qwencode-")
        self.addCleanup(self.sandbox.cleanup)
        self.root = Path(self.sandbox.name)
        self.home = self.root / "home"
        self.plugin = self.root / "adapter root" / "qwencode"
        self.plugin.mkdir(parents=True)
        (self.home / ".qwen").mkdir(parents=True)
        self.manifest = self.plugin / "qwen-extension.json"
        self.template = self.plugin / "qwen-extension.json.in"
        self.installed = self.root / "installed"
        self.log = self.root / "qwen.log"
        self.uninstall_status = self.root / "uninstall-status"
        self.settings = self.home / ".qwen/settings.json"
        self.settings.write_text(
            json.dumps(
                {
                    "theme": "dark",
                    "hooks": {
                        "PostToolUse": [
                            {"hooks": [{"name": "tokenless-response"}]},
                            {"hooks": [{"name": "user-hook"}]},
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )
        self.cli = self.home / ".local/bin/qwen"
        self.cli.parent.mkdir(parents=True)
        self.cli.write_text(
            """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$QWEN_TEST_ROOT/qwen.log"
case "${1:-} ${2:-}" in
    '--version ')
        echo 0.17.0
        ;;
    'extensions list')
        if [ -f "$QWEN_TEST_ROOT/installed" ]; then echo tokenless; fi
        ;;
    'extensions uninstall')
        [ "${3:-}" = tokenless ]
        if [ -f "$QWEN_TEST_ROOT/uninstall-status" ]; then
            exit "$(cat "$QWEN_TEST_ROOT/uninstall-status")"
        fi
        rm -f "$QWEN_TEST_ROOT/installed"
        rm -rf "$HOME/.qwen/extensions/tokenless"
        ;;
    'extensions link')
        [ -f "$3/qwen-extension.json" ]
        printf '%s\\n' "$3" > "$QWEN_TEST_ROOT/installed"
        mkdir -p "$HOME/.qwen/extensions/tokenless"
        printf '{"source":"%s","type":"link"}\\n' "$3" \\
            > "$HOME/.qwen/extensions/tokenless/.qwen-extension-install.json"
        ;;
    *) exit 2 ;;
esac
""",
            encoding="utf-8",
        )
        self.cli.chmod(0o755)

    def prepare_detector(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        hooks = self.plugin / "hooks"
        hooks.mkdir()
        (hooks / "run-hook.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        shared = self.home / ".local/share/anolisa/adapters/tokenless/common/hooks"
        shared.mkdir(parents=True)
        runtime = self.cli.parent / "tokenless"
        runtime.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        runtime.chmod(0o755)

    def run_adapter_script(
        self, script: Path, qwen_bin: str | None, *, dry_run: bool = False
    ) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "HOME": str(self.home),
            "QWEN_TEST_ROOT": str(self.root),
            "ANOLISA_ADAPTER_DIR": str(self.plugin.parent),
            "ANOLISA_DRY_RUN": "1" if dry_run else "0",
            "ANOLISA_COMPONENT": "tokenless",
            "ANOLISA_TARGET": "qwencode",
        }
        if qwen_bin is None:
            env.pop("QWEN_BIN", None)
        else:
            env["QWEN_BIN"] = qwen_bin
        return subprocess.run(
            ["bash", str(script)],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def test_lookup_modes_support_install_detect_and_uninstall(self) -> None:
        self.prepare_detector()
        for name, qwen_bin in (
            ("command name", "qwen"),
            ("absolute path", str(self.cli)),
            ("automatic lookup", None),
        ):
            with self.subTest(lookup=name):
                self.log.unlink(missing_ok=True)
                installed = self.run_adapter_script(INSTALLER, qwen_bin)
                self.assertEqual(installed.returncode, 0, installed.stderr)
                self.assertEqual(self.installed.read_text().strip(), str(self.plugin))
                metadata = self.home / (
                    ".qwen/extensions/tokenless/.qwen-extension-install.json"
                )
                self.assertTrue(metadata.is_file())

                detected = self.run_adapter_script(DETECTOR, qwen_bin)
                calls_before_uninstall = self.log.read_text()
                removed = self.run_adapter_script(UNINSTALLER, qwen_bin)

                with self.subTest(operation="detect"):
                    self.assertEqual(
                        detected.returncode, 0, detected.stdout + detected.stderr
                    )
                    self.assertIn("qwencode: ready", detected.stdout)
                with self.subTest(operation="uninstall"):
                    self.assertEqual(removed.returncode, 0, removed.stderr)
                    self.assertEqual(
                        self.log.read_text(),
                        calls_before_uninstall + "extensions uninstall tokenless\n",
                    )
                    self.assertFalse(self.installed.exists())
                    self.assertFalse(metadata.parent.exists())

    def test_missing_command_override_does_not_use_another_cli(self) -> None:
        self.prepare_detector()
        metadata = self.create_link_registration()
        before = metadata.read_bytes(), self.manifest.read_bytes()
        missing = self.root.name + "-missing-qwen"

        for script, expected_status in ((DETECTOR, 2), (UNINSTALLER, 1)):
            with self.subTest(script=script.name):
                result = self.run_adapter_script(script, missing)

                self.assertEqual(result.returncode, expected_status, result.stderr)
                self.assertEqual(
                    (metadata.read_bytes(), self.manifest.read_bytes()), before
                )
                self.assertFalse(self.log.exists(), "used another Qwen CLI")

    def test_lookup_modes_preserve_uninstall_dry_run(self) -> None:
        metadata = self.create_link_registration()
        self.installed.write_text("registration", encoding="utf-8")
        before = {
            path: None if path.is_dir() else path.read_bytes()
            for path in self.home.rglob("*")
        }
        for name, qwen_bin in (
            ("command name", "qwen"),
            ("absolute path", str(self.cli)),
            ("automatic lookup", None),
        ):
            with self.subTest(lookup=name):
                result = self.run_adapter_script(UNINSTALLER, qwen_bin, dry_run=True)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(
                    f"DRY-RUN: {qwen_bin or self.cli} extensions uninstall tokenless",
                    result.stdout,
                )
                self.assertEqual(
                    {
                        path: None if path.is_dir() else path.read_bytes()
                        for path in self.home.rglob("*")
                    },
                    before,
                )
                self.assertTrue(metadata.is_file())
                self.assertEqual(self.installed.read_text(), "registration")
                self.assertFalse(self.log.exists(), "dry-run invoked the Qwen CLI")

    def run_install(self, dry_run: bool) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(INSTALLER)],
            env={
                **os.environ,
                "HOME": str(self.home),
                "QWEN_BIN": str(self.cli),
                "QWEN_TEST_ROOT": str(self.root),
                "ANOLISA_ADAPTER_DIR": str(self.plugin.parent),
                "ANOLISA_DRY_RUN": "1" if dry_run else "0",
                "TOKENLESS_VERSION": "1.2.3-test",
                "ANOLISA_COMPONENT": "tokenless",
                "ANOLISA_TARGET": "qwencode",
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def test_dry_run_preserves_existing_extension_and_settings(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        self.installed.write_text("original registration", encoding="utf-8")
        settings = json.loads(self.settings.read_text())
        settings["hooks"]["PostToolUse"][0]["hooks"].append({"name": "user-hook"})
        self.settings.write_text(json.dumps(settings), encoding="utf-8")
        before = {
            path: path.read_bytes()
            for path in (self.installed, self.manifest, self.settings)
        }

        result = self.run_install(dry_run=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DRY-RUN:", result.stdout)
        for path, contents in before.items():
            self.assertTrue(path.exists(), f"dry-run removed {path.name}")
            self.assertEqual(path.read_bytes(), contents)
        self.assertFalse(self.log.exists(), "dry-run must not invoke the Qwen CLI")

    def test_dry_run_does_not_stamp_a_template(self) -> None:
        self.template.write_text(
            '{"name":"tokenless","version":"@VERSION@"}', encoding="utf-8"
        )
        before = self.template.read_bytes(), self.settings.read_bytes()

        result = self.run_install(dry_run=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DRY-RUN:", result.stdout)
        self.assertFalse(self.manifest.exists(), "dry-run created a manifest")
        self.assertFalse(self.installed.exists())
        self.assertFalse(self.log.exists())
        self.assertEqual(
            (self.template.read_bytes(), self.settings.read_bytes()), before
        )

    def test_dry_run_rejects_missing_manifest_and_template(self) -> None:
        result = self.run_install(dry_run=True)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("qwen-extension.json missing", result.stderr)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.manifest.exists())

    def test_real_install_stamps_links_and_cleans_legacy_hooks(self) -> None:
        self.template.write_text(
            '{"name":"tokenless","version":"@VERSION@"}', encoding="utf-8"
        )

        result = self.run_install(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.manifest.read_text())["version"], "1.2.3-test")
        self.assertEqual(self.installed.read_text().strip(), str(self.plugin))
        self.assertEqual(
            self.log.read_text().splitlines(),
            ["extensions list", f"extensions link {self.plugin}", "extensions list"],
        )
        settings = json.loads(self.settings.read_text())
        self.assertEqual(settings["theme"], "dark")
        self.assertEqual(
            settings["hooks"]["PostToolUse"], [{"hooks": [{"name": "user-hook"}]}]
        )

    def test_install_preserves_user_hooks_in_mixed_groups(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        user_hooks = [
            {"type": "command", "name": "user-audit", "command": "echo audit"},
            {"type": "command", "command": "echo unnamed", "timeout": 30},
            {"type": "command", "name": "user-log", "command": "echo log"},
        ]
        group = {
            "matcher": "^run_shell_command$",
            "sequential": True,
            "hooks": [
                user_hooks[0],
                {"name": "tokenless-rewrite", "command": "echo legacy"},
                user_hooks[1],
                {"name": "tokenless-response", "command": "echo legacy"},
                user_hooks[2],
            ],
        }
        user_group = {"matcher": "read_file", "hooks": [user_hooks[0]]}
        empty_group = {"matcher": "write_file", "hooks": []}
        settings = {
            "theme": "dark",
            "hooks": {
                "PostToolUse": [
                    group,
                    {"hooks": [{"name": "tokenless-response"}]},
                    user_group,
                    empty_group,
                ],
                "PreToolUse": [user_group],
            },
        }
        self.settings.write_text(json.dumps(settings), encoding="utf-8")

        result = self.run_install(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(self.settings.read_text()),
            {
                "theme": "dark",
                "hooks": {
                    "PostToolUse": [
                        {**group, "hooks": user_hooks},
                        user_group,
                        empty_group,
                    ],
                    "PreToolUse": [user_group],
                },
            },
        )

    def test_install_removes_hooks_key_when_only_tokenless_hooks_remain(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        self.settings.write_text(
            json.dumps(
                {
                    "theme": "dark",
                    "hooks": {
                        "PostToolUse": [{"hooks": [{"name": "tokenless-response"}]}],
                        "PreToolUse": [{"hooks": [{"name": "tokenless-rewrite"}]}],
                    },
                }
            ),
            encoding="utf-8",
        )

        result = self.run_install(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.settings.read_text()), {"theme": "dark"})

    def test_install_cleans_legacy_hooks_and_preserves_malformed_entries(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        retained_hooks = [
            {"name": 123, "command": "echo numeric"},
            {"name": None, "command": "echo null"},
            "unexpected hook",
            None,
            {"name": "user-hook", "command": "echo user"},
            {"name": "tokenlessx", "command": "echo similar"},
        ]
        group = {
            "matcher": "run_shell_command",
            "sequential": True,
            "custom": {"preserve": True},
            "hooks": [
                {"name": "tokenless-response", "command": "echo legacy"},
                *retained_hooks,
                {"name": "tokenless-rewrite", "command": "echo legacy"},
            ],
        }
        malformed_group = {"matcher": "read_file", "hooks": "not-a-list"}
        settings = {
            "theme": "dark",
            "hooks": {
                "PostToolUse": ["unexpected group", group, malformed_group, None],
                "PreToolUse": [{"hooks": [{"name": "tokenless-rewrite"}]}],
                "OtherEvent": {"unexpected": "not-a-list"},
            },
        }
        self.settings.write_text(json.dumps(settings), encoding="utf-8")

        result = self.run_install(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.installed.read_text().strip(), str(self.plugin))
        self.assertEqual(
            json.loads(self.settings.read_text()),
            {
                "theme": "dark",
                "hooks": {
                    "PostToolUse": [
                        "unexpected group",
                        {**group, "hooks": retained_hooks},
                        malformed_group,
                        None,
                    ],
                    "PreToolUse": [],
                    "OtherEvent": {"unexpected": "not-a-list"},
                },
            },
        )

    def test_install_preserves_malformed_settings_bytes_without_matching_hooks(
        self,
    ) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        cases = [
            '{ "theme": "dark", "hooks": [] }\n',
            '{ "hooks": {"PostToolUse": ["unexpected group", '
            '{"hooks": [{"name": null}, {"name": 123}, "unexpected hook"]}]}}\n',
        ]
        for content in cases:
            with self.subTest(settings=content):
                self.settings.write_text(content, encoding="utf-8")
                before = self.settings.read_bytes()

                result = self.run_install(dry_run=False)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.installed.read_text().strip(), str(self.plugin))
                self.assertEqual(self.settings.read_bytes(), before)

    def test_install_preserves_falsy_malformed_events_when_legacy_group_is_removed(
        self,
    ) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        for malformed in (None, False, "", {}):
            with self.subTest(malformed=malformed):
                settings = {
                    "theme": "dark",
                    "hooks": {
                        "PostToolUse": [{"hooks": [{"name": "tokenless-response"}]}],
                        "OtherEvent": malformed,
                    },
                }
                self.settings.write_text(json.dumps(settings), encoding="utf-8")

                result = self.run_install(dry_run=False)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    json.loads(self.settings.read_text()),
                    {
                        "theme": "dark",
                        "hooks": {"PostToolUse": [], "OtherEvent": malformed},
                    },
                )

    def test_install_without_tokenless_hooks_preserves_settings_bytes(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        self.settings.write_text(
            '{ "theme": "dark", "hooks": {"PostToolUse": '
            '[{"hooks": [{"command": "echo unnamed"}]}], "PreToolUse": []} }\n',
            encoding="utf-8",
        )
        before = self.settings.read_bytes()

        result = self.run_install(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.settings.read_bytes(), before)

    def test_failed_install_preserves_legacy_hooks(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        self.cli.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
        before = self.settings.read_bytes()

        result = self.run_install(dry_run=False)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("qwen extensions link failed", result.stderr)
        self.assertEqual(self.settings.read_bytes(), before)

    def test_real_reinstall_still_unlinks_before_linking(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        self.installed.write_text("original registration", encoding="utf-8")

        result = self.run_install(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.installed.read_text().strip(), str(self.plugin))
        self.assertEqual(
            self.log.read_text().splitlines(),
            [
                "extensions list",
                "extensions uninstall tokenless",
                f"extensions link {self.plugin}",
                "extensions list",
            ],
        )

    def run_uninstall(
        self, dry_run: bool, *, cli_available: bool = True
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(UNINSTALLER)],
            env={
                **os.environ,
                "HOME": str(self.home),
                "QWEN_BIN": str(
                    self.cli if cli_available else self.root / "missing-qwen"
                ),
                "QWEN_TEST_ROOT": str(self.root),
                "ANOLISA_DRY_RUN": "1" if dry_run else "0",
                "ANOLISA_COMPONENT": "tokenless",
                "ANOLISA_TARGET": "qwencode",
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def test_manual_cleanup_removes_only_tokenless_enablement(self) -> None:
        path = self.home / ".qwen/extension-enablement.json"
        path.write_text('{"tokenless": {}, "other": {"overrides": ["a"]}}', encoding="utf-8")
        result = self.run_uninstall(dry_run=False, cli_available=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"other": {"overrides": ["a"]}})
        before = path.stat().st_ino
        result = self.run_uninstall(dry_run=False, cli_available=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(path.stat().st_ino, before)

    def test_manual_cleanup_preserves_other_extension_data_and_permissions(self) -> None:
        path = self.home / ".qwen/extension-enablement.json"
        other = '{"overrides":{"k":1,"k":2},"weight":1.234567890123456789}'
        for mode in (0o640, 0o644):
            with self.subTest(mode=mode):
                path.write_text('{"other":' + other + ',"tokenless":{}}', encoding="utf-8")
                path.chmod(mode)
                result = self.run_uninstall(dry_run=False, cli_available=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
                self.assertTrue(path.read_bytes().endswith(b"\n"))
                self.assertIn(other, path.read_text(encoding="utf-8"))
                self.assertIn(f"updated {path}", result.stdout)
                retry = self.run_uninstall(dry_run=False, cli_available=False)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertNotIn(f"updated {path}", retry.stdout)

    def test_manual_cleanup_handles_escaped_names_and_nested_values(self) -> None:
        path = self.home / ".qwen/extension-enablement.json"
        path.write_text(
            r' { "a:b" : [1, {"text":"},\""}], "token\u006cess" : {}, "z":true } ',
            encoding="utf-8",
        )
        result = self.run_uninstall(dry_run=False, cli_available=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(path.read_text(encoding="utf-8")),
            {"a:b": [1, {"text": '},"'}], "z": True},
        )

    def test_manual_cleanup_reports_partial_progress_and_retry(self) -> None:
        path = self.home / ".qwen/extension-enablement.json"
        path.write_text('{"tokenless":{}}', encoding="utf-8")
        extension = self.home / ".qwen/extensions/tokenless"
        extension.mkdir(parents=True)
        (extension / "qwen-extension.json").write_text('{"name":"tokenless"}', encoding="utf-8")
        extension.chmod(0o555)
        try:
            if os.access(extension, os.W_OK):
                self.skipTest("requires a user without write access to read-only directories")
            result = self.run_uninstall(dry_run=False, cli_available=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(f"updated {path}", result.stdout)
            self.assertNotIn(f"removed {extension}", result.stdout)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {})
        finally:
            extension.chmod(0o755)
        retry = self.run_uninstall(dry_run=False, cli_available=False)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertIn(f"removed {extension}", retry.stdout)
        self.assertNotIn(f"updated {path}", retry.stdout)

    def test_manual_cleanup_rejects_ambiguous_enablement_before_removal(self) -> None:
        path = self.home / ".qwen/extension-enablement.json"
        extension = self.home / ".qwen/extensions/tokenless"
        extension.mkdir(parents=True)
        manifest = extension / "qwen-extension.json"
        manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        for content in (
            '{"other":1,"other":2}',
            r'{"tokenless":{},"token\u006cess":{}}',
            '{"other":NaN,"tokenless":{}}',
            '[]',
            '{',
        ):
            with self.subTest(content=content):
                path.write_text(content, encoding="utf-8")
                result = self.run_uninstall(dry_run=False, cli_available=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"Invalid enablement mapping at {path}", result.stderr)
                self.assertTrue(manifest.is_file())
                self.assertEqual(path.read_text(encoding="utf-8"), content)

    def test_dry_run_uninstall_preserves_extension_and_skips_cli(self) -> None:
        self.installed.write_text("original registration", encoding="utf-8")
        extension_dir = self.home / ".qwen" / "extensions" / "tokenless"
        extension_dir.mkdir(parents=True)
        extension_file = extension_dir / "qwen-extension.json"
        extension_file.write_text('{"name":"tokenless"}', encoding="utf-8")

        result = self.run_uninstall(dry_run=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DRY-RUN:", result.stdout)
        self.assertFalse(
            self.log.exists(), "dry-run uninstall must not invoke the Qwen CLI"
        )
        self.assertTrue(
            self.installed.exists(),
            "dry-run uninstalled the live extension registration",
        )
        self.assertTrue(
            extension_file.exists(), "dry-run removed the extension directory"
        )

    def test_real_uninstall_removes_the_extension(self) -> None:
        self.installed.write_text("registration", encoding="utf-8")

        result = self.run_uninstall(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("extensions uninstall tokenless", self.log.read_text())
        self.assertFalse(self.installed.exists())

    def create_link_registration(self) -> Path:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        extension = self.home / ".qwen/extensions/tokenless"
        extension.mkdir(parents=True)
        metadata = extension / ".qwen-extension-install.json"
        metadata.write_text(
            json.dumps({"source": str(self.plugin), "type": "link"}),
            encoding="utf-8",
        )
        return metadata

    def create_dangling_registration(self) -> Path:
        extension = self.home / ".qwen/extensions/tokenless"
        extension.parent.mkdir(parents=True)
        extension.symlink_to(self.root / "missing-source", target_is_directory=True)
        return extension

    def test_cli_uninstall_rejects_dangling_registration_link(self) -> None:
        extension = self.create_dangling_registration()
        source = extension.readlink()
        for status in (0, 1):
            with self.subTest(cli_status=status):
                self.uninstall_status.write_text(str(status), encoding="utf-8")

                result = self.run_uninstall(dry_run=False)

                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("plugin removal is incomplete", result.stderr)
                self.assertNotIn("plugin removed via qwen CLI", result.stdout)
                self.assertTrue(extension.is_symlink())
                self.assertEqual(extension.readlink(), source)

    def test_cli_uninstall_removes_dangling_registration_link(self) -> None:
        extension = self.create_dangling_registration()

        result = self.run_uninstall(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(extension.is_symlink())
        self.assertIn("plugin removed via qwen CLI", result.stdout)

    def test_cli_uninstall_succeeds_when_registration_is_already_absent(self) -> None:
        self.uninstall_status.write_text("1", encoding="utf-8")

        result = self.run_uninstall(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("extensions uninstall tokenless", self.log.read_text())

    def test_cli_dry_run_preserves_dangling_registration_link(self) -> None:
        extension = self.create_dangling_registration()
        source = extension.readlink()

        result = self.run_uninstall(dry_run=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DRY-RUN:", result.stdout)
        self.assertFalse(self.log.exists())
        self.assertTrue(extension.is_symlink())
        self.assertEqual(extension.readlink(), source)

    def test_manual_uninstall_rejects_remaining_link_registration(self) -> None:
        metadata = self.create_link_registration()
        before = metadata.read_bytes()

        result = self.run_uninstall(dry_run=False, cli_available=False)

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Qwen CLI required for linked extension", result.stderr)
        self.assertIn("plugin removal is incomplete", result.stderr)
        self.assertNotIn("manual cleanup complete", result.stdout)
        self.assertEqual(metadata.read_bytes(), before)
        self.assertTrue(self.manifest.exists())
        self.assertFalse(self.log.exists())

    def test_manual_uninstall_rejects_dangling_registration_link(self) -> None:
        extension = self.home / ".qwen/extensions/tokenless"
        extension.parent.mkdir(parents=True)
        source = self.root / "missing-source"
        extension.symlink_to(source, target_is_directory=True)

        result = self.run_uninstall(dry_run=False, cli_available=False)

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("plugin removal is incomplete", result.stderr)
        self.assertTrue(extension.is_symlink())
        self.assertEqual(extension.readlink(), source)

    def test_manual_uninstall_cleans_empty_registration_on_retry(self) -> None:
        extension = self.home / ".qwen/extensions/tokenless"
        extension.mkdir(parents=True)

        result = self.run_uninstall(dry_run=False, cli_available=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(extension.exists())

    def test_manual_uninstall_succeeds_without_registration(self) -> None:
        result = self.run_uninstall(dry_run=False, cli_available=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("manual cleanup complete", result.stdout)
        self.assertFalse(self.log.exists())

    def test_manual_uninstall_removes_legacy_extension(self) -> None:
        extension = self.home / ".qwen/extensions/tokenless"
        extension.mkdir(parents=True)
        (extension / "qwen-extension.json").write_text(
            '{"name":"tokenless"}', encoding="utf-8"
        )
        unrelated = extension.parent / "user-extension"
        unrelated.mkdir()
        user_manifest = unrelated / "qwen-extension.json"
        user_manifest.write_text('{"name":"user-extension"}', encoding="utf-8")
        before = user_manifest.read_bytes()

        result = self.run_uninstall(dry_run=False, cli_available=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(extension.exists())
        self.assertEqual(user_manifest.read_bytes(), before)

    def test_manual_uninstall_leaves_other_extensions_intact(self) -> None:
        extensions = self.home / ".qwen/extensions"
        files = {
            "reports/qwen-extension.json": {
                "name": "reports",
                "author": {"name": "tokenless"},
            },
            "notes/.qwen-extension-install.json": {"source": {"name": "tokenless"}},
            "tokenless-manual/qwen-extension.json": {"name": "tokenless"},
        }
        for relative, payload in files.items():
            path = extensions / relative
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(payload), encoding="utf-8")
            (path.parent / "notes.txt").write_text("keep me", encoding="utf-8")

        result = self.run_uninstall(dry_run=False, cli_available=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        for relative, payload in files.items():
            with self.subTest(registration=relative):
                path = extensions / relative
                self.assertTrue(path.is_file(), result.stdout)
                self.assertEqual(path.read_text(), json.dumps(payload))
                self.assertEqual((path.parent / "notes.txt").read_text(), "keep me")

    def test_manual_uninstall_keeps_ambiguous_registration(self) -> None:
        extension = self.home / ".qwen/extensions/tokenless"
        for files in (
            {"qwen-extension.json": '{"name":"other","author":{"name":"tokenless"}}'},
            {"qwen-extension.json": '{"name":"tokenless",'},
            {"qwen-extension.json": '{"name":"other","name":"tokenless"}'},
            {".qwen-extension-install.json": '{"name":"tokenless","type":"link"}'},
            {
                "qwen-extension.json": '{"name":"other"}',
                ".qwen-extension-install.json": '{"name":"tokenless"}',
            },
            {"qwen-extension.json": '{"name":"tokenless"}', "notes.txt": "keep me"},
        ):
            with self.subTest(files=files):
                extension.mkdir(parents=True)
                for name, content in files.items():
                    (extension / name).write_text(content, encoding="utf-8")
                result = self.run_uninstall(dry_run=False, cli_available=False)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("plugin removal is incomplete", result.stderr)
                for name, content in files.items():
                    self.assertEqual((extension / name).read_text(), content)
                shutil.rmtree(extension)

    def test_manual_uninstall_preserves_linked_manifest(self) -> None:
        extension = self.home / ".qwen/extensions/tokenless"
        extension.mkdir(parents=True)
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        link = extension / "qwen-extension.json"
        link.symlink_to(self.manifest)

        result = self.run_uninstall(dry_run=False, cli_available=False)

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(link.is_symlink())
        self.assertEqual(self.manifest.read_text(), '{"name":"tokenless"}')

    def test_manual_uninstall_accepts_legacy_metadata(self) -> None:
        extension = self.home / ".qwen/extensions/tokenless"
        extension.mkdir(parents=True)
        (extension / ".qwen-extension-install.json").write_text(
            '{"name" : "tokenless"}', encoding="utf-8"
        )

        result = self.run_uninstall(dry_run=False, cli_available=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(extension.exists())

    def test_manual_dry_run_preserves_link_registration(self) -> None:
        metadata = self.create_link_registration()
        before = metadata.read_bytes(), self.manifest.read_bytes()

        result = self.run_uninstall(dry_run=True, cli_available=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DRY-RUN:", result.stdout)
        self.assertEqual((metadata.read_bytes(), self.manifest.read_bytes()), before)
        self.assertFalse(self.log.exists())

    def test_public_uninstall_keeps_link_resources_until_cli_retry(self) -> None:
        metadata = self.create_link_registration()
        sibling = metadata.parent.parent / "reports"
        sibling.mkdir()
        (sibling / "qwen-extension.json").write_text(
            '{"name":"reports","author":{"name":"tokenless"}}', encoding="utf-8"
        )
        notes = sibling / "notes.txt"
        notes.write_text("user data", encoding="utf-8")
        receipt, package = self.create_public_uninstall_receipt()
        before = {
            path: path.read_bytes()
            for path in (receipt, metadata, self.manifest, notes)
        }

        result = self.run_public_uninstall(receipt, cli_available=False)

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("plugin removal is incomplete", result.stderr)
        self.assertNotIn("Deregistered the qwencode adapter", result.stdout)
        for path, content in before.items():
            self.assertEqual(path.read_bytes(), content)
        self.assertTrue((self.plugin / "scripts/uninstall.sh").exists())
        self.assertFalse(package.exists())

        result = self.run_public_uninstall(receipt, cli_available=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(metadata.parent.exists())
        self.assertEqual(notes.read_text(), "user data")
        self.assertFalse(self.plugin.parent.exists())
        self.assertFalse(receipt.exists())

    def create_public_uninstall_receipt(self) -> tuple[Path, Path]:
        adapters = self.plugin.parent
        scripts = self.plugin / "scripts"
        scripts.mkdir()
        shutil.copy2(UNINSTALLER, scripts / "uninstall.sh")
        marker = "curl-installer:qwen-link-test"
        (adapters / ".tokenless-owner").write_text(marker + "\n", encoding="utf-8")
        manifest = adapters / "manifest.json"
        manifest.write_text('{"version":"1.2.3-test"}\n', encoding="utf-8")
        prefix = self.root / "npm-prefix"
        package = prefix / "lib/node_modules/anolisa-tokenless"
        package.mkdir(parents=True)
        (package / ".tokenless-owner").write_text(marker + "\n", encoding="utf-8")
        binaries = self.root / "bin"
        binaries.mkdir()
        npm = binaries / "npm"
        npm.write_text(
            "#!/usr/bin/env bash\n"
            "set -eu\n"
            'test "$1" = uninstall\n'
            'rm -rf "$QWEN_TEST_ROOT/npm-prefix/lib/node_modules/anolisa-tokenless"\n',
            encoding="utf-8",
        )
        npm.chmod(0o755)
        receipt = self.root / "install-receipt"
        receipt.write_text(
            "\n".join(
                [
                    "schema=3",
                    "install_id=qwen-link-test",
                    "method=npm",
                    "version=1.2.3-test",
                    f"npm_prefix={prefix}",
                    f"npm_pkg_owner={marker}",
                    f"adapters_dir={adapters}",
                    f"adapters_dir_owner={marker}",
                    "adapters_dir_digest="
                    + hashlib.sha256(manifest.read_bytes()).hexdigest(),
                    "",
                ]
            ),
            encoding="utf-8",
        )
        return receipt, package

    def test_public_uninstall_keeps_dangling_link_resources_until_cli_retry(
        self,
    ) -> None:
        extension = self.create_dangling_registration()
        source = extension.readlink()
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        receipt, package = self.create_public_uninstall_receipt()
        script = self.plugin / "scripts/uninstall.sh"
        before = {path: path.read_bytes() for path in (receipt, script, self.manifest)}
        self.uninstall_status.write_text("1", encoding="utf-8")

        result = self.run_public_uninstall(receipt, cli_available=True)

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("plugin removal is incomplete", result.stderr)
        self.assertNotIn("Deregistered the qwencode adapter", result.stdout)
        for path, content in before.items():
            self.assertEqual(path.read_bytes(), content)
        self.assertTrue(extension.is_symlink())
        self.assertEqual(extension.readlink(), source)
        self.assertFalse(package.exists())

        self.uninstall_status.unlink()
        result = self.run_public_uninstall(receipt, cli_available=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(extension.is_symlink())
        self.assertFalse(self.plugin.parent.exists())
        self.assertFalse(receipt.exists())

    def run_public_uninstall(
        self, receipt: Path, *, cli_available: bool
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(PUBLIC_UNINSTALLER)],
            env={
                **os.environ,
                "HOME": str(self.home),
                "PATH": str(self.root / "bin") + os.pathsep + os.environ["PATH"],
                "QWEN_BIN": str(
                    self.cli if cli_available else self.root / "missing-qwen"
                ),
                "QWEN_TEST_ROOT": str(self.root),
                "TOKENLESS_RECEIPT": str(receipt),
                "ANOLISA_DRY_RUN": "0",
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )


    def test_detect_treats_an_unstamped_template_as_installable(self) -> None:
        self.prepare_detector()
        self.manifest.unlink()
        self.template.write_text(
            '{"name":"tokenless","version":"@VERSION@"}', encoding="utf-8"
        )

        result = self.run_adapter_script(DETECTOR, str(self.cli))

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("stamp-adapter-templates", result.stdout)
        self.assertIn("not installed (ready to install)", result.stdout)

    def test_detect_requires_the_manifest_or_its_template(self) -> None:
        self.prepare_detector()
        self.manifest.unlink()
        self.template.unlink(missing_ok=True)

        result = self.run_adapter_script(DETECTOR, str(self.cli))

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("qwen-extension.json", result.stdout)


if __name__ == "__main__":
    unittest.main()
