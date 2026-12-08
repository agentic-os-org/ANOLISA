#!/usr/bin/env python3
"""Exercise Qwen Code installation against an isolated CLI and profile."""

import hashlib
import json
import os
import shutil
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
        self.cli = self.root / "qwen"
        self.cli.write_text(
            """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$QWEN_TEST_ROOT/qwen.log"
case "${1:-} ${2:-}" in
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
        ;;
    *) exit 2 ;;
esac
""",
            encoding="utf-8",
        )
        self.cli.chmod(0o755)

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
        receipt, package = self.create_public_uninstall_receipt()
        before = {
            path: path.read_bytes() for path in (receipt, metadata, self.manifest)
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


if __name__ == "__main__":
    unittest.main()
