"""Check prebuilt installation without changing memory's existing runtime policy."""

import json
import os
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

COMPONENT = Path(__file__).resolve().parents[1]


class PackagingLayout(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="agent-memory-layout-")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.source = self.work / "source"
        self.source.mkdir()
        shutil.copyfile(COMPONENT / "LICENSE", self.source / "LICENSE")
        for name in ("Makefile", "Cargo.toml"):
            shutil.copyfile(COMPONENT / name, self.source / name)
        for name in ("config", "packaging", "adapters"):
            shutil.copytree(
                COMPONENT / name,
                self.source / name,
                ignore=shutil.ignore_patterns("node_modules", "dist", "__pycache__", "coverage"),
            )
        plugin = self.source / "adapters/agent-memory/openclaw"
        (plugin / "dist").mkdir()
        (plugin / "dist/index.js").write_text("export default {};\n")
        (plugin / "node_modules").mkdir()
        (plugin / "node_modules/should-not-ship").write_text("development dependency\n")
        self.binary = self.work / "renamed-input"
        self.binary.write_text("fixture; never execute\n")
        self.binary.chmod(0o755)
        self.destination = self.work / "stage"
        self.traps = self.work / "traps"
        self.traps.mkdir()
        for command in ("cargo", "npm", "systemctl"):
            trap = self.traps / command
            trap.write_text("#!/bin/sh\necho unexpected-activation-or-build >&2\nexit 91\n")
            trap.chmod(0o755)

    def make(self, target: str, **values: str) -> subprocess.CompletedProcess[str]:
        settings = {
            "DESTDIR": str(self.destination),
            "BINARY": str(self.binary),
            "PREFIX": "/usr",
            "INSTALL_PROFILE": "system",
            **values,
        }
        return subprocess.run(
            [
                "make",
                "-s",
                "-C",
                str(self.source),
                *target.split(),
                *(f"{key}={value}" for key, value in settings.items()),
            ],
            env={**os.environ, "PATH": f"{self.traps}:{os.environ['PATH']}"},
            text=True,
            capture_output=True,
        )

    def test_core_installs_without_any_plugin_inputs(self) -> None:
        shutil.rmtree(self.source / "adapters")
        result = self.make("install-core")
        self.assertEqual(result.returncode, 0, result.stderr)
        files = {
            path.relative_to(self.destination).as_posix()
            for path in self.destination.rglob("*")
            if path.is_file()
        }
        self.assertEqual(
            files,
            {
                "usr/bin/agent-memory",
                "usr/lib/systemd/user/anolisa-memory@.service",
                "usr/lib/tmpfiles.d/anolisa-memory.conf",
                "usr/share/anolisa/agent-memory/default.toml",
                "usr/share/anolisa/agent-memory/mcp-servers/agent-memory.json",
                "usr/share/doc/agent-memory/LICENSE",
            },
        )
        self.assertFalse((self.destination / "usr/libexec").exists())
        self.assertNotIn("unexpected-activation-or-build", result.stderr)

    def test_plugins_install_without_core_inputs(self) -> None:
        self.binary.unlink()
        (self.source / "LICENSE").unlink()
        shutil.rmtree(self.source / "config")
        shutil.rmtree(self.source / "packaging/systemd")
        result = self.make("install-plugins", AWPRJ="suite")
        self.assertEqual(result.returncode, 0, result.stderr)
        adapter = self.destination / "usr/share/suite/adapters/agent-memory"
        self.assertTrue((adapter / "manifest.json").is_file())
        self.assertTrue((adapter / "openclaw/dist/index.js").is_file())
        self.assertTrue(os.access(adapter / "openclaw/scripts/install.sh", os.X_OK))
        self.assertFalse((adapter / "openclaw/node_modules").exists())
        self.assertFalse((adapter / "openclaw/src").exists())
        self.assertFalse((self.destination / "usr/bin").exists())
        self.assertFalse((self.destination / "usr/lib/systemd").exists())
        self.assertFalse((self.destination / "usr/libexec").exists())
        self.assertNotIn("unexpected-activation-or-build", result.stderr)

    def test_install_preserves_other_channels_adapter_files(self) -> None:
        adapter = self.destination / "usr/share/anolisa/adapters/agent-memory"
        dist = adapter / "openclaw/dist"
        dist.mkdir(parents=True)
        metadata = dist / "build-meta.json"
        metadata.write_text('{"provenance":"installed-by-anolisa-cli"}\n')
        extra = adapter / "openclaw/CLI-OWNED.txt"
        extra.write_text("keep CLI-owned data\n")
        index = dist / "index.js"
        index.write_text("old bundle\n")

        result = self.make("install")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(metadata.read_text(), '{"provenance":"installed-by-anolisa-cli"}\n')
        self.assertEqual(extra.read_text(), "keep CLI-owned data\n")
        self.assertEqual(index.read_text(), "export default {};\n")
        self.assertTrue((adapter / "manifest.json").is_file())

    def test_missing_plugin_input_blocks_complete_install_before_core_writes(self) -> None:
        (self.source / "adapters/agent-memory/openclaw/dist/index.js").unlink()
        result = self.make("install")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.destination.exists())
        self.assertNotIn("unexpected-activation-or-build", result.stderr)

    def test_group_install_rejects_its_missing_input_without_writing(self) -> None:
        self.binary.unlink()
        result = self.make("install-core")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.destination.exists())
        (self.source / "adapters/agent-memory/openclaw/dist/index.js").unlink()
        result = self.make("install-plugins")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.destination.exists())

    def test_core_ignores_unselected_plugin_destination_links(self) -> None:
        adapter = self.destination / "usr/share/anolisa/adapters/agent-memory"
        adapter.parent.mkdir(parents=True)
        outside = self.work / "outside-plugin"
        outside.mkdir()
        adapter.symlink_to(outside, target_is_directory=True)
        result = self.make("install-core")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.destination / "usr/bin/agent-memory").is_file())
        self.assertTrue(adapter.is_symlink())
        self.assertEqual(list(outside.iterdir()), [])

    def test_plugins_ignore_unselected_core_destination_links(self) -> None:
        binary = self.destination / "usr/bin/agent-memory"
        binary.parent.mkdir(parents=True)
        outside = self.work / "outside-binary"
        outside.write_text("preserve")
        binary.symlink_to(outside)
        result = self.make("install-plugins")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(binary.is_symlink())
        self.assertEqual(outside.read_text(), "preserve")
        self.assertTrue(
            (self.destination / "usr/share/anolisa/adapters/agent-memory/manifest.json").is_file()
        )

    def test_selected_groups_preserve_destination_validation(self) -> None:
        for target in ("install-core", "install-plugins"):
            for destination in ("/", "relative", f"{self.work}/../escape"):
                with self.subTest(target=target, destination=destination):
                    result = self.make(target, DESTDIR=destination)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(self.destination.exists())
        self.assertNotEqual(self.make("install-skills").returncode, 0)

    def test_install_copies_complete_prebuilt_payload_and_keeps_runtime_policy(self) -> None:
        result = self.make("install", AWPRJ="custom", BINDIR="/opt/memory/bin")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.destination / "opt/memory/bin/agent-memory").read_bytes(),
            self.binary.read_bytes(),
        )
        unit = (self.destination / "usr/lib/systemd/user/anolisa-memory@.service").read_text()
        self.assertIn("ExecStart=/opt/memory/bin/agent-memory serve", unit)
        self.assertIn("%h/.anolisa", next(
            line.removeprefix("ReadWritePaths=").split()
            for line in unit.splitlines() if line.startswith("ReadWritePaths=")
        ))
        self.assertNotIn("{bindir}", unit)
        descriptor = json.loads(
            (
                self.destination / "usr/share/custom/agent-memory/mcp-servers/agent-memory.json"
            ).read_text()
        )
        self.assertEqual(
            descriptor["command"], str(Path("/opt/memory/bin") / "agent-memory")
        )
        self.assertEqual(
            json.loads((self.source / "config/mcp-server.json").read_text())["command"],
            "/usr/bin/agent-memory",
        )
        self.assertIn("Environment=MEMORY_SESSION_DIR=%t/anolisa/sessions/%i", unit)
        self.assertIn("Environment=MEMORY_MOUNT_STRATEGY=userland", unit.splitlines())
        self.assertIn("SystemCallFilter=@system-service", unit.splitlines())
        self.assertIn("RestrictNamespaces=user mnt", unit.splitlines())
        config = (self.destination / "usr/share/custom/agent-memory/default.toml").read_text()
        self.assertIn('base_dir = "~/.anolisa/memory"', config)
        adapter = self.destination / "usr/share/custom/adapters/agent-memory"
        self.assertTrue((adapter / "manifest.json").is_file())
        self.assertTrue((adapter / "openclaw/dist/index.js").is_file())
        self.assertTrue(os.access(adapter / "openclaw/scripts/install.sh", os.X_OK))
        self.assertFalse((adapter / "openclaw/node_modules").exists())
        self.assertFalse((adapter / "openclaw/src").exists())
        license_path = self.destination / "usr/share/doc/agent-memory/LICENSE"
        license_text = license_path.read_bytes()
        self.assertEqual(license_text, (COMPONENT / "LICENSE").read_bytes())
        self.assertIn(b"Version 2.0, January 2004", license_text)
        self.assertIn(b"END OF TERMS AND CONDITIONS", license_text)
        self.assertEqual(license_path.stat().st_mode & 0o777, 0o644)

    def test_install_guides_stdio_clients_without_restarting_the_unit(self) -> None:
        result = self.make("install-core", BINDIR="/opt/memory/bin", MCPDIR="/etc/mcp")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("systemctl --user enable", result.stdout)
        descriptor = json.loads((self.destination / "etc/mcp/agent-memory.json").read_text())
        self.assertIn("stdio", result.stdout)
        self.assertIn(f'command: {descriptor["command"]}', result.stdout)
        self.assertIn("descriptor: /etc/mcp/agent-memory.json", result.stdout)

        unit = self.destination / "usr/lib/systemd/user/anolisa-memory@.service"
        restart = [line for line in unit.read_text().splitlines() if line.startswith("Restart=")]
        self.assertEqual(restart, ["Restart=no"])

    def test_install_renders_the_unit_from_the_template(self) -> None:
        template = (COMPONENT / "packaging/systemd/anolisa-memory@.service.in").read_text()
        self.assertIn("ExecStart={bindir}/agent-memory serve", template)
        paths = next(
            line.split("=", 1)[1].split()
            for line in template.splitlines()
            if line.startswith("ReadWritePaths=")
        )
        self.assertIn("-/run/anolisa", paths)
        self.assertNotIn("/run/anolisa", paths)
        result = self.make("install")
        self.assertEqual(result.returncode, 0, result.stderr)
        installed = self.destination / "usr/lib/systemd/user/anolisa-memory@.service"
        self.assertEqual(installed.read_text(), template.replace("{bindir}", "/usr/bin"))

    def test_missing_service_template_fails_before_installation(self) -> None:
        (self.source / "packaging/systemd/anolisa-memory@.service.in").unlink()
        result = self.make("install")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("anolisa-memory@.service.in", result.stderr)
        self.assertFalse(self.destination.exists())

    def test_only_system_install_requires_and_manages_tmpfiles(self) -> None:
        (self.source / "packaging/systemd/anolisa-memory-tmpfiles.conf").unlink()
        result = self.make("install")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("anolisa-memory-tmpfiles.conf", result.stderr)
        self.assertFalse(self.destination.exists())

        rule = self.destination / "usr/lib/tmpfiles.d/anolisa-memory.conf"
        rule.parent.mkdir(parents=True)
        rule.write_text("system rule")
        for target in ("install", "uninstall"):
            result = self.make(target, INSTALL_PROFILE="user")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(rule.read_text(), "system rule")

    def test_tmpfiles_destination_is_checked_before_any_writes(self) -> None:
        rule = self.destination / "etc/tmpfiles.d/anolisa-memory.conf"
        rule.parent.mkdir(parents=True)
        rule.symlink_to(self.binary)
        binary = self.destination / "usr/bin/agent-memory"
        binary.parent.mkdir(parents=True)
        binary.write_text("keep")
        for target in ("install", "uninstall"):
            result = self.make(target, TMPFILESDIR="/etc/tmpfiles.d")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("symlink", result.stderr)
            self.assertEqual(binary.read_text(), "keep")
            self.assertTrue(rule.is_symlink())

    def test_explicit_legacy_layout_retains_resource_paths(self) -> None:
        result = self.make("install", PROFILE="legacy-anolisa")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(
            (self.destination / "usr/share/anolisa/agent-memory/default.toml").is_file()
        )
        self.assertTrue(
            (
                self.destination / "usr/share/anolisa/adapters/agent-memory/openclaw/dist/index.js"
            ).is_file()
        )

    def test_rejects_linked_payload_without_overwriting_existing_install(self) -> None:
        index = self.source / "adapters/agent-memory/openclaw/dist/index.js"
        index.unlink()
        index.symlink_to(self.binary)
        self.destination.mkdir()
        marker = self.destination / "marker"
        marker.write_text("preserve me\n")
        result = self.make("install")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("symlink", result.stderr)
        self.assertEqual(marker.read_text(), "preserve me\n")
        self.assertFalse((self.destination / "usr").exists())

    def test_explicit_legacy_install_retains_user_profile(self) -> None:
        result = self.make("-n install-legacy", INSTALL_PROFILE="user", PREFIX="/opt/legacy-user")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("/opt/legacy-user/share/anolisa/adapters/agent-memory", result.stdout)

    def test_direct_install_uses_prefix_and_namespace_without_scanning_root(self) -> None:
        prefix = self.work / "direct"
        result = self.make("install", DESTDIR="", PREFIX=str(prefix), AWPRJ="owner")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((prefix / "bin" / COMPONENT.name).read_bytes(), self.binary.read_bytes())
        self.assertTrue((prefix / "share/owner" / COMPONENT.name).is_dir())
        self.assertIn("no build, framework registration, or service activation", result.stdout)
        self.assertFalse(self.destination.exists())

    def test_missing_prebuilt_inputs_fail_before_any_installation(self) -> None:
        self.binary.unlink()
        result = self.make("install")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("run make build first", result.stderr)
        self.assertNotIn("unexpected-activation-or-build", result.stderr)
        self.assertFalse(self.destination.exists())

    def test_removed_stage_targets_are_not_public_entrypoints(self) -> None:
        for target in (
            "stage-package",
            "stage-package-core",
            "stage-package-plugin",
            "stage-package-skills",
        ):
            with self.subTest(target=target):
                result = self.make(target)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("No rule to make target", result.stderr)
        help_result = self.make("help")
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertNotIn("stage-package", help_result.stdout)
        self.assertIn("install", help_result.stdout)

    def test_rejects_unsafe_destinations_and_layouts_before_writing(self) -> None:
        for value in ("/", "//", "///", "relative", f"{self.work}/../escape"):
            with self.subTest(destination=value):
                self.assertNotEqual(self.make("install", DESTDIR=value).returncode, 0)
        self.assertNotEqual(self.make("install", BINDIR="/usr/../escape").returncode, 0)
        self.assertNotEqual(self.make("layout", AWPRJ="../../escape").returncode, 0)
        self.assertFalse(self.destination.exists())

    def test_rejects_symlinked_destination_ancestor(self) -> None:
        outside = self.work / "outside"
        outside.mkdir()
        self.destination.mkdir()
        (self.destination / "usr").symlink_to(outside, target_is_directory=True)
        result = self.make("install")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(outside.iterdir()), [])
        (self.destination / "usr").unlink()
        linked = self.work / "linked-parent"
        linked.symlink_to(outside, target_is_directory=True)
        result = self.make("install", DESTDIR=str(linked / "stage"))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(outside.iterdir()), [])

    def test_runtime_inventory_validates_declarations_and_nodes(self) -> None:
        inventory = runpy.run_path(str(self.source / "packaging/stage-adapter.py"))["runtime_files"]
        adapter = self.source / "adapters/agent-memory"
        package = adapter / "openclaw"
        metadata = package / "package.json"
        for data in ([], {}, {"files": "dist"}, {"files": [None]}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                metadata.write_text(json.dumps(data))
                inventory(adapter)
        os.mkfifo(package / "pipe")
        for name in ("", ".", "..", "\0", "C:other", "a\\b", "dist/index.js/", "pipe"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                metadata.write_text(json.dumps({"files": ["dist", name]}))
                inventory(adapter)

        metadata.write_text('{"files":["dist/index.js"]}')
        with self.assertRaises(ValueError):
            inventory(adapter, metadata)
        real = self.work / "real"
        (package / "dist").rename(real)
        (package / "dist").symlink_to(real)
        for dist in (None, package / "dist"):
            with self.subTest(dist=dist), self.assertRaisesRegex(ValueError, "symlink"):
                inventory(adapter, dist)
        self.assertIn(Path("openclaw/dist/index.js"), inventory(adapter, real))

    def test_adapter_preflight_and_interrupted_copy(self) -> None:
        stage = runpy.run_path(str(self.source / "packaging/stage-adapter.py"))["stage"]
        source = self.source / "adapters/agent-memory"
        (self.work / "sibling").mkdir()
        with self.assertRaisesRegex(ValueError, "overlap"):
            stage(source, self.work / "sibling/../source")
        collision = self.destination / "openclaw/dist/index.js"
        collision.mkdir(parents=True)
        with self.assertRaises(ValueError):
            stage(source, self.destination)
        manifest = self.destination / "manifest.json"
        self.assertFalse(manifest.exists())

        collision.rmdir()
        manifest.write_bytes(b"previous")
        with patch.object(shutil, "copyfileobj", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                stage(source, self.destination)
        self.assertEqual(manifest.read_bytes(), b"previous")
        self.assertEqual(set(self.destination.iterdir()), {manifest, self.destination / "openclaw"})
        stage(source, self.destination)
        self.assertEqual(manifest.stat().st_mode & 0o777, 0o644)
        self.assertEqual(collision.parent.stat().st_mode & 0o777, 0o755)

    def test_render_install_replaces_descriptor_atomically(self) -> None:
        render = runpy.run_path(str(self.source / "packaging/render-install.py"))["render"]
        source = self.work / "mcp.json"
        source.write_text('{"command": "old", "description": "caf\\u00e9"}\n', encoding="utf-8")
        destination = self.work / "mcp-out.json"
        destination.write_text("previous content", encoding="utf-8")
        render("mcp", source, destination, Path("/opt/memory/bin"))
        descriptor = json.loads(destination.read_text(encoding="utf-8"))
        self.assertEqual(
            descriptor["command"], str(Path("/opt/memory/bin") / "agent-memory")
        )
        self.assertEqual(descriptor["description"], "caf\u00e9")
        previous = destination.read_text(encoding="utf-8")
        with patch.object(os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                render("mcp", source, destination, Path("/new/bin"))
        self.assertEqual(destination.read_text(encoding="utf-8"), previous)
        self.assertEqual(
            [path for path in self.work.iterdir() if path.name.startswith(".mcp-out.")],
            [],
        )
        if os.name == "posix":
            destination.chmod(0o640)
            render("mcp", source, destination, Path("/opt/memory/bin"))
            self.assertEqual(destination.stat().st_mode & 0o777, 0o640)
            fresh = self.work / "fresh-descriptor.json"
            render("mcp", source, fresh, Path("/opt/memory/bin"))
            self.assertEqual(fresh.stat().st_mode & 0o777, 0o644)
        localized = self.work / "locale-out.json"
        result = subprocess.run(
            [
                sys.executable,
                str(self.source / "packaging/render-install.py"),
                "mcp",
                str(source),
                str(localized),
                "/opt/memory/bin",
            ],
            capture_output=True,
            env={**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(localized.read_text(encoding="utf-8"))["description"], "caf\u00e9"
        )
        self.assertEqual(
            [path for path in self.work.iterdir() if path.name.startswith(".locale-out.")],
            [],
        )

    def test_adapter_cli_checks_arguments_and_utf8(self) -> None:
        script = self.source / "packaging/stage-adapter.py"
        source = self.source / "adapters/agent-memory"
        for args in ([], ["--check"], [source, self.destination, "extra"], ["--check", source]):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, script, *args], capture_output=True,
                    env={**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"},
                )
                if args == ["--check", source]:
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertTrue(result.stderr.startswith(b"ERROR:"), result.stderr)

    def test_direct_adapter_staging_rejects_linked_payload_paths_before_writing(self) -> None:
        for kind in ("leaf", "directory", "ancestor"):
            with self.subTest(kind=kind):
                outside = self.work / f"outside-{kind}"
                outside.mkdir()
                sentinel = outside / "index.js"
                sentinel.write_text("preserve outside data\n")
                destination = self.work / f"direct-{kind}"
                if kind == "ancestor":
                    destination.symlink_to(outside, target_is_directory=True)
                    destination /= "adapters"
                else:
                    linked = destination / "openclaw/dist"
                    if kind == "leaf":
                        linked /= "index.js"
                    linked.parent.mkdir(parents=True)
                    linked.symlink_to(
                        sentinel if kind == "leaf" else outside,
                        target_is_directory=kind == "directory",
                    )
                before = set(destination.rglob("*"))

                result = subprocess.run(
                    [
                        sys.executable,
                        str(self.source / "packaging/stage-adapter.py"),
                        str(self.source / "adapters/agent-memory"),
                        str(destination),
                    ],
                    check=False,
                    text=True,
                    capture_output=True,
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("symlink", result.stderr)
                self.assertEqual(sentinel.read_text(), "preserve outside data\n")
                self.assertEqual(set(outside.iterdir()), {sentinel})
                self.assertEqual(set(destination.rglob("*")), before)

    def test_shared_destination_ignores_other_components_links(self) -> None:
        binary_directory = self.destination / "usr/bin"
        binary_directory.mkdir(parents=True)
        outside = self.work / "outside-file"
        outside.write_text("unrelated component data")
        link = binary_directory / "another-component"
        link.symlink_to(outside)
        (self.destination / "another-component-tree").symlink_to(
            self.work, target_is_directory=True
        )
        result = self.make("install")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(link.is_symlink())
        self.assertEqual(outside.read_text(), "unrelated component data")

    def test_direct_install_rejects_linked_own_file_without_overwriting_it(self) -> None:
        prefix = self.work / "direct"
        (prefix / "bin").mkdir(parents=True)
        outside = self.work / "outside-file"
        outside.write_text("preserve")
        (prefix / "bin" / COMPONENT.name).symlink_to(outside)
        result = self.make("install", DESTDIR="", PREFIX=str(prefix))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(outside.read_text(), "preserve")
        self.assertFalse((prefix / "share").exists())

    def test_rejects_paths_that_cannot_form_a_systemd_executable(self) -> None:
        for value in (
            "/opt/owner package/bin",
            "/opt/unit%name/bin",
            "/opt/x\nExecStart=/bin/x",
            "/opt/owner'package/bin",
        ):
            with self.subTest(path=value):
                result = self.make("install", BINDIR=value)
                self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.destination.exists())

    def test_user_install_uses_xdg_resources_and_explicit_binary_prefix(self) -> None:
        home = self.work / "home"
        prefix = self.work / "custom-prefix"
        data = self.work / "xdg-data"
        result = self.make(
            "install",
            INSTALL_PROFILE="user",
            PREFIX=str(prefix),
            AWPRJ="suite",
            HOME=str(home),
            XDG_DATA_HOME=str(data),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        staged_prefix = self.destination / str(prefix).lstrip("/")
        staged_data = self.destination / str(data).lstrip("/")
        self.assertTrue((staged_prefix / "bin/agent-memory").is_file())
        self.assertFalse((staged_prefix / "libexec").exists())
        self.assertTrue(
            (staged_data / "suite/adapters/agent-memory/openclaw/dist/index.js").is_file()
        )
        self.assertTrue((staged_data / "suite/agent-memory/default.toml").is_file())
        self.assertTrue((staged_data / "doc/agent-memory/LICENSE").is_file())
        unit = (staged_data / "systemd/user/anolisa-memory@.service").read_text()
        self.assertIn(f"ExecStart={prefix}/bin/agent-memory serve", unit)
        descriptor = json.loads(
            (staged_data / "suite/agent-memory/mcp-servers/agent-memory.json").read_text()
        )
        self.assertEqual(descriptor["command"], f"{prefix}/bin/agent-memory")
        self.assertNotIn(str(self.destination), unit)
        self.assertFalse((staged_prefix / "share").exists())
        for path in (home, prefix, data):
            self.assertFalse(path.exists(), str(path))

    def test_user_defaults_use_home_prefix_and_xdg_data_fallback(self) -> None:
        home = self.work / "home"
        for xdg in (None, ""):
            with self.subTest(xdg=xdg):
                environment = {
                    key: value
                    for key, value in os.environ.items()
                    if key
                    not in ("PREFIX", "XDG_DATA_HOME", "INSTALL_PROFILE", "AWPRJ", "MAKEFLAGS")
                }
                environment.update(HOME=str(home), PATH=f"{self.traps}:{os.environ['PATH']}")
                if xdg is not None:
                    environment["XDG_DATA_HOME"] = xdg
                result = subprocess.run(
                    [
                        "make",
                        "-s",
                        "-C",
                        str(self.source),
                        "install",
                        "layout",
                        "INSTALL_PROFILE=user",
                        f"DESTDIR={self.destination}",
                        f"BINARY={self.binary}",
                    ],
                    env=environment,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"PREFIX={home}/.local", result.stdout)
                self.assertIn(f"DATADIR={home}/.local/share/anolisa/agent-memory", result.stdout)
                staged_home = self.destination / str(home).lstrip("/")
                self.assertTrue((staged_home / ".local/bin/agent-memory").is_file())
                self.assertTrue(
                    (
                        staged_home
                        / ".local/share/anolisa/adapters/agent-memory/openclaw/dist/index.js"
                    ).is_file()
                )
                self.assertTrue(
                    (staged_home / ".local/share/systemd/user/anolisa-memory@.service").is_file()
                )
                self.assertFalse(home.exists())
                shutil.rmtree(self.destination)

    def test_user_plugin_destination_override_takes_precedence_over_xdg(self) -> None:
        data = self.work / "xdg-data"
        result = self.make(
            "install-plugins",
            INSTALL_PROFILE="user",
            XDG_DATA_HOME=str(data),
            ADAPTERDIR="/opt/custom-memory-plugin",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(
            (self.destination / "opt/custom-memory-plugin/openclaw/dist/index.js").is_file()
        )
        self.assertFalse((self.destination / str(data).lstrip("/")).exists())
        self.assertFalse((self.destination / "usr/libexec").exists())
        self.assertFalse(data.exists())

    def test_explicit_default_datadir_keeps_namespaced_adapter_path(self) -> None:
        data = self.work / "xdg-data"
        for profile, values, default in (
            ("system", {"PREFIX": "/usr"}, "/usr/share/anolisa/agent-memory"),
            (
                "user",
                {"XDG_DATA_HOME": str(data)},
                str(data / "anolisa/agent-memory"),
            ),
        ):
            with self.subTest(profile=profile):
                settings = {"INSTALL_PROFILE": profile, "AWPRJ": "anolisa", **values}
                implicit = self.make("layout", **settings)
                explicit = self.make("layout", **settings, DATADIR=default)
                trailing = self.make("layout", **settings, DATADIR=default + "/")
                for result in (implicit, explicit, trailing):
                    self.assertEqual(result.returncode, 0, result.stderr)
                adapters = [
                    next(line for line in result.stdout.splitlines() if line.startswith("ADAPTERDIR="))
                    for result in (implicit, explicit, trailing)
                ]
                self.assertEqual(len(set(adapters)), 1, adapters)
                self.assertTrue(adapters[0].endswith("/anolisa/adapters/agent-memory"))

                custom = self.make("layout", **settings, DATADIR="/opt/custom-memory")
                self.assertEqual(custom.returncode, 0, custom.stderr)
                self.assertIn("ADAPTERDIR=/opt/custom-memory/adapters\n", custom.stdout)
                override = self.make(
                    "layout", **settings, DATADIR=default, ADAPTERDIR="/opt/custom-adapter"
                )
                self.assertEqual(override.returncode, 0, override.stderr)
                self.assertIn("ADAPTERDIR=/opt/custom-adapter\n", override.stdout)

    def test_uninstall_uses_install_layout_and_preserves_other_files(self) -> None:
        data = self.work / "xdg-data"
        cases = (
            {
                "INSTALL_PROFILE": "system",
                "PREFIX": "/usr/local",
            },
            {
                "INSTALL_PROFILE": "system",
                "PREFIX": "/usr/local",
                "AWPRJ": "",
            },
            {
                "INSTALL_PROFILE": "system",
                "PREFIX": "/usr",
                "AWPRJ": "anolisa",
                "PROFILE": "legacy-anolisa",
            },
            {
                "INSTALL_PROFILE": "user",
                "PREFIX": str(self.work / "home/.local"),
                "XDG_DATA_HOME": str(data),
            },
            {
                "INSTALL_PROFILE": "user",
                "PREFIX": str(self.work / "home/.local"),
                "XDG_DATA_HOME": str(data),
                "AWPRJ": "",
            },
            {
                "INSTALL_PROFILE": "system",
                "PREFIX": "/opt/custom",
                "BINDIR": "/opt/overrides/bin",
                "CONFIGDIR": "/opt/overrides/config",
                "MCPDIR": "/opt/overrides/mcp",
                "UNITDIR": "/opt/overrides/unit",
                "TMPFILESDIR": "/opt/overrides/tmpfiles",
                "DOCDIR": "/opt/overrides/doc",
                "ADAPTERDIR": "/opt/overrides/adapters",
            },
        )
        for settings in cases:
            with self.subTest(settings=settings):
                result = self.make("install", **settings)
                self.assertEqual(result.returncode, 0, result.stderr)
                installed = {p for p in self.destination.rglob("*") if p.is_file()}
                layout = self.make("layout", **settings)
                self.assertEqual(layout.returncode, 0, layout.stderr)
                if settings["INSTALL_PROFILE"] == "system":
                    directory = settings.get(
                        "TMPFILESDIR", settings["PREFIX"] + "/lib/tmpfiles.d"
                    )
                    self.assertIn(
                        f"TMPFILESDIR={directory}", layout.stdout.splitlines()
                    )
                    rule = (
                        self.destination / directory.lstrip("/") / "anolisa-memory.conf"
                    )
                    source = (
                        self.source / "packaging/systemd/anolisa-memory-tmpfiles.conf"
                    )
                    self.assertEqual(rule.read_bytes(), source.read_bytes())
                    self.assertEqual(rule.stat().st_mode & 0o777, 0o644)
                    self.assertEqual(len(installed), 13)
                else:
                    self.assertNotIn("TMPFILESDIR=", layout.stdout)
                    self.assertEqual(len(installed), 12)
                adapter = next(
                    line.removeprefix("ADAPTERDIR=")
                    for line in layout.stdout.splitlines()
                    if line.startswith("ADAPTERDIR=")
                )
                adapter = self.destination / adapter.lstrip("/")
                user_file = adapter / "openclaw/dist/user-file.js"
                user_file.write_text("keep user data")
                other_link = adapter / "openclaw/dist/user-link"
                other_link.symlink_to(user_file)
                sentinel = self.destination / "unrelated-user-data"
                sentinel.write_text("keep")
                result = self.make("uninstall", **settings)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("unexpected-activation-or-build", result.stderr)
                self.assertTrue(sentinel.is_file())
                self.assertEqual(user_file.read_text(), "keep user data")
                self.assertTrue(other_link.is_symlink())
                for path in installed:
                    self.assertFalse(path.exists(), path)
                remaining = {
                    path
                    for path in self.destination.rglob("*")
                    if path.is_file() or path.is_symlink()
                }
                self.assertEqual(remaining, {user_file, other_link, sentinel})
                shutil.rmtree(self.destination)

    def test_uninstall_rejects_linked_plugin_ancestor_before_removing_core(self) -> None:
        for namespace, relative in (
            ("anolisa", "usr/share/anolisa/adapters/agent-memory"),
            ("", "usr/libexec/agent-memory/adapters"),
        ):
            with self.subTest(namespace=namespace):
                result = self.make("install-core", AWPRJ=namespace)
                self.assertEqual(result.returncode, 0, result.stderr)
                adapter = self.destination / relative
                adapter.parent.mkdir(parents=True)
                outside = self.work / f"outside-{namespace or 'legacy'}"
                outside.mkdir()
                adapter.symlink_to(outside, target_is_directory=True)
                result = self.make("uninstall", AWPRJ=namespace)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue((self.destination / "usr/bin/agent-memory").is_file())
                self.assertTrue(adapter.is_symlink())
                shutil.rmtree(self.destination)

    def test_system_install_ignores_user_xdg_roots(self) -> None:
        home = self.work / "home"
        data = self.work / "xdg-data"
        result = self.make(
            "install",
            INSTALL_PROFILE="system",
            PREFIX="/usr",
            HOME=str(home),
            XDG_DATA_HOME=str(data),
            XDG_CONFIG_HOME=str(self.work / "xdg-config"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(
            (self.destination / "usr/lib/systemd/user/anolisa-memory@.service").is_file()
        )
        self.assertTrue(
            (
                self.destination / "usr/share/anolisa/agent-memory/mcp-servers/agent-memory.json"
            ).is_file()
        )
        self.assertFalse((self.destination / str(data).lstrip("/")).exists())
        self.assertFalse(home.exists())
        self.assertFalse(data.exists())

    def test_default_profile_follows_effective_uid_and_accepts_overrides(self) -> None:
        home = self.work / "home"
        home.mkdir()
        data = self.work / "user-data"
        tools = self.work / "uid-tools"
        tools.mkdir()
        identity = tools / "id"
        identity.write_text('#!/bin/sh\nprintf "%s\\n" "$DELIVERY_TEST_UID"\n')
        identity.chmod(0o755)
        environment = {
            key: value
            for key, value in os.environ.items()
            if key not in ("PREFIX", "INSTALL_PROFILE", "AWPRJ", "MAKEFLAGS", "MFLAGS")
        }
        environment.update(HOME=str(home), XDG_DATA_HOME=str(data))
        for uid in (0, 1001):
            for explicit in (None, "system", "user"):
                with self.subTest(uid=uid, explicit=explicit):
                    arguments = [] if explicit is None else [f"INSTALL_PROFILE={explicit}"]
                    staged = self.work / f"uid-{uid}-{explicit or 'default'}"
                    result = subprocess.run(
                        [
                            "make",
                            "-s",
                            "-C",
                            str(self.source),
                            "install-core",
                            "layout",
                            f"DESTDIR={staged}",
                            f"BINARY={self.binary}",
                            *arguments,
                        ],
                        env={
                            **environment,
                            "PATH": f"{tools}:{os.environ['PATH']}",
                            "DELIVERY_TEST_UID": str(uid),
                        },
                        text=True,
                        capture_output=True,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    selected = explicit or ("system" if uid == 0 else "user")
                    prefix = "/usr/local" if selected == "system" else str(home / ".local")
                    resource = (
                        "/usr/local/share/anolisa/agent-memory"
                        if selected == "system"
                        else str(data / "anolisa/agent-memory")
                    )
                    self.assertIn(f"INSTALL_PROFILE={selected}\n", result.stdout)
                    self.assertIn(f"PREFIX={prefix}\n", result.stdout)
                    self.assertIn(f"DATADIR={resource}\n", result.stdout)
                    self.assertTrue((staged / prefix.lstrip("/") / "bin/agent-memory").is_file())
                    self.assertTrue(
                        (staged / resource.lstrip("/") / "mcp-servers/agent-memory.json").is_file()
                    )
        result = subprocess.run(
            ["make", "-s", "-C", str(self.source), "layout"],
            env=environment,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        selected = "system" if os.geteuid() == 0 else "user"
        self.assertIn(f"INSTALL_PROFILE={selected}\n", result.stdout)

    def test_invalid_profile_or_relative_user_data_root_fails_before_writes(self) -> None:
        for values in (
            {"INSTALL_PROFILE": "unknown"},
            {"INSTALL_PROFILE": "user", "XDG_DATA_HOME": "relative"},
        ):
            with self.subTest(values=values):
                result = self.make("install", **values)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.destination.exists())

    def test_explicit_environment_overrides_and_empty_namespace(self) -> None:
        environment = {
            **os.environ,
            "AWPRJ": "owner",
            "PREFIX": "/opt/owner",
            "INSTALL_PROFILE": "system",
        }
        result = subprocess.run(
            ["make", "-s", "-C", str(self.source), "layout"],
            env=environment,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DATADIR=/opt/owner/share/owner/" + COMPONENT.name, result.stdout)
        result = subprocess.run(
            ["make", "-s", "-C", str(self.source), "layout", "AWPRJ=", "PREFIX=/usr"],
            env=environment,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("DATADIR=/usr/share/" + COMPONENT.name, result.stdout)
        environment["BINDIR"] = ""
        result = subprocess.run(
            ["make", "-s", "-C", str(self.source), "layout"],
            env=environment,
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertNotEqual(self.make("layout", PREFIX="").returncode, 0)

    def test_mixed_goals_keep_legacy_file_helpers_separate(self) -> None:
        identity = self.traps / "id"
        identity.write_text("#!/bin/sh\nprintf '0\\n'\n")
        identity.chmod(0o755)
        environment = {
            **os.environ,
            "HOME": str(self.work / "home"),
            "PATH": f"{self.traps}:{os.environ['PATH']}",
        }
        environment.pop("INSTALL_PROFILE", None)
        result = subprocess.run(
            [
                "make",
                "-s",
                "-C",
                str(self.source),
                "install",
                "install-core-files",
                "layout",
                f"DESTDIR={self.destination}",
                f"BINARY={self.binary}",
            ],
            env=environment,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.destination / "usr/local/bin" / COMPONENT.name).is_file())
        legacy_bin = (
            self.work / "home/.local/bin"
            if COMPONENT.name == "agent-memory"
            else Path("/usr/local/bin")
        )
        self.assertTrue((self.destination / str(legacy_bin).lstrip("/") / COMPONENT.name).is_file())
        self.assertIn("DATADIR=/usr/local/share/anolisa/" + COMPONENT.name, result.stdout)

    def test_root_entry_works_from_archived_source_without_monorepo(self) -> None:
        archive = self.work / "source.tar"
        with tarfile.open(archive, "w") as output:
            output.add(self.source, arcname="component")
        unpacked = self.work / "unpacked"
        with tarfile.open(archive) as source:
            source.extractall(unpacked, filter="data")
        staged = self.work / "unpacked-stage"
        result = subprocess.run(
            [
                "make",
                "-s",
                "-C",
                str(unpacked / "component"),
                "install",
                "INSTALL_PROFILE=system",
                "PREFIX=/usr",
                f"DESTDIR={staged}",
                f"BINARY={self.binary}",
            ],
            env={**os.environ, "PATH": f"{self.traps}:{os.environ['PATH']}"},
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((staged / "usr/bin" / COMPONENT.name).is_file())
        self.assertTrue((unpacked / "component/packaging/check-install.py").is_file())
        self.assertFalse((unpacked / "component/packaging/Makefile").exists())

    def mock_plugin_tools(self) -> None:
        import tomllib

        version = tomllib.loads((self.source / "Cargo.toml").read_text())["package"]["version"]
        jq = self.traps / "jq"
        jq.write_text(f"#!/bin/sh\nprintf '%s\\n' '{version}'\n")
        jq.chmod(0o755)
        npm = self.traps / "npm"
        npm.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = run ] && [ "$2" = build ]; then\n'
            "  mkdir -p dist; printf 'export default {};\\n' > dist/index.js\n"
            "fi\nexit 0\n"
        )

    def test_standalone_plugin_build_does_not_require_anolisa_contracts(self) -> None:
        self.mock_plugin_tools()
        shutil.rmtree(self.source / "packaging/anolisa")
        result = self.make("build-openclaw-plugin")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.source / ".anolisa").exists())
        self.assertFalse((self.source / "target/packaging/anolisa").exists())
        self.assertNotIn("Generating component contract", result.stdout)

    def test_explicit_rpm_contract_generation_uses_build_output(self) -> None:
        result = self.make("generate-component-contract")
        self.assertEqual(result.returncode, 0, result.stderr)
        contract = self.source / "target/packaging/anolisa/rpm/component.toml"
        self.assertTrue(contract.is_file())
        self.assertNotIn("@VERSION@", contract.read_text())
        self.assertFalse((self.source / "packaging/anolisa/rpm/component.toml").exists())
        self.assertFalse((self.source / ".anolisa").exists())

    def test_dist_preserves_templates_without_generating_rpm_metadata(self) -> None:
        self.mock_plugin_tools()
        for name in ("Cargo.lock", "CHANGELOG.md", ".gitignore"):
            shutil.copyfile(COMPONENT / name, self.source / name)
        for name in ("src", "examples", "tests"):
            shutil.copytree(
                COMPONENT / name, self.source / name, ignore=shutil.ignore_patterns("__pycache__")
            )
        cargo = self.traps / "cargo"
        cargo.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            "clean) exit 0;;\n"
            'vendor) mkdir -p "$2"; printf fixture > "$2/fixture";;\n'
            "*) exit 91;;\nesac\n"
        )
        result = self.make("dist")
        self.assertEqual(result.returncode, 0, result.stderr)
        archive = next(
            path for path in (self.source / "dist").glob("*.tar.gz") if "vendor" not in path.name
        )
        unpacked = self.work / "dist-source"
        with tarfile.open(archive) as source:
            source.extractall(unpacked, filter="data")
        root = next(path for path in unpacked.iterdir() if path.is_dir())
        rpm_contract = root / "packaging/anolisa/rpm/component.toml"
        self.assertFalse(rpm_contract.exists())
        self.assertTrue(rpm_contract.with_suffix(".toml.in").is_file())
        self.assertFalse((self.source / "target/packaging/anolisa/rpm/component.toml").exists())
        self.assertNotIn("Generating component contract", result.stdout)
        self.assertTrue((root / "packaging/anolisa/raw/component.toml.in").is_file())
        self.assertFalse((root / ".anolisa").exists())
        result = subprocess.run(
            ["make", "-s", "-C", str(root), "layout"], text=True, capture_output=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_raw_archive_rejects_independent_namespace(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                str(COMPONENT / "packaging/raw/package.py"),
                "--bin-dir",
                str(self.work),
                "--plugin-dir",
                str(self.work),
                "--metadata",
                str(self.work / "unused.toml"),
                "--target-arch",
                "x86_64",
                "--output-dir",
                str(self.destination),
                "--epoch",
                "0",
            ],
            env={**os.environ, "AWPRJ": ""},
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("raw payload requires AWPRJ=anolisa", result.stderr)
        self.assertFalse(self.destination.exists())


if __name__ == "__main__":
    unittest.main()
