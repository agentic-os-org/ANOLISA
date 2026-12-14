"""Exercise the optional Hermes Node.js installer in a disposable home."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesNodeExtractionTest(unittest.TestCase):
    def test_partial_archive_does_not_abort_setup(self):
        self.check_install(False)

    def test_complete_archive_still_installs(self):
        self.check_install(True)

    def check_install(self, success: bool) -> None:
        for suffix, flags in (("xz", "xf"), ("gz", "xzf")):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as root:
                home = Path(root)
                output = self.run_install(home, suffix=suffix, complete=success)
                self.assertIn(f"flags={flags}", output)
                self.assertIn(f"continued={str(success).lower()}", output)
                self.assertEqual((home / ".hermes/node").is_dir(), success)
                if success:
                    self.assertEqual(
                        (home / ".local/bin/node").resolve(),
                        home / ".hermes/node/bin/node",
                    )

    def test_occupied_runtime_is_kept(self) -> None:
        for kind in ("file", "directory", "dangling", "during-extraction"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as root:
                home = Path(root)
                target = home / ".hermes/node"
                target.parent.mkdir()
                if kind == "file":
                    target.write_bytes(b"keep")
                elif kind == "directory":
                    target.mkdir()
                    (target / "note").write_bytes(b"keep")
                elif kind == "dangling":
                    target.symlink_to("missing")

                output = self.run_install(home, occupied=kind == "during-extraction")
                self.assertIn("continued=false", output)
                self.assertFalse((home / ".local/bin").exists())
                if kind == "file":
                    self.assertEqual(target.read_bytes(), b"keep")
                elif kind == "dangling":
                    self.assertEqual(os.readlink(target), "missing")
                else:
                    self.assertEqual(list(target.iterdir()), [target / "note"])
                    self.assertEqual((target / "note").read_bytes(), b"keep")

    def test_existing_local_commands_survive_a_successful_install(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            commands = home / ".local/bin"
            commands.mkdir(parents=True)
            (commands / "node").write_bytes(b"keep")
            (commands / "npm").symlink_to("missing")
            (commands / "npx").mkdir()

            output = self.run_install(home)
            self.assertIn("continued=true", output)
            self.assertEqual((commands / "node").read_bytes(), b"keep")
            self.assertEqual(os.readlink(commands / "npm"), "missing")
            self.assertEqual(list((commands / "npx").iterdir()), [])
            self.assertTrue((home / ".hermes/node/bin/node").is_file())

    def run_install(
        self,
        home: Path,
        *,
        suffix: str = "xz",
        complete: bool = True,
        occupied: bool = False,
    ) -> str:
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_node() {")
        function = source[start : source.index("\n}", start) + 2]
        script = (
            "set -e\n"
            + function
            + r"""
DISTRO=linux OS=linux NODE_VERSION=22 HAS_NODE=true
HERMES_HOME="$HOME/.hermes"
log_info() { :; }
log_success() { :; }
log_warn() { echo "$1"; }
uname() { echo x86_64; }
mktemp() { command mktemp -d "$TMPDIR/node.XXXXXXXX"; }
curl() {
    if [ "$3" = "-o" ]; then
        : > "$4"
    else
        echo "node-v22.1.0-linux-x64.tar.$SUFFIX"
    fi
}
tar() {
    echo "flags=$1"
    mkdir -p "$4/node-v22.1.0-linux-x64/bin"
    if [ "$COMPLETE" = yes ]; then
        printf '#!/bin/sh\necho v22.1.0\n' > "$4/node-v22.1.0-linux-x64/bin/node"
        chmod +x "$4/node-v22.1.0-linux-x64/bin/node"
        if [ "$OCCUPIED" = yes ]; then
            mkdir "$HERMES_HOME/node"
            printf keep > "$HERMES_HOME/node/note"
        fi
    else
        return 2
    fi
}
install_node
echo "continued=$HAS_NODE"
"""
        )
        tmp = home / "tmp"
        tmp.mkdir()
        result = subprocess.run(
            ["bash", "-c", script],
            cwd=home,
            capture_output=True,
            text=True,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(home),
                "TMPDIR": str(tmp),
                "SUFFIX": suffix,
                "COMPLETE": "yes" if complete else "no",
                "OCCUPIED": "yes" if occupied else "no",
            },
            timeout=5,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(tmp.iterdir()), [])
        return result.stdout


if __name__ == "__main__":
    unittest.main()
