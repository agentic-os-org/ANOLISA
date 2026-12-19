"""The Tokenless adapter must be found after the installer enters the checkout."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
SYSTEM_DIR = "/usr/share/anolisa/adapters/tokenless"
BASH = shutil.which("bash")


@unittest.skipUnless(BASH, "requires Bash")
class HermesTokenlessAdapterPathTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        # The space catches unquoted paths.
        self.root = Path(directory.name).resolve() / "source tree"
        self.skill = self.root / "src/os-skills/ai/install-hermes"
        self.script = self.skill / "scripts/install.sh"
        self.script.parent.mkdir(parents=True)
        self.home = self.root / "home"
        self.system = self.root / "system/tokenless"

        source = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(source.endswith("\nmain"))
        self.assertEqual(source.count(SYSTEM_DIR), 1)
        # Run the real option parser, checkout and plugin steps with no network.
        self.harness = source.removesuffix("main").replace(
            SYSTEM_DIR, str(self.system)
        ) + r"""
git() {
    case "$1" in
        status|fetch|checkout|pull) return 0 ;;
        *) exit 90 ;;
    esac
}
clone_repo
[[ "$PWD" -ef "$INSTALL_DIR" ]] || exit 91
install_tokenless_plugin
"""
        self.script.write_text(self.harness, encoding="utf-8")
        # Like the real checkout, this one has its own scripts directory.
        self.checkout = self.home / "hermes-agent"
        (self.checkout / ".git").mkdir(parents=True)
        (self.checkout / "scripts").mkdir()

    def _adapter(self, path: Path) -> Path:
        installer = path / "hermes/scripts/install.sh"
        installer.parent.mkdir(parents=True)
        installer.write_text(
            'printf "%s" "$ANOLISA_ADAPTER_DIR" > "$HERMES_HOME/installed-from"\n',
            encoding="utf-8",
        )
        (path / "manifest.json").write_text("{}", encoding="utf-8")
        return path

    def _source_adapter(self) -> Path:
        return self._adapter(self.root / "src/tokenless/adapters/tokenless")

    def _install(self, *command: str, cwd: Path, override=None, stdin=None):
        """Run the installer and return the adapter it used, if any."""
        marker = self.home / "installed-from"
        marker.unlink(missing_ok=True)
        env = {
            "HOME": str(self.home),
            "HERMES_HOME": str(self.home),
            "PATH": os.environ["PATH"],
        }
        if override is not None:
            env["ANOLISA_TOKENLESS_ADAPTER_DIR"] = str(override)
        result = subprocess.run(
            [BASH, *command],
            cwd=cwd,
            env=env,
            input=(stdin or "").encode("utf-8"),
            capture_output=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, b"")
        if not marker.exists():
            return None
        used = marker.read_text(encoding="utf-8")
        self.assertTrue(os.path.isabs(used), used)
        return Path(os.path.realpath(used))

    def test_source_tree_adapter_is_found_for_every_script_path(self) -> None:
        adapter = self._source_adapter()
        for script, cwd in (
            ("./scripts/install.sh", self.skill),
            ("scripts/install.sh", self.skill),
            ("install.sh", self.script.parent),
            ("../scripts/install.sh", self.script.parent),
            (str(self.script), self.home),
        ):
            with self.subTest(script=script):
                self.assertEqual(self._install(script, cwd=cwd), adapter)

    def test_relative_symlink_to_the_script_is_followed(self) -> None:
        adapter = self._source_adapter()
        links = self.root / "links"
        links.mkdir()
        (links / "real").symlink_to("../src/os-skills/ai/install-hermes/scripts/install.sh")
        (links / "install").symlink_to("real")
        for script, cwd in (("./install", links), ("links/install", self.root)):
            with self.subTest(script=script):
                self.assertEqual(self._install(script, cwd=cwd), adapter)

    def test_override_is_relative_to_the_starting_directory(self) -> None:
        adapter = self._adapter(self.root / "my adapter")
        # An identically named path in the checkout must not be used instead.
        self._adapter(self.checkout / "my adapter")
        for override in ("my adapter", "./my adapter", adapter):
            with self.subTest(override=str(override)):
                self.assertEqual(
                    self._install(str(self.script), cwd=self.root, override=override),
                    adapter,
                )

    def test_candidate_order_is_unchanged(self) -> None:
        override = self.root / "override"
        candidates = [
            self._adapter(override),
            self._adapter(self.system),
            self._adapter(self.home / ".local/share/anolisa/adapters/tokenless"),
            self._source_adapter(),
        ]
        for adapter in candidates:
            with self.subTest(expected=adapter.relative_to(self.root)):
                self.assertEqual(
                    self._install(
                        "src/os-skills/ai/install-hermes/scripts/install.sh",
                        cwd=self.root,
                        override="override",
                    ),
                    adapter,
                )
            # Without its manifest, a candidate is passed over.
            (adapter / "manifest.json").unlink()
        self.assertIsNone(
            self._install("./scripts/install.sh", cwd=self.skill, override="")
        )

    def test_skip_tokenless_installs_nothing(self) -> None:
        self._source_adapter()
        self.assertIsNone(
            self._install("./scripts/install.sh", "--skip-tokenless", cwd=self.skill)
        )

    def test_piped_script_has_no_source_tree(self) -> None:
        self._source_adapter()
        # $0 is "bash" here, so it says nothing about where the script is.
        self.assertIsNone(
            self._install("-s", cwd=self.script.parent, stdin=self.harness)
        )
        adapter = self._adapter(self.root / "override")
        self.assertEqual(
            self._install("-s", cwd=self.root, stdin=self.harness, override="override"),
            adapter,
        )


if __name__ == "__main__":
    unittest.main()
