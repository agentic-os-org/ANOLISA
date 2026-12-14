"""Keep an optional Node.js extraction failure local to install_node."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesNodeExtractionTest(unittest.TestCase):
    def test_partial_archive_does_not_abort_setup(self):
        self.check_install(False)

    def test_complete_archive_still_installs(self):
        self.check_install(True)

    def check_install(self, success):
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_node() {")
        function = source[start:source.index("\n}", start) + 2]
        for suffix, flags in (("xz", "xf"), ("gz", "xzf")):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as root:
                script = "set -e\n" + function + r"""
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
    else
        return 2
    fi
}
install_node
echo "continued=$HAS_NODE"
"""
                tmp = Path(root) / "tmp"
                tmp.mkdir()
                result = subprocess.run(
                    ["bash", "-c", script], cwd=root, capture_output=True, text=True,
                    env={"PATH": os.environ["PATH"], "HOME": root,
                         "TMPDIR": str(tmp), "SUFFIX": suffix,
                         "COMPLETE": "yes" if success else "no"}, timeout=5,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"flags={flags}", result.stdout)
                self.assertIn(f"continued={str(success).lower()}", result.stdout)
                self.assertEqual(list(tmp.iterdir()), [])
                self.assertEqual((Path(root) / ".hermes/node").is_dir(), success)


if __name__ == "__main__":
    unittest.main()
