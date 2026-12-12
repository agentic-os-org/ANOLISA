"""The Hermes installer must keep using the checkout after clone_repo changes cwd."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash")


@unittest.skipUnless(BASH, "requires Bash")
class HermesInstallDirTests(unittest.TestCase):
    def test_update_keeps_the_selected_checkout_after_cd(self) -> None:
        source = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(source.endswith("\nmain"))
        # Run the real option parser and checkout logic with no network or setup.
        harness = source.removesuffix("main") + r"""
git() {
    case "$1" in
        status|fetch|checkout|pull) return 0 ;;
        *) exit 90 ;;
    esac
}
start=$PWD
[[ -d "$INSTALL_DIR/.git" ]] || exit 91
clone_repo
[[ "$PWD" -ef "$start/sample agent" ]] || exit 92
[[ "$INSTALL_DIR" -ef "$PWD" ]] || exit 93
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sample agent" / ".git").mkdir(parents=True)
            for args in (["--dir", "sample agent"], []):
                with self.subTest(args=args):
                    env = dict(os.environ, HERMES_INSTALL_DIR="unused" if args else "sample agent")
                    env.pop("BASH_ENV", None)
                    env.pop("CDPATH", None)
                    result = subprocess.run(
                        [BASH, "-s", "--", *args],
                        cwd=root,
                        input=harness.encode("utf-8"),
                        capture_output=True,
                        env=env,
                        timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
