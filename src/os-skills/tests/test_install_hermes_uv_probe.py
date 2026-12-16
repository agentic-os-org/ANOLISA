"""Hermes installer UV version-probe regressions; no installation commands."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


@unittest.skipUnless(os.name == "posix" and Path("/bin/bash").is_file(), "bash required")
class HermesUvProbeTests(unittest.TestCase):
    def run_probe(self, candidate, spaced):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / ("fixture home" if spaced else "home")
            bindir = root / "bin"
            bindir.mkdir()
            home.mkdir()

            def stub(path, body):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
                path.chmod(0o755)

            stub(bindir / "uname", '[[ "$*" == "-s" ]] || exit 97\necho Darwin\n')
            stub(bindir / "curl", 'echo "unexpected download"\nexit 96\n')
            uv = bindir / "uv" if candidate == "path" else home / candidate / "bin/uv"
            stub(uv, '[[ "$*" == "--version" ]] || exit 98\necho uv 1.2.3\n')
            # Terminate immediately before Python/package setup. The actual
            # installer entry point and UV discovery/probe are not replaced.
            fixture = root / "bash-env"
            fixture.write_text(
                "set -T\n"
                "trap 'if [[ \"$BASH_COMMAND\" == check_python ]]; then "
                "echo UV_PROBE_COMPLETE; exit 0; fi' DEBUG\n",
                encoding="utf-8",
            )
            return subprocess.run(
                ["/bin/bash", str(SCRIPT), "--skip-tokenless"],
                cwd=root,
                env={
                    "BASH_ENV": str(fixture),
                    "HOME": str(home),
                    "PATH": str(bindir),
                    "LC_ALL": "C",
                },
                capture_output=True,
                text=True,
                timeout=8,
            )

    def test_existing_fallback_uv_binary_in_home_with_spaces(self):
        for candidate in (".local", ".cargo"):
            with self.subTest(candidate=candidate):
                result = self.run_probe(candidate, True)
                self.assert_probe(result)

    def test_existing_uv_controls(self):
        for candidate in ("path", ".local", ".cargo"):
            with self.subTest(candidate=candidate):
                result = self.run_probe(candidate, False)
                self.assert_probe(result)

    def assert_probe(self, result):
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("uv 1.2.3", output)
        self.assertIn("UV_PROBE_COMPLETE", output)
        self.assertNotIn("unexpected download", output)


if __name__ == "__main__":
    unittest.main()
