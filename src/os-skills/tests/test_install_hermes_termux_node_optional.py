"""Exercise the Hermes installer's optional Termux Node step offline."""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = (
    Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
)


@unittest.skipUnless(os.name == "posix" and Path("/bin/bash").is_file(), "bash required")
class HermesTermuxNodeTests(unittest.TestCase):
    def run_step(self, pkg_status, node_status, node_body="echo v22.16.0\n"):
        source = INSTALLER.read_text(encoding="utf-8")
        function = re.search(r"^install_node\(\) \{.*?^\}", source, re.M | re.S)
        self.assertIsNotNone(function)
        # Run only the production function in its real errexit mode. The
        # Termux arm uses these fixture commands; no installer main is run.
        script = '''set -e
log_info() { printf '%s\\n' "$*"; }
log_success() { printf '%s\\n' "$*"; }
log_warn() { printf '%s\\n' "$*"; }
DISTRO=termux
HAS_NODE=false
''' + function.group() + '\ninstall_node\nprintf "continued: HAS_NODE=%s\\n" "$HAS_NODE"\n'
        with tempfile.TemporaryDirectory(prefix="hermes-termux-node-") as tmp:
            root = Path(tmp)
            bindir = root / "bin"
            bindir.mkdir()
            for folder in ("home", "cache", "tmp"):
                (root / folder).mkdir()

            def stub(name, body):
                path = bindir / name
                path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
                path.chmod(0o755)

            stub("pkg", f'[[ "$*" == "install -y nodejs" ]] || exit 93\nexit {pkg_status}\n')
            if node_status is not None:
                stub(
                    "node",
                    '[[ "$*" == "--version" ]] || exit 94\n'
                    + node_body
                    + f'exit {node_status}\n',
                )
            return subprocess.run(
                ["/bin/bash", "-c", script],
                cwd=root,
                env={
                    "PATH": str(bindir),
                    "HOME": str(root / "home"),
                    "XDG_CACHE_HOME": str(root / "cache"),
                    "TMPDIR": str(root / "tmp"),
                },
                capture_output=True,
                text=True,
                timeout=10,
            )

    def test_pkg_success_but_unusable_node_does_not_abort(self):
        for node_status in (None, 42):
            with self.subTest(node_status=node_status):
                result = self.run_step(0, node_status)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("could not run after pkg install", result.stdout)
                self.assertIn("continued: HAS_NODE=false", result.stdout)

    def test_blank_and_whitespace_versions_are_not_reported_as_installed(self):
        # A pkg shim can exit 0 while printing nothing usable.
        for body in ("printf '   \\r\\n'\n", "printf '\\n'\n"):
            with self.subTest(body=body):
                result = self.run_step(0, 0, body)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("could not run after pkg install", result.stdout)
                self.assertNotIn("installed via pkg", result.stdout)
                self.assertIn("continued: HAS_NODE=false", result.stdout)

    def test_padded_version_is_trimmed_in_the_success_line(self):
        result = self.run_step(0, 0, "printf '  v22.16.0  \\r\\n'\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Node.js v22.16.0 installed via pkg", result.stdout)
        self.assertIn("continued: HAS_NODE=true", result.stdout)

    def test_success_and_package_error_keep_their_behavior(self):
        for pkg_status, node_status, expected in ((0, 0, "true"), (1, None, "false")):
            with self.subTest(pkg_status=pkg_status):
                result = self.run_step(pkg_status, node_status)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"continued: HAS_NODE={expected}", result.stdout)


if __name__ == "__main__":
    unittest.main()
