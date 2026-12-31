"""Validate the cosh-ng raw package stage root before any writes."""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

COMPONENT = Path(__file__).resolve().parents[1]
SCRIPT = COMPONENT / "packaging/raw/validate-stage.py"
PACKAGE = COMPONENT / "packaging/raw/package.sh"


def _load() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("cosh_validate_stage", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class StageRootValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="cosh-stage-root-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.module = _load()

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
        )

    def _make_link(self, target: Path, link: Path) -> None:
        target.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            result = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                self.skipTest(
                    f"cannot create junction: {result.stderr or result.stdout}"
                )
        else:
            try:
                os.symlink(target, link, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"cannot create symlink: {error}")
        self.addCleanup(self._remove_link, link)

    @staticmethod
    def _remove_link(link: Path) -> None:
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True)
        elif link.is_symlink():
            link.unlink()

    def test_empty_destdir_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "^DESTDIR is required by stage$"):
            self.module.validate_stage_root("")
        result = self._run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR: DESTDIR is required by stage", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_relative_destdir_rejected(self) -> None:
        with self.assertRaisesRegex(
            ValueError, "DESTDIR must be an absolute path: relative/stage"
        ):
            self.module.validate_stage_root("relative/stage")
        result = self._run_cli("relative/stage")
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR: DESTDIR must be an absolute path", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_leading_dash_destdir_rejected(self) -> None:
        for value in ("-h", "--help", "--he", "-t", "--"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(
                    ValueError,
                    f"^DESTDIR must be an absolute path: {re.escape(value)}$",
                ):
                    self.module.validate_stage_root(value)
                result = self._run_cli(value)
                self.assertEqual(result.returncode, 1)
                self.assertIn(
                    f"ERROR: DESTDIR must be an absolute path: {value}",
                    result.stderr,
                )
                self.assertNotIn("Traceback", result.stderr)

    def test_dot_segments_rejected(self) -> None:
        for value in (
            f"{self.root}{os.sep}a{os.sep}..{os.sep}stage",
            f"{self.root}{os.sep}.{os.sep}stage",
        ):
            with self.subTest(value=value):
                with self.assertRaisesRegex(
                    ValueError, "DESTDIR contains dot segments"
                ):
                    self.module.validate_stage_root(value)
                result = self._run_cli(value)
                self.assertEqual(result.returncode, 1)
                self.assertIn(
                    "ERROR: DESTDIR contains dot segments", result.stderr
                )
                self.assertNotIn("Traceback", result.stderr)

    def test_filesystem_root_rejected(self) -> None:
        root = str(Path(self.root.anchor))
        with self.assertRaisesRegex(
            ValueError, "^DESTDIR must not be the filesystem root$"
        ):
            self.module.validate_stage_root(root)
        result = self._run_cli(root)
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "ERROR: DESTDIR must not be the filesystem root", result.stderr
        )
        self.assertNotIn("Traceback", result.stderr)

    def test_missing_destdir_accepted_without_creating_it(self) -> None:
        missing = self.root / "new" / "nested" / "stage"
        self.assertEqual(
            self.module.validate_stage_root(str(missing)),
            Path(os.path.normpath(str(missing))),
        )
        result = self._run_cli(str(missing))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")
        self.assertFalse(missing.exists())

    def test_existing_empty_directory_accepted(self) -> None:
        stage = self.root / "stage"
        stage.mkdir()
        self.assertEqual(self.module.validate_stage_root(str(stage)), stage)
        result = self._run_cli(str(stage))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_existing_file_rejected(self) -> None:
        stage = self.root / "stage"
        stage.write_text("not a directory\n", encoding="utf-8")
        with self.assertRaisesRegex(
            ValueError, "DESTDIR must be a directory"
        ):
            self.module.validate_stage_root(str(stage))
        result = self._run_cli(str(stage))
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR: DESTDIR must be a directory", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_file_ancestor_rejected(self) -> None:
        blocker = self.root / "blocker"
        blocker.write_text("file\n", encoding="utf-8")
        stage = blocker / "stage"
        with self.assertRaisesRegex(
            ValueError, "DESTDIR ancestor is not a directory"
        ):
            self.module.validate_stage_root(str(stage))
        result = self._run_cli(str(stage))
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "ERROR: DESTDIR ancestor is not a directory", result.stderr
        )
        self.assertNotIn("Traceback", result.stderr)

    def test_linked_stage_root_rejected(self) -> None:
        target = self.root / "target"
        target.mkdir()
        link = self.root / "stage-link"
        self._make_link(target, link)
        with self.assertRaisesRegex(
            ValueError, "^DESTDIR must not be a symlink or junction$"
        ):
            self.module.validate_stage_root(str(link))
        result = self._run_cli(str(link))
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "ERROR: DESTDIR must not be a symlink or junction", result.stderr
        )
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(list(target.iterdir()), [])

    def test_linked_ancestor_rejected(self) -> None:
        target = self.root / "target"
        target.mkdir()
        link = self.root / "linked-parent"
        self._make_link(target, link)
        for stage in (link / "stage", link / "nested" / "stage"):
            with self.subTest(stage=stage):
                with self.assertRaisesRegex(
                    ValueError,
                    "DESTDIR ancestor must not be a symlink or junction",
                ):
                    self.module.validate_stage_root(str(stage))
                result = self._run_cli(str(stage))
                self.assertEqual(result.returncode, 1)
                self.assertIn(
                    "ERROR: DESTDIR ancestor must not be a symlink or junction",
                    result.stderr,
                )
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(list(target.iterdir()), [])

    def test_is_link_detects_created_link_and_regular_paths(self) -> None:
        target = self.root / "target"
        target.mkdir()
        link = self.root / "stage-link"
        self._make_link(target, link)
        self.assertTrue(self.module.is_link(link))
        self.assertFalse(self.module.is_link(target))
        regular = self.root / "regular"
        regular.write_text("file\n", encoding="utf-8")
        self.assertFalse(self.module.is_link(regular))

    @unittest.skipUnless(shutil.which("bash"), "requires Bash")
    def test_package_stage_rejects_linked_root_before_input_checks(self) -> None:
        target = self.root / "target"
        target.mkdir()
        link = self.root / "stage-link"
        self._make_link(target, link)
        env = {
            **os.environ,
            "COSH_NG_SOURCE_DIR": str(self.root / "missing-source"),
            "TARGET_OS": "linux",
            "TARGET_ARCH": "x86_64",
            "AWPRJ": "anolisa",
            "DESTDIR": str(link),
        }
        for name in ("MSYS_NO_PATHCONV", "MSYS2_ARG_CONV_EXCL"):
            env.pop(name, None)
        result = subprocess.run(
            ["bash", PACKAGE.as_posix(), "stage"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(
            "ERROR: DESTDIR must not be a symlink or junction", result.stderr
        )
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(list(target.iterdir()), [])

    @unittest.skipUnless(shutil.which("bash"), "requires Bash")
    def test_package_stage_accepts_missing_root_before_input_checks(self) -> None:
        missing = self.root / "missing-stage"
        env = {
            **os.environ,
            "COSH_NG_SOURCE_DIR": str(self.root / "missing-source"),
            "TARGET_OS": "linux",
            "TARGET_ARCH": "x86_64",
            "AWPRJ": "anolisa",
            "DESTDIR": str(missing),
        }
        for name in ("MSYS_NO_PATHCONV", "MSYS2_ARG_CONV_EXCL"):
            env.pop(name, None)
        result = subprocess.run(
            ["bash", PACKAGE.as_posix(), "stage"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("missing packaging input", result.stderr)
        self.assertNotIn("DESTDIR", result.stderr)
        self.assertFalse(missing.exists())

    @unittest.skipUnless(shutil.which("bash"), "requires Bash")
    def test_package_stage_rejects_leading_dash_before_input_checks(self) -> None:
        env = {
            **os.environ,
            "COSH_NG_SOURCE_DIR": str(self.root / "missing-source"),
            "TARGET_OS": "linux",
            "TARGET_ARCH": "x86_64",
            "AWPRJ": "anolisa",
            "DESTDIR": "--help",
        }
        for name in ("MSYS_NO_PATHCONV", "MSYS2_ARG_CONV_EXCL"):
            env.pop(name, None)
        result = subprocess.run(
            ["bash", PACKAGE.as_posix(), "stage"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(
            "ERROR: DESTDIR must be an absolute path: --help", result.stderr
        )
        self.assertNotIn("missing packaging input", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_package_script_validates_before_stage_writes(self) -> None:
        script = PACKAGE.read_text(encoding="utf-8")
        call = 'python3 "$SCRIPT_DIR/validate-stage.py" "${DESTDIR:-}"'
        self.assertIn(call, script)
        self.assertLess(script.index(call), script.index("stage_payload \"$DESTDIR\""))
        self.assertNotIn(
            '[ -n "${DESTDIR:-}" ] || die "DESTDIR is required by stage"', script
        )
        if shutil.which("bash"):
            subprocess.run(
                ["bash", "-n", PACKAGE.as_posix()],
                check=True,
                capture_output=True,
                text=True,
            )


if __name__ == "__main__":
    unittest.main()
