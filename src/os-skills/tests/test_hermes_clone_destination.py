"""Hermes clone retries must never remove a caller-supplied path."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesCloneDestinationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.target = self.root / "sample checkout"

    def clone(self, git_override=""):
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("clone_repo() {")
        function = source[start : source.index("\n}", start) + 2]
        script = f"""set -e
log_info() {{ :; }}
log_success() {{ :; }}
log_error() {{ echo "$1" >&2; }}
{function}
{git_override}
clone_repo
"""
        return subprocess.run(
            ["bash", "-c", script],
            check=False,
            cwd=self.root,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(self.root),
                "INSTALL_DIR": str(self.target),
                "BRANCH": "main",
                "REPO_URL_SSH": str(self.root / "missing-ssh"),
                "REPO_URL_HTTPS": str(self.root / "missing-https"),
                "GIT_ALLOW_PROTOCOL": "file",
                "GIT_CONFIG_NOSYSTEM": "1",
            },
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_existing_file_survives_failed_install(self):
        self.target.write_bytes(b"original\n")
        result = self.clone()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.target.is_file(), result.stderr)
        self.assertEqual(self.target.read_bytes(), b"original\n")

    def test_dangling_link_survives_failed_install(self):
        self.target.symlink_to("missing")
        result = self.clone()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.target.is_symlink(), result.stderr)
        self.assertEqual(os.readlink(self.target), "missing")

    def test_directory_created_during_ssh_attempt_is_preserved(self):
        result = self.clone(
            """git() {
    echo "$4"
    if [ "$4" = "$REPO_URL_SSH" ]; then
        mkdir "$INSTALL_DIR"
        echo keep > "$INSTALL_DIR/marker"
    fi
    return 1
}"""
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.target / "marker").is_file(), result.stderr)
        self.assertEqual(result.stdout.splitlines(), [str(self.root / "missing-ssh")])

    def test_clean_ssh_failure_still_retries_https(self):
        result = self.clone(
            """git() {
    echo "$4"
    [ "$4" = "$REPO_URL_HTTPS" ] && mkdir "$INSTALL_DIR"
}"""
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            [str(self.root / "missing-ssh"), str(self.root / "missing-https")],
        )
        self.assertTrue(self.target.is_dir())


if __name__ == "__main__":
    unittest.main()
