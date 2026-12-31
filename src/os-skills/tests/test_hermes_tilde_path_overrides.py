"""Tilde-prefixed Hermes installer path overrides must resolve against HOME."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash")


@unittest.skipUnless(BASH, "requires Bash")
class HermesTildePathOverrideTests(unittest.TestCase):
    def _run_probe(self, root: Path, args: list, extra_env: dict, home: str | None = None) -> dict:
        source = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(source.endswith("\nmain"))
        body = '\nprintf "HOME=%s\\nDIR=%s\\nPWD=%s\\n" "$HERMES_HOME" "$INSTALL_DIR" "$PWD"\n'
        result = subprocess.run(
            [BASH, "-s", "--", *args],
            cwd=root,
            input=(source.removesuffix("main") + body).encode("utf-8"),
            capture_output=True,
            env={"HOME": home if home is not None else str(root), "PATH": os.environ["PATH"], **extra_env},
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return dict(line.split("=", 1) for line in result.stdout.decode("utf-8").splitlines() if "=" in line)

    def test_path_flags_expand_leading_tilde(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for label, args, expected_home, expected_dir in (
                ("dir flag", ["--dir", "~/hermes checkout"], root / ".hermes", root / "hermes checkout"),
                ("home flag", ["--hermes-home", "~/hermes data"], root / "hermes data", root / "hermes data/hermes-agent"),
                ("dir flag trailing slash", ["--dir", "~/hermes checkout/"], root / ".hermes", root / "hermes checkout"),
            ):
                with self.subTest(case=label):
                    parsed = self._run_probe(root, args, {})
                    self.assertEqual(Path(parsed["HOME"]).resolve(), expected_home)
                    self.assertEqual(Path(parsed["DIR"]).resolve(), expected_dir)

    def test_environment_overrides_expand_leading_tilde(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            parsed = self._run_probe(
                root,
                [],
                {"HERMES_HOME": "~/env home", "HERMES_INSTALL_DIR": "~/env dir"},
            )
            self.assertEqual(Path(parsed["HOME"]).resolve(), root / "env home")
            self.assertEqual(Path(parsed["DIR"]).resolve(), root / "env dir")

    def test_bare_tilde_resolves_to_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for label, args, expected_home, expected_dir in (
                ("home flag", ["--hermes-home", "~"], root, root / "hermes-agent"),
                ("dir flag", ["--dir", "~"], root / ".hermes", root),
            ):
                with self.subTest(case=label):
                    parsed = self._run_probe(root, args, {})
                    self.assertEqual(Path(parsed["HOME"]).resolve(), expected_home)
                    self.assertEqual(Path(parsed["DIR"]).resolve(), expected_dir)

    def test_other_user_tilde_and_relative_paths_stay_relative(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for label, args, expected_home, expected_dir in (
                ("named user", ["--dir", "~other/checkout"], root / ".hermes", root / "~other/checkout"),
                ("relative home", ["--hermes-home", "team data"], root / "team data", root / "team data/hermes-agent"),
            ):
                with self.subTest(case=label):
                    parsed = self._run_probe(root, args, {})
                    self.assertEqual(Path(parsed["HOME"]).resolve(), expected_home)
                    self.assertEqual(Path(parsed["DIR"]).resolve(), expected_dir)

    def test_tilde_expansion_ignores_trailing_slash_in_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            home = root / "home dir"
            home.mkdir()
            parsed = self._run_probe(root, ["--hermes-home", "~/hermes data"], {}, home=str(home) + "/")
            self.assertEqual(Path(parsed["HOME"]).resolve(), home / "hermes data")
            self.assertEqual(Path(parsed["DIR"]).resolve(), home / "hermes data/hermes-agent")


if __name__ == "__main__":
    unittest.main()
