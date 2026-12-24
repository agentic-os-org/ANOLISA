#!/usr/bin/env python3
"""OpenCode lifecycle scripts must accept a relative adapter root.

install, detect and uninstall all resolve ``ANOLISA_ADAPTER_DIR`` the same
way, so a link created from one working directory is recognised and removed
from another.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS = _REPO_ROOT / "adapters" / "tokenless" / "opencode" / "scripts"


class OpenCodeAdapterRootTests(unittest.TestCase):
    def _fixture(self, root: Path, adapter_name: str):
        plugin = root / adapter_name / "opencode" / "plugin.js"
        plugin.parent.mkdir(parents=True)
        plugin.write_text("// plugin\n", encoding="utf-8")
        cli = root / "bin" / "opencode"
        cli.parent.mkdir()
        cli.write_text("#!/usr/bin/env bash\necho 1.0.0\n", encoding="utf-8")
        cli.chmod(0o755)
        config = root / "config root" / "opencode"
        return plugin, cli, config

    def _env(self, root: Path, adapter_root: str, cli: Path, config: Path) -> dict:
        env = dict(os.environ)
        env.pop("CDPATH", None)
        env.update({
            "ANOLISA_ADAPTER_DIR": adapter_root,
            "TOKENLESS_OPENCODE_CONFIG_DIR": str(config),
            "OPENCODE_BIN": str(cli),
            "HOME": str(root / "home"),
            "ANOLISA_DRY_RUN": "0",
        })
        return env

    def _run(self, script: str, cwd: Path, env: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(_SCRIPTS / script)],
            cwd=cwd, env=env, capture_output=True, text=True,
        )

    def test_relative_adapter_root_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin, cli, config = self._fixture(root, "adapter root")
            env = self._env(root, "./adapter root", cli, config)
            result = self._run("install.sh", root, env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            link = config / "plugins" / "tokenless.js"
            self.assertTrue(link.is_symlink(), f"{link} is not a symlink")
            self.assertEqual(link.resolve(), plugin.resolve())

    def test_bare_relative_root_ignores_cdpath(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin, cli, config = self._fixture(root, "adapterroot")
            (root / "decoy" / "adapterroot" / "opencode").mkdir(parents=True)
            env = self._env(root, "adapterroot", cli, config)
            env["CDPATH"] = str(root / "decoy")
            result = self._run("install.sh", root, env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((config / "plugins" / "tokenless.js").resolve(), plugin.resolve())

    def test_install_detect_uninstall_from_different_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin, cli, config = self._fixture(root, "adapter root")
            # Same relative root, resolved from two different directories.
            other = root / "other"
            (other / "adapter root" / "opencode").mkdir(parents=True)
            (other / "adapter root" / "opencode" / "plugin.js").write_text(
                "// plugin\n", encoding="utf-8"
            )
            env = self._env(root, "./adapter root", cli, config)
            self.assertEqual(self._run("install.sh", root, env).returncode, 0)
            link = config / "plugins" / "tokenless.js"
            self.assertTrue(link.is_symlink())

            detect = self._run("detect.sh", root, env)
            self.assertEqual(detect.returncode, 0, detect.stdout + detect.stderr)

            # From the other directory the relative root names a different
            # file, so the link is not ours and must be left alone.
            foreign = self._run("uninstall.sh", other, env)
            self.assertEqual(foreign.returncode, 0, foreign.stdout + foreign.stderr)
            self.assertTrue(link.is_symlink(), "unmanaged link must be kept")

            removed = self._run("uninstall.sh", root, env)
            self.assertEqual(removed.returncode, 0, removed.stdout + removed.stderr)
            self.assertFalse(link.exists() or link.is_symlink(), "managed link must be removed")

    def test_missing_relative_root_keeps_installer_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, cli, config = self._fixture(root, "adapter")
            env = self._env(root, "./nope", cli, config)
            result = self._run("install.sh", root, env)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("OpenCode plugin source not found", result.stderr)

    def test_absolute_adapter_root_still_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin, cli, config = self._fixture(root, "adapter")
            env = self._env(root, str(plugin.parent.parent), cli, config)
            result = self._run("install.sh", root, env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((config / "plugins" / "tokenless.js").resolve(), plugin.resolve())

    def test_legacy_relative_link_can_be_recovered_and_removed(self) -> None:
        # A pre-fix installer linked straight to the unresolved value, which a
        # relative ANOLISA_ADAPTER_DIR turns into a dangling link once read back
        # from the plugins directory. install and uninstall must still
        # recognise that link as theirs instead of treating it as unmanaged.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin, cli, config = self._fixture(root, "adapter root")
            env = self._env(root, "./adapter root", cli, config)
            link = config / "plugins" / "tokenless.js"
            link.parent.mkdir(parents=True)
            link.symlink_to("./adapter root/opencode/plugin.js")
            self.assertFalse(link.exists(), "fixture link should be dangling")

            install = self._run("install.sh", root, env)
            self.assertEqual(install.returncode, 0, install.stdout + install.stderr)
            self.assertEqual(link.resolve(), plugin.resolve(), "dangling legacy link must be repaired")

            uninstall = self._run("uninstall.sh", root, env)
            self.assertEqual(uninstall.returncode, 0, uninstall.stdout + uninstall.stderr)
            self.assertFalse(link.exists() or link.is_symlink(), "legacy link must be removed")

    def test_uninstall_removes_managed_link_after_adapter_root_moves(self) -> None:
        # A relative adapter root that moves away after install leaves
        # uninstall unable to resolve it to the absolute path recorded in the
        # link; uninstall must still recognize and remove the link it wrote.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin, cli, config = self._fixture(root, "adapter root")
            env = self._env(root, "./adapter root", cli, config)
            self.assertEqual(self._run("install.sh", root, env).returncode, 0)
            link = config / "plugins" / "tokenless.js"
            self.assertEqual(link.resolve(), plugin.resolve())

            (root / "adapter root").rename(root / "adapter root moved")

            result = self._run("uninstall.sh", root, env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(link.exists() or link.is_symlink(), "managed link must be removed")

    def test_uninstall_keeps_foreign_link_when_root_is_missing(self) -> None:
        # A missing relative root must not make a link to some other
        # installation's identically named directory look like ours.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, cli, config = self._fixture(root, "adapter")
            foreign = root / "foreign" / "adapter root" / "opencode" / "plugin.js"
            foreign.parent.mkdir(parents=True)
            foreign.write_text("// plugin\n", encoding="utf-8")
            link = config / "plugins" / "tokenless.js"
            link.parent.mkdir(parents=True)
            link.symlink_to(foreign)
            env = self._env(root, "./adapter root", cli, config)
            result = self._run("uninstall.sh", root, env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(link.is_symlink(), "foreign link must be kept")

    def test_uninstall_after_move_with_dotdot_relative_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin, cli, config = self._fixture(root, "adapter")
            work = root / "work"
            work.mkdir()
            env = self._env(root, "../adapter", cli, config)
            self.assertEqual(self._run("install.sh", work, env).returncode, 0)
            link = config / "plugins" / "tokenless.js"
            self.assertEqual(link.resolve(), plugin.resolve())
            (root / "adapter").rename(root / "adapter moved")
            result = self._run("uninstall.sh", work, env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(link.exists() or link.is_symlink(), "managed link must be removed")

    def test_dry_run_install_does_not_remove_dangling_managed_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin, cli, config = self._fixture(root, "adapter root")
            env = self._env(root, "./adapter root", cli, config)
            link = config / "plugins" / "tokenless.js"
            link.parent.mkdir(parents=True)
            link.symlink_to("./adapter root/opencode/plugin.js")
            env["ANOLISA_DRY_RUN"] = "1"
            result = self._run("install.sh", root, env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("DRY-RUN: rm", result.stdout)
            self.assertIn("DRY-RUN: ln -s", result.stdout)
            self.assertEqual(os.readlink(link), "./adapter root/opencode/plugin.js")

    def test_relative_root_through_symlinked_directory_and_dotdot(self) -> None:
        # A relative root that walks into a directory symlink and back out with
        # ".." must resolve the way the kernel would resolve the same path if it
        # were already absolute: by following the symlink first, then "..".
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin = root / "physical" / "opencode" / "plugin.js"
            plugin.parent.mkdir(parents=True)
            plugin.write_text("// plugin\n", encoding="utf-8")
            (root / "physical" / "child").mkdir()
            (root / "alias").symlink_to(root / "physical" / "child")
            cli = root / "bin" / "opencode"
            cli.parent.mkdir()
            cli.write_text("#!/usr/bin/env bash\necho 1.0.0\n", encoding="utf-8")
            cli.chmod(0o755)
            config = root / "config root" / "opencode"

            env = self._env(root, "./alias/..", cli, config)
            result = self._run("install.sh", root, env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            link = config / "plugins" / "tokenless.js"
            self.assertEqual(link.resolve(), plugin.resolve())

    def test_uninstall_after_move_through_symlinked_directory_and_dotdot(self) -> None:
        # install records the physical path behind the symlink, so uninstall
        # must still follow the now-dangling symlink before applying "..".
        for kind in ("absolute", "relative"):
            with self.subTest(symlink_target=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _, cli, config = self._fixture(root, "physical")
                (root / "physical" / "child").mkdir()
                target = root / "physical" / "child"
                (root / "alias").symlink_to(
                    target if kind == "absolute" else target.relative_to(root)
                )
                env = self._env(root, "./alias/..", cli, config)
                result = self._run("install.sh", root, env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                link = config / "plugins" / "tokenless.js"
                (root / "physical").rename(root / "physical moved")
                result = self._run("uninstall.sh", root, env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(link.is_symlink(), "managed link must be removed")

    def test_uninstall_with_symlink_loop_root_terminates_and_keeps_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, cli, config = self._fixture(root, "adapter")
            (root / "loop").symlink_to("loop")
            link = config / "plugins" / "tokenless.js"
            link.parent.mkdir(parents=True)
            link.symlink_to(root / "adapter" / "opencode" / "plugin.js")
            result = self._run("uninstall.sh", root, self._env(root, "./loop", cli, config))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(link.is_symlink(), "foreign link must be kept")

    def test_uninstall_after_move_with_the_other_root_spelling(self) -> None:
        # Installing with one spelling of the physical root and uninstalling
        # with the other must still remove the link once the source is gone.
        for first in ("relative", "absolute"):
            with self.subTest(install_with=first), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                _, cli, config = self._fixture(root, "adapter root")
                spellings = {"relative": "./adapter root", "absolute": str(root / "adapter root")}
                second = "absolute" if first == "relative" else "relative"
                env = self._env(root, spellings[first], cli, config)
                result = self._run("install.sh", root, env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                link = config / "plugins" / "tokenless.js"
                (root / "adapter root").rename(root / "moved")
                env = self._env(root, spellings[second], cli, config)
                result = self._run("uninstall.sh", root, env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(link.is_symlink(), "managed link must be removed")


if __name__ == "__main__":
    unittest.main()
