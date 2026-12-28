import importlib.util
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/check-component-versions.py"


def _load_checker():
    spec = importlib.util.spec_from_file_location("component_version_gate", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class KtunerVersionGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.checker = _load_checker()

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cargo = "src/ktuner/Cargo.toml"
        self.contract = "src/ktuner/component.toml"
        self.spec = "src/ktuner/ktuner.spec.in"
        (self.root / "src/ktuner").mkdir(parents=True)
        (self.root / self.cargo).write_text(
            '[package]\nname = "ktuner"\nversion = "0.1.0"\n', encoding="utf-8"
        )
        (self.root / self.contract).write_text(
            '[component]\nname = "ktuner"\nversion = "0.1.0"\n', encoding="utf-8"
        )
        (self.root / self.spec).write_text(
            "Name:           ktuner\n"
            "Version:        @VERSION@\n"
            "Release:        1\n",
            encoding="utf-8",
        )
        self.checker.ROOT = self.root

    def test_ktuner_is_registered_in_both_version_checks(self) -> None:
        self.assertIn((self.cargo, self.contract), self.checker.TOML_CONTRACTS)
        self.assertIn((self.cargo, self.spec), self.checker.VERSION_TEMPLATES)

    def test_matching_component_and_spec_pass(self) -> None:
        errors = []
        self.checker.check_equal(errors, self.cargo, self.contract)
        self.checker.check_template(errors, self.cargo, self.spec)
        self.assertEqual(errors, [])

    def test_component_version_mismatch_is_reported(self) -> None:
        (self.root / self.contract).write_text(
            '[component]\nname = "ktuner"\nversion = "99.99.99"\n', encoding="utf-8"
        )
        errors = []
        self.checker.check_equal(errors, self.cargo, self.contract)
        self.assertEqual(len(errors), 1)
        self.assertIn(self.contract, errors[0])
        self.assertIn("0.1.0", errors[0])
        self.assertIn("99.99.99", errors[0])

    def test_hardcoded_spec_version_is_rejected(self) -> None:
        (self.root / self.spec).write_text(
            "Name:           ktuner\n"
            "Version:        99.99.99\n"
            "Release:        1\n",
            encoding="utf-8",
        )
        errors = []
        self.checker.check_template(errors, self.cargo, self.spec)
        self.assertEqual(len(errors), 1)
        self.assertIn("@VERSION@", errors[0])

    def test_spec_rendering_wrong_version_is_rejected(self) -> None:
        (self.root / self.spec).write_text(
            "Name:           ktuner\n"
            "Version:        @VERSION@-bad\n"
            "Release:        1\n",
            encoding="utf-8",
        )
        errors = []
        self.checker.check_template(errors, self.cargo, self.spec)
        self.assertEqual(len(errors), 1)
        self.assertIn(self.spec, errors[0])

    def test_duplicate_spec_placeholder_is_rejected(self) -> None:
        (self.root / self.spec).write_text(
            "Name:           ktuner\n"
            "Version:        @VERSION@\n"
            "Release:        @VERSION@\n",
            encoding="utf-8",
        )
        errors = []
        self.checker.check_template(errors, self.cargo, self.spec)
        self.assertEqual(len(errors), 1)
        self.assertIn("@VERSION@", errors[0])

    def test_repository_ktuner_metadata_is_synchronized(self) -> None:
        errors = []
        self.checker.ROOT = ROOT
        self.checker.check_equal(errors, self.cargo, self.contract)
        self.checker.check_template(errors, self.cargo, self.spec)
        self.assertEqual(errors, [])

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_read_text_falls_back_to_index_for_sparse_checkout(self) -> None:
        repo = self.root / "sparse-repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / self.cargo).parent.mkdir(parents=True)
        (repo / self.spec).write_text("Version: @VERSION@\n", encoding="utf-8")
        (repo / "keep.txt").write_text("keep\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
            cwd=repo,
            check=True,
        )
        subprocess.run(
            ["git", "sparse-checkout", "init", "--no-cone"], cwd=repo, check=True
        )
        subprocess.run(
            ["git", "sparse-checkout", "set", "/keep.txt"], cwd=repo, check=True
        )
        self.assertFalse((repo / self.spec).exists())
        self.checker.ROOT = repo
        self.assertEqual(self.checker.read_text(self.spec), "Version: @VERSION@\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
