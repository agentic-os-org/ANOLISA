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

    def test_check_node_broken_managed_runtime_preserves_occupied_path_and_path_env(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            home, bindir = Path(root), Path(root) / "empty-bin"
            managed_bin = home / ".hermes/node/bin"
            bindir.mkdir()
            managed_bin.mkdir(parents=True)
            broken_node = managed_bin / "node"
            broken_node.write_text("#!/bin/sh\necho broken >&2\nexit 127\n", encoding="utf-8")
            broken_node.chmod(0o755)
            source = SCRIPT.read_text(encoding="utf-8")
            check_start, install_start = source.index("check_node() {"), source.index("install_node() {")
            check_fn = source[check_start : source.index("\n}", check_start) + 2]
            install_fn = source[install_start : source.index("\n}", install_start) + 2]
            script = (
                f"set -e\n{check_fn}\n{install_fn}\n"
                'DISTRO=linux OS=linux NODE_VERSION=22 HAS_NODE=true HERMES_HOME="$HOME/.hermes"\n'
                'log_info() { echo "INFO: $1"; }; log_success() { echo "SUCCESS: $1"; }; log_warn() { echo "WARN: $1"; }\n'
                'check_node\necho "continued=$HAS_NODE"\necho "final_path=$PATH"\n'
            )
            result = subprocess.run(["/bin/bash", "-c", script], cwd=home, capture_output=True, text=True, env={"PATH": str(bindir), "HOME": str(home), "LC_ALL": "C"}, timeout=10, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("continued=false", result.stdout)
            self.assertIn(f"final_path={bindir}", result.stdout)
            self.assertNotIn(str(managed_bin), result.stdout.split("final_path=", 1)[1])
            self.assertIn("Keeping existing path", result.stdout)
            self.assertTrue(broken_node.is_file())

    def test_index_or_staging_failure_skips_download_and_continues(self) -> None:
        for failure in ("no-index", "partial-index", "missing-tmp"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as root:
                home = Path(root)
                output = self.run_install(home, failure=failure, pipefail=failure == "no-index")
                self.assertIn("continued=false", output)
                self.assertNotIn("download=", output)
                self.assertFalse((home / ".hermes/node").exists())
                self.assertFalse((home / ".local/bin").exists())

    def test_pipefail_keeps_gzip_fallback_and_prefers_xz(self) -> None:
        for suffix, expected in (("gz", "gz"), ("both", "xz")):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as root:
                output = self.run_install(Path(root), suffix=suffix, pipefail=True)
                self.assertIn(f"download=node-v22.1.0-linux-x64.tar.{expected}", output)
                self.assertIn("continued=true", output)

    def run_install(
        self,
        home: Path,
        *,
        suffix: str = "xz",
        complete: bool = True,
        occupied: bool = False,
        failure: str = "",
        pipefail: bool = False,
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
        echo "download=${2##*/}"
        : > "$4"
    elif [ "$FAILURE" = no-index ]; then
        return 22
    elif [ "$SUFFIX" = both ]; then
        echo "node-v22.1.0-linux-x64.tar.gz"
        echo "node-v22.1.0-linux-x64.tar.xz"
    else
        echo "node-v22.1.0-linux-x64.tar.$SUFFIX"
        if [ "$FAILURE" = partial-index ]; then return 18; fi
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
            ["bash", *(["-o", "pipefail"] if pipefail else []), "-c", script],
            cwd=home,
            capture_output=True,
            text=True,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(home),
                "TMPDIR": str(tmp / "missing" if failure == "missing-tmp" else tmp),
                "FAILURE": failure,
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
