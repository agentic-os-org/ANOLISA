#!/usr/bin/env python3
"""Exercise Qwen Code installation against an isolated CLI and profile."""

import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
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
        (self.home / ".qwen/extensions").mkdir(parents=True)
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

    def run_install(
        self, dry_run: bool, *, preexec_fn=None, extra_env=None
    ) -> subprocess.CompletedProcess[str]:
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
                **(extra_env or {}),
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            preexec_fn=preexec_fn,
        )

    def run_install_with_injection(self, source: str) -> subprocess.CompletedProcess[str]:
        fault_dir = Path(tempfile.mkdtemp(prefix="fault-", dir=self.root))
        (fault_dir / "sitecustomize.py").write_text(source, encoding="utf-8")
        pythonpath = os.pathsep.join(
            path for path in (str(fault_dir), os.environ.get("PYTHONPATH", "")) if path
        )
        return self.run_install(dry_run=False, extra_env={"PYTHONPATH": pythonpath})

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
            '[]\n',
            'null\n',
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
                self.assertEqual(path.read_bytes(), ('{"other":' + other + "}").encode())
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

    def test_manual_cleanup_preserves_layout_and_nested_tokenless(self) -> None:
        path = self.home / ".qwen/extension-enablement.json"
        other = '    "other": {\r\n        "tokenless": true\r\n    }'
        original = '{\r\n' + other + ',\r\n    "tokenless": {}\r\n}\r\n'
        path.write_bytes(original.encode())
        result = self.run_uninstall(dry_run=False, cli_available=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(path.read_bytes(), ('{\r\n' + other + '\r\n}\r\n').encode())

    def test_manual_cleanup_keeps_enablement_symlink_and_metadata(self) -> None:
        path = self.home / ".qwen/extension-enablement.json"
        real = self.home / "shared.json"
        real.write_bytes(b'{"tokenless":{}, "other":true}\n')
        real.chmod(0o640)
        path.symlink_to("../shared.json")
        # Still exercise symlink handling on filesystems without user xattrs.
        check_xattr = False
        if hasattr(os, "setxattr"):
            try:
                os.setxattr(real, "user.qwen-test", b"extension-metadata")
                check_xattr = True
            except OSError as error:
                if error.errno not in (errno.ENOTSUP, errno.EPERM, errno.EACCES):
                    raise
        before = real.stat()
        result = self.run_uninstall(dry_run=False, cli_available=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(path.is_symlink())
        self.assertEqual(real.read_bytes(), b'{ "other":true}\n')
        if check_xattr:
            self.assertEqual(os.getxattr(real, "user.qwen-test"), b"extension-metadata")
        after = real.stat()
        self.assertEqual(after.st_mode, before.st_mode)
        self.assertEqual((after.st_uid, after.st_gid), (before.st_uid, before.st_gid))

    def test_manual_cleanup_rejects_hardlinked_enablement(self) -> None:
        path = self.home / ".qwen/extension-enablement.json"
        path.write_bytes(b'{"tokenless":{}}')
        alias = self.home / "alias"
        os.link(path, alias)
        result = self.run_uninstall(dry_run=False, cli_available=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("multiple hard links", result.stderr)
        self.assertTrue(path.samefile(alias))
        self.assertEqual(path.read_bytes(), b'{"tokenless":{}}')

    def test_manual_cleanup_retries_after_enablement_already_updated(self) -> None:
        path = self.home / ".qwen/extension-enablement.json"
        path.write_bytes(b'{"other":{}}')
        extension = self.home / ".qwen/extensions/tokenless"
        extension.mkdir(parents=True)
        (extension / "qwen-extension.json").write_bytes(b'{"name":"tokenless"}')
        result = self.run_uninstall(dry_run=False, cli_available=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"removed {extension}", result.stdout)
        self.assertNotIn(f"updated {path}", result.stdout)
        self.assertFalse(extension.exists())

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
        extension.parent.mkdir(parents=True, exist_ok=True)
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
        extension.parent.mkdir(parents=True, exist_ok=True)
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

    @unittest.skipUnless(os.name == "posix", "requires POSIX file size limits")
    def test_write_failure_preserves_settings_and_warns(self) -> None:
        import resource

        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        settings = json.loads(self.settings.read_text(encoding="utf-8"))
        settings["user-settings"] = "important" * 3000
        self.settings.write_text(json.dumps(settings), encoding="utf-8")
        before = self.settings.read_bytes()
        before_entries = set(self.settings.parent.iterdir())

        def limit_file_size() -> None:
            resource.setrlimit(resource.RLIMIT_FSIZE, (1024, 1024))

        result = self.run_install(dry_run=False, preexec_fn=limit_file_size)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.installed.exists(), "extension should already be linked")
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(set(self.settings.parent.iterdir()), before_entries)
        self.assertIn("WARNING", result.stderr)
        self.assertIn("hook", result.stderr)

    def test_replace_failure_preserves_settings_and_removes_temporary_file(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        before = self.settings.read_bytes()
        before_entries = set(self.settings.parent.iterdir())
        result = self.run_install_with_injection(
            "import os\n"
            "def fail_replace(*args, **kwargs):\n"
            "    raise OSError('simulated replacement failure')\n"
            "os.replace = fail_replace\n"
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(set(self.settings.parent.iterdir()), before_entries)
        self.assertIn("WARNING", result.stderr)
        self.assertIn("simulated replacement failure", result.stderr)

    def test_macos_acl_verdicts_fail_closed_before_writing(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        before = self.settings.read_bytes()
        original_inode = self.settings.stat().st_ino
        before_entries = set(self.settings.parent.iterdir())
        for verdict in ("source_acl", "inherited_acl", "inspection_error"):
            with self.subTest(verdict=verdict):
                result = self.run_install_with_injection(
                    "import ctypes, errno, json, sys\n"
                    f"verdict = {verdict!r}\n"
                    "calls = 0\n"
                    "class Function:\n"
                    "    def __init__(self, func): self.func = func\n"
                    "    def __call__(self, *args): return self.func(*args)\n"
                    "def get_acl(fd):\n"
                    "    global calls\n"
                    "    calls += 1\n"
                    "    if verdict == 'inspection_error':\n"
                    "        ctypes.set_errno(errno.EACCES); return None\n"
                    "    if verdict == 'source_acl' or calls == 2: return 1\n"
                    "    ctypes.set_errno(errno.ENOENT); return None\n"
                    "class Libc:\n"
                    "    acl_get_fd = Function(get_acl)\n"
                    "    acl_free = Function(lambda acl: 0)\n"
                    "ctypes.CDLL = lambda *args, **kwargs: Libc()\n"
                    "def forbid_dump(*args, **kwargs):\n"
                    "    raise AssertionError('data written before ACL verdict')\n"
                    "json.dump = forbid_dump\n"
                    "sys.platform = 'darwin'\n"
                )

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.settings.read_bytes(), before)
                self.assertEqual(self.settings.stat().st_ino, original_inode)
                self.assertEqual(set(self.settings.parent.iterdir()), before_entries)
                self.assertIn("native macOS ACL", result.stderr)
                self.assertIn("left unchanged", result.stderr)
                self.assertNotIn("data written before ACL verdict", result.stderr)

    @unittest.skipUnless(sys.platform == "darwin", "requires native macOS ACLs")
    def test_macos_settings_acl_is_preserved_without_replacement(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        subprocess.run(
            ["chmod", "+a", "everyone deny execute", str(self.settings)], check=True
        )
        before = self.settings.read_bytes()
        original_inode = self.settings.stat().st_ino
        acl_before = subprocess.check_output(["ls", "-le", str(self.settings)])
        self.assertIn(b"deny execute", acl_before)

        result = self.run_install(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(self.settings.stat().st_ino, original_inode)
        self.assertEqual(
            subprocess.check_output(["ls", "-le", str(self.settings)]), acl_before
        )
        self.assertIn("native macOS ACL", result.stderr)
        self.assertIn("left unchanged", result.stderr)

    @unittest.skipUnless(sys.platform == "darwin", "requires native macOS ACLs")
    def test_macos_inherited_acl_is_rejected_before_staging_data(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        before = self.settings.read_bytes()
        original_inode = self.settings.stat().st_ino
        before_entries = set(self.settings.parent.iterdir())
        subprocess.run(
            ["chmod", "+a", "everyone allow read,file_inherit", str(self.settings.parent)],
            check=True,
        )
        result = self.run_install_with_injection(
            "import os\n"
            "original_unlink = os.unlink\n"
            "log = os.path.join(os.environ['QWEN_TEST_ROOT'], 'staged-size')\n"
            "def unlink(path, *args, **kwargs):\n"
            "    if os.path.basename(path).startswith('.settings.json.'):\n"
            "        with open(log, 'w') as f: f.write(str(os.stat(path).st_size))\n"
            "    return original_unlink(path, *args, **kwargs)\n"
            "os.unlink = unlink\n"
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(self.settings.stat().st_ino, original_inode)
        self.assertEqual(set(self.settings.parent.iterdir()), before_entries)
        self.assertEqual((self.root / "staged-size").read_text(), "0")
        self.assertIn("native macOS ACL", result.stderr)
        self.assertIn("left unchanged", result.stderr)

    @unittest.skipUnless(os.name == "posix", "requires POSIX permissions")
    def test_read_only_settings_are_preserved_with_warning(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        self.settings.chmod(0o444)
        if os.access(self.settings, os.W_OK):
            self.skipTest("requires a user without write access to the settings file")
        before = self.settings.read_bytes()
        original_inode = self.settings.stat().st_ino
        before_entries = set(self.settings.parent.iterdir())

        result = self.run_install(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.installed.exists())
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(self.settings.stat().st_ino, original_inode)
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o444)
        self.assertEqual(set(self.settings.parent.iterdir()), before_entries)
        self.assertIn("WARNING", result.stderr)
        self.assertIn("left unchanged", result.stderr)
        self.assertNotIn("Cleaned up tokenless hook entries", result.stdout)

    @unittest.skipUnless(os.name == "posix", "requires POSIX symlinks and permissions")
    def test_settings_symlink_and_target_permissions_are_preserved(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        target = self.root / "shared-settings.json"
        target.write_bytes(self.settings.read_bytes())
        target.chmod(0o640)
        if os.geteuid() == 0:
            os.chown(target, -1, 65534)
        original_owner = (target.stat().st_uid, target.stat().st_gid)
        self.settings.unlink()
        self.settings.symlink_to(target)

        result = self.run_install(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)
        self.assertEqual((target.stat().st_uid, target.stat().st_gid), original_owner)
        settings = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(settings["hooks"]["PostToolUse"], [{"hooks": [{"name": "user-hook"}]}])

    @unittest.skipUnless(os.name == "posix", "requires POSIX hard links")
    def test_hardlinked_settings_are_preserved_with_warning(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        alias = self.root / "linked-settings.json"
        os.link(self.settings, alias)
        before = self.settings.read_bytes()

        result = self.run_install(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(alias.read_bytes(), before)
        self.assertTrue(os.path.samefile(self.settings, alias))
        self.assertIn("WARNING", result.stderr)
        self.assertIn("multiple hard links", result.stderr)

    @unittest.skipUnless(os.name == "posix", "requires POSIX file ownership")
    def test_owner_preservation_failure_explains_why_settings_are_unchanged(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        before = self.settings.read_bytes()
        before_entries = set(self.settings.parent.iterdir())
        result = self.run_install_with_injection(
            "import errno, os, stat\n"
            "original_fstat = os.fstat\n"
            "def other_owner(fd):\n"
            "    current = original_fstat(fd)\n"
            "    values = list(current)\n"
            "    source = os.path.join(os.environ['HOME'], '.qwen', 'settings.json')\n"
            "    if stat.S_ISREG(current.st_mode) and current.st_ino != os.stat(source).st_ino:\n"
            "        values[4] = current.st_uid + 1\n"
            "    return os.stat_result(values)\n"
            "def deny_chown(*args):\n"
            "    raise PermissionError(errno.EPERM, 'injected ownership denial')\n"
            "os.fstat, os.fchown = other_owner, deny_chown\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(set(self.settings.parent.iterdir()), before_entries)
        self.assertIn("cannot preserve settings owner/group", result.stderr)
        self.assertIn("left unchanged", result.stderr)

    @unittest.skipUnless(hasattr(os, "setxattr"), "requires extended attribute support")
    def test_settings_extended_attributes_are_preserved(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        try:
            os.setxattr(self.settings, "user.qwen-test", b"user-metadata")
        except OSError as error:
            self.skipTest(f"filesystem does not allow user extended attributes: {error}")

        result = self.run_install(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(os.getxattr(self.settings, "user.qwen-test"), b"user-metadata")
        settings = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(settings["hooks"]["PostToolUse"], [{"hooks": [{"name": "user-hook"}]}])

    @unittest.skipUnless(hasattr(os, "setxattr"), "requires extended attribute APIs")
    def test_settings_posix_acl_is_preserved(self) -> None:
        import struct

        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        # Linux POSIX ACL xattr with a named user and an explicit mask.
        entries = [(1, 6, 0xFFFFFFFF), (2, 4, 12345), (4, 4, 0xFFFFFFFF),
                   (16, 4, 0xFFFFFFFF), (32, 0, 0xFFFFFFFF)]
        acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
        try:
            os.setxattr(self.settings, "system.posix_acl_access", acl)
            original_acl = os.getxattr(self.settings, "system.posix_acl_access")
        except OSError as error:
            self.skipTest(f"filesystem does not allow POSIX ACLs: {error}")
        original_mode = self.settings.stat().st_mode & 0o777

        result = self.run_install(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(os.getxattr(self.settings, "system.posix_acl_access"), original_acl)
        self.assertEqual(self.settings.stat().st_mode & 0o777, original_mode)
        settings = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(settings["hooks"]["PostToolUse"], [{"hooks": [{"name": "user-hook"}]}])

    @unittest.skipUnless(
        hasattr(os, "setxattr") and os.name == "posix",
        "requires POSIX extended attribute APIs",
    )
    def test_default_acl_never_grants_new_access_to_temporary_settings(self) -> None:
        import struct

        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        # A searchable shared directory grants a named user access by default,
        # but the already-existing settings file has no named-user ACL.
        self.root.chmod(0o755)
        self.home.chmod(0o755)
        self.settings.parent.chmod(0o755)
        self.settings.chmod(0o640)
        named_uid = 12345 if os.geteuid() != 12345 else 12346
        entries = [
            (1, 7, 0xFFFFFFFF),
            (2, 4, named_uid),
            (4, 7, 0xFFFFFFFF),
            (16, 7, 0xFFFFFFFF),
            (32, 0, 0xFFFFFFFF),
        ]
        default_acl = struct.pack("<I", 2) + b"".join(
            struct.pack("<HHI", *entry) for entry in entries
        )
        try:
            os.setxattr(self.settings.parent, "system.posix_acl_default", default_acl)
        except OSError as error:
            self.skipTest(f"filesystem does not allow POSIX default ACLs: {error}")
        self.assertNotIn("system.posix_acl_access", os.listxattr(self.settings))

        # Inspect the real inherited ACL after each permission-changing syscall.
        # In particular this catches chmod temporarily enabling the named entry
        # before the inherited ACL is removed, even if the final file is safe.
        result = self.run_install_with_injection(
            "import errno, os, struct, tempfile\n"
            f"named_uid = {named_uid}\n"
            "directory = os.path.join(os.environ['HOME'], '.qwen')\n"
            "log = os.path.join(os.environ['QWEN_TEST_ROOT'], 'acl-observations')\n"
            "def observe(event):\n"
            "    for name in os.listdir(directory):\n"
            "        if not name.startswith('.settings.json.'): continue\n"
            "        path = os.path.join(directory, name)\n"
            "        try:\n"
            "            acl = os.getxattr(path, 'system.posix_acl_access')\n"
            "        except OSError as error:\n"
            "            if error.errno != errno.ENODATA: raise\n"
            "            acl = b''\n"
            "        entries = [struct.unpack_from('<HHI', acl, pos) "
            "for pos in range(4, len(acl), 8)]\n"
            "        named = [perm for tag, perm, uid in entries "
            "if tag == 2 and uid == named_uid]\n"
            "        mask = next((perm for tag, perm, uid in entries if tag == 16), 7)\n"
            "        with open(log, 'a') as output:\n"
            "            output.write('%s %d %d %d\\n' % "
            "(event, bool(named), (named[0] & mask) if named else 0, "
            "os.stat(path).st_mode & 7))\n"
            "original_mkstemp = tempfile.mkstemp\n"
            "def mkstemp(*args, **kwargs):\n"
            "    result = original_mkstemp(*args, **kwargs); observe('create'); return result\n"
            "tempfile.mkstemp = mkstemp\n"
            "for name in ('fchmod', 'fchown', 'setxattr', 'removexattr'):\n"
            "    original = getattr(os, name)\n"
            "    def wrapper(*args, _original=original, _name=name, **kwargs):\n"
            "        result = _original(*args, **kwargs); observe(_name); return result\n"
            "    setattr(os, name, wrapper)\n"
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        observations = [
            line.split()
            for line in (self.root / "acl-observations").read_text().splitlines()
        ]
        self.assertTrue(
            any(event == "create" and named == "1" for event, named, _, _ in observations)
        )
        self.assertTrue(any(event == "fchmod" for event, _, _, _ in observations))
        self.assertTrue(
            all(
                effective == "0" and other == "0"
                for _, _, effective, other in observations
            ),
            observations,
        )
        self.assertNotIn("system.posix_acl_access", os.listxattr(self.settings))
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o640)
        self.assertNotIn("WARNING", result.stderr)

    @unittest.skipUnless(
        os.name == "posix" and os.path.isdir("/proc/self/fd"),
        "requires Linux file descriptors and POSIX identities",
    )
    def test_owner_without_read_permission_cannot_read_staged_settings(self) -> None:
        if os.geteuid() != 0:
            self.skipTest("requires root to set up and exercise another file owner")
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        self.root.chmod(0o711)
        self.home.chmod(0o711)
        self.settings.parent.chmod(0o711)
        os.chown(self.settings, 65534, 65534)
        self.settings.chmod(0)
        result = self.run_install_with_injection(
            "import os\n"
            "original = os.fchown\n"
            "log = os.path.join(os.environ['QWEN_TEST_ROOT'], 'owner-access')\n"
            "def chown(fd, uid, gid):\n"
            "    original(fd, uid, gid)\n"
            "    target = os.readlink('/proc/self/fd/%d' % fd)\n"
            "    read_end, write_end = os.pipe()\n"
            "    child = os.fork()\n"
            "    if child == 0:\n"
            "        os.close(read_end)\n"
            "        os.setgid(gid); os.setuid(uid)\n"
            "        try:\n"
            "            with open(target, 'rb') as file: file.read()\n"
            "            answer = b'accessible'\n"
            "        except PermissionError:\n"
            "            answer = b'denied'\n"
            "        os.write(write_end, answer); os._exit(0)\n"
            "    os.close(write_end)\n"
            "    answer = os.read(read_end, 100)\n"
            "    os.close(read_end); os.waitpid(child, 0)\n"
            "    with open(log, 'wb') as output: output.write(answer)\n"
            "os.fchown = chown\n"
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "owner-access").read_bytes(), b"denied")
        self.assertEqual(self.settings.stat().st_uid, 65534)
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0)
        self.assertNotIn("WARNING", result.stderr)

    @unittest.skipUnless(hasattr(os, "setxattr"), "requires extended attribute APIs")
    def test_denied_non_acl_attributes_do_not_prevent_cleanup(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        before = self.settings.read_bytes()
        for operation, denied in (
            ("get-source", "security.denied"),
            ("get-destination", "security.denied"),
            ("set", "security.denied"),
            ("remove", "security.extra"),
        ):
            with self.subTest(operation=operation):
                self.settings.write_bytes(before)
                ops = self.root / "xattr-ops"
                ops.unlink(missing_ok=True)
                result = self.run_install_with_injection(
                    "import errno, os\n"
                    f"fail_op, denied = {operation!r}, {denied!r}\n"
                    "source = os.path.join(os.environ['HOME'], '.qwen', 'settings.json')\n"
                    "log = os.path.join(os.environ['QWEN_TEST_ROOT'], 'xattr-ops')\n"
                    "def record(operation, attr):\n"
                    "    with open(log, 'a') as f: f.write(operation + ':' + attr + '\\n')\n"
                    "    if (operation, attr) == (fail_op, denied):\n"
                    "        raise PermissionError(errno.EPERM, 'injected permission denial')\n"
                    "def list_attrs(path):\n"
                    "    return ['security.denied', 'user.preserved'] if path == source "
                    "else ['security.denied', 'security.extra']\n"
                    "def get_attr(path, attr):\n"
                    "    record('get-source' if path == source else 'get-destination', attr)\n"
                    "    return b'value' if path == source else b'different'\n"
                    "def set_attr(path, attr, value): record('set', attr)\n"
                    "def remove_attr(path, attr): record('remove', attr)\n"
                    "os.listxattr, os.getxattr = list_attrs, get_attr\n"
                    "os.setxattr, os.removexattr = set_attr, remove_attr\n"
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                settings = json.loads(self.settings.read_text(encoding="utf-8"))
                self.assertEqual(
                    settings["hooks"]["PostToolUse"], [{"hooks": [{"name": "user-hook"}]}]
                )
                self.assertIn(f"{operation}:{denied}", ops.read_text())
                self.assertIn("set:user.preserved", ops.read_text())
                self.assertIn("WARNING", result.stderr)
                self.assertIn(denied, result.stderr)

    @unittest.skipUnless(hasattr(os, "setxattr"), "requires extended attribute APIs")
    def test_denied_acl_preserves_original_settings(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        before = self.settings.read_bytes()
        before_entries = set(self.settings.parent.iterdir())
        result = self.run_install_with_injection(
            "import errno, os\n"
            "source = os.path.join(os.environ['HOME'], '.qwen', 'settings.json')\n"
            "os.listxattr = lambda path: ['system.posix_acl_access'] if path == source else []\n"
            "os.getxattr = lambda path, attr: b'acl'\n"
            "def deny_acl(path, attr, value):\n"
            "    raise PermissionError(errno.EPERM, 'injected ACL denial')\n"
            "os.setxattr = deny_acl\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(set(self.settings.parent.iterdir()), before_entries)
        self.assertIn("cannot preserve access control attribute", result.stderr)
        self.assertIn("left unchanged", result.stderr)

    def test_file_sync_failure_preserves_original_settings(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        before = self.settings.read_bytes()
        before_entries = set(self.settings.parent.iterdir())
        result = self.run_install_with_injection(
            "import os, stat\n"
            "original_fsync = os.fsync\n"
            "def fail_file_sync(fd):\n"
            "    if stat.S_ISREG(os.fstat(fd).st_mode):\n"
            "        raise OSError('injected file sync failure')\n"
            "    return original_fsync(fd)\n"
            "os.fsync = fail_file_sync\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(set(self.settings.parent.iterdir()), before_entries)
        self.assertIn("injected file sync failure", result.stderr)
        self.assertIn("left unchanged", result.stderr)

    def test_directory_sync_failure_reports_replacement(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        before_entries = set(self.settings.parent.iterdir())
        result = self.run_install_with_injection(
            "import os, stat\n"
            "original_fsync = os.fsync\n"
            "def fail_directory_sync(fd):\n"
            "    if stat.S_ISDIR(os.fstat(fd).st_mode):\n"
            "        raise OSError('injected directory sync failure')\n"
            "    return original_fsync(fd)\n"
            "os.fsync = fail_directory_sync\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        settings = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(settings["hooks"]["PostToolUse"], [{"hooks": [{"name": "user-hook"}]}])
        self.assertEqual(set(self.settings.parent.iterdir()), before_entries)
        self.assertIn("injected directory sync failure", result.stderr)
        self.assertIn("were replaced", result.stderr)
        self.assertNotIn("left unchanged", result.stderr)

    def test_sync_order_is_file_replace_directory(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        result = self.run_install_with_injection(
            "import os, stat\n"
            "original_sync, original_replace = os.fsync, os.replace\n"
            "log = os.path.join(os.environ['QWEN_TEST_ROOT'], 'sync-ops')\n"
            "def record(text):\n"
            "    with open(log, 'a') as f: f.write(text + '\\n')\n"
            "def sync(fd):\n"
            "    record('directory' if stat.S_ISDIR(os.fstat(fd).st_mode) else 'file')\n"
            "    return original_sync(fd)\n"
            "def replace(*args, **kwargs):\n"
            "    record('replace')\n"
            "    return original_replace(*args, **kwargs)\n"
            "os.fsync, os.replace = sync, replace\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.root / "sync-ops").read_text().splitlines(),
            ["file", "replace", "directory"],
        )

    def test_settings_without_hooks_are_not_rewritten_or_reported_as_error(self) -> None:
        self.manifest.write_text('{"name":"tokenless"}', encoding="utf-8")
        before = b'{"theme": "dark"}\n'
        self.settings.write_bytes(before)

        result = self.run_install(dry_run=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertNotIn("WARNING", result.stderr)
        self.assertNotIn("Cleaned up tokenless hook entries", result.stdout)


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
