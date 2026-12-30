#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for cosh-guide reference validation."""

from __future__ import annotations

import importlib.util
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others"
    / "cosh-guide"
    / "scripts"
    / "validate-docs.py"
)


def load_validator():
    spec = importlib.util.spec_from_file_location("cosh_guide_validate_docs", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class TestCoshGuideDocs(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest(f"missing script: {SCRIPT}")
        cls.validator = load_validator()

    def test_repository_references_pass(self) -> None:
        self.assertEqual(self.validator.validate(), [])

    def _copy_references(self, root: str) -> Path:
        return shutil.copytree(self.validator.REFERENCE_DIR, Path(root) / "reference")

    def test_each_reference_linked_from_the_skill_is_required(self) -> None:
        skill = (SCRIPT.parents[1] / "SKILL.md").read_text(encoding="utf-8")
        names = set(re.findall(r"\]\(reference/([^/#)\s]+\.md)(?:#[^)]*)?\)", skill))
        self.assertTrue(names)
        for missing in sorted(names):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as tmp:
                refs = self._copy_references(tmp)
                (refs / missing).unlink()
                self.assertEqual(
                    self.validator.validate(refs),
                    [f"missing required file: {missing}"],
                )

    def test_misspelled_coplit_shell_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refs = Path(tmp)
            (refs / "features.md").write_text(
                "// ~/.coplit-shell/locales/es.js\n", encoding="utf-8"
            )
            errors = self.validator.validate(refs)
        joined = "\n".join(errors)
        self.assertIn("coplit-shell", joined)
        self.assertIn("missing required pattern", joined)

    def test_missing_locale_example_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refs = Path(tmp)
            (refs / "features.md").write_text(
                "Create files in ~/.copilot-shell/locales/\n", encoding="utf-8"
            )
            errors = self.validator.validate(refs)
        joined = "\n".join(errors)
        self.assertIn("~/.copilot-shell/locales/es.js", joined)

    def test_empty_reference_directory_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            errors = self.validator.validate(Path(tmp))
        self.assertEqual(errors, ["no reference markdown files found"])

    def test_other_markdown_cannot_replace_a_required_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refs = Path(tmp)
            (refs / "commands.md").write_text("commands", encoding="utf-8")
            errors = self.validator.validate(refs)
        self.assertIn("missing required file: features.md", errors)

    def test_reports_bad_encoding_and_keeps_checking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refs = Path(tmp)
            (refs / "commands.md").write_bytes(b"\xff")
            (refs / "features.md").write_text("coplit-shell", encoding="utf-8")
            errors = self.validator.validate(refs)
        joined = "\n".join(errors)
        self.assertIn("commands.md: cannot read", joined)
        self.assertIn("features.md: forbidden pattern", joined)

    def test_reports_io_errors(self) -> None:
        with patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
            self.assertIn("cannot list", "\n".join(self.validator.validate()))
        with patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            errors = self.validator.validate()
        self.assertIn("features.md: cannot read", "\n".join(errors))

    @unittest.skipUnless(os.name == "posix", "requires POSIX symlinks")
    def test_rejects_symlinked_files_and_reference_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            refs = root / "refs"
            refs.mkdir()
            real = self._copy_references(tmp)
            target = real / "features.md"
            (refs / "features.md").symlink_to(target)
            errors = self.validator.validate(refs)
            self.assertIn("features.md: symlink", "\n".join(errors))

            linked = root / "linked"
            linked.symlink_to(real, target_is_directory=True)
            self.assertEqual(self.validator.validate(real), [])
            errors = self.validator.validate(linked)
            self.assertIn("reference directory: symlink", "\n".join(errors))

    def test_rejects_junction_reference_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refs = Path(tmp)
            (refs / "features.md").write_text(
                "~/.copilot-shell/locales/es.js", encoding="utf-8"
            )
            with patch.object(
                self.validator,
                "_is_link_or_junction",
                side_effect=lambda path: path == refs,
            ):
                errors = self.validator.validate(refs)
        self.assertIn("reference directory: symlink or junction", "\n".join(errors))

    def test_rejects_junction_reference_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refs = Path(tmp)
            target = refs / "features.md"
            target.write_text("~/.copilot-shell/locales/es.js", encoding="utf-8")
            with patch.object(
                self.validator,
                "_is_link_or_junction",
                side_effect=lambda path: path == target,
            ):
                errors = self.validator.validate(refs)
        self.assertIn("features.md: symlink or junction", "\n".join(errors))

    def test_main_returns_zero_for_repository_references(self) -> None:
        self.assertEqual(self.validator.main(), 0)

    def test_sibling_locale_name_does_not_satisfy_required_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refs = Path(tmp)
            (refs / "features.md").write_text(
                "// ~/.copilot-shell/locales/es.json\n", encoding="utf-8"
            )
            errors = self.validator.validate(refs)
        joined = "\n".join(errors)
        self.assertIn("missing required pattern", joined)
        self.assertIn("~/.copilot-shell/locales/es.js", joined)

    def test_longer_locale_suffixes_do_not_satisfy_required_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refs = Path(tmp)
            for suffix in (".bak", "x", "/", "-old"):
                (refs / "features.md").write_text(
                    f"// ~/.copilot-shell/locales/es.js{suffix}\n", encoding="utf-8"
                )
                errors = self.validator.validate(refs)
                self.assertIn(
                    "missing required pattern", "\n".join(errors), suffix
                )

    def test_backticked_locale_example_satisfies_required_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refs = self._copy_references(tmp)
            (refs / "features.md").write_text(
                "Create files in `~/.copilot-shell/locales/` and read "
                "`~/.copilot-shell/locales/es.js`.\n",
                encoding="utf-8",
            )
            self.assertEqual(self.validator.validate(refs), [])

    def test_sentence_ending_locale_example_satisfies_required_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refs = self._copy_references(tmp)
            (refs / "features.md").write_text(
                "The Spanish locale lives in ~/.copilot-shell/locales/es.js.\n",
                encoding="utf-8",
            )
            self.assertEqual(self.validator.validate(refs), [])

    def test_required_path_pattern_stops_at_a_path_boundary(self) -> None:
        example = "~/.copilot-shell/locales/es.js"
        accepted = (
            "~/.copilot-shell/locales/es.js",
            "`~/.copilot-shell/locales/es.js`",
            "read ~/.copilot-shell/locales/es.js.",
            "// ~/.copilot-shell/locales/es.js\n",
            '"~/.copilot-shell/locales/es.js"',
        )
        rejected = (
            "~/.copilot-shell/locales/es.json",
            "~/.copilot-shell/locales/es.js.bak",
            "~/.copilot-shell/locales/es.jsx",
            "~/.copilot-shell/locales/es.js/",
            "~/.copilot-shell/locales/es.js-1",
            "~/.copilot-shell/locales/es.js~",
        )
        for text in accepted:
            self.assertTrue(self.validator.has_required_path(text, example), text)
        for text in rejected:
            self.assertFalse(self.validator.has_required_path(text, example), text)


    def test_cli_rejects_unknown_arguments_before_validation(self) -> None:
        for argv in (["--docs-dir=elsewhere"], ["--bogus", "x"], ["extra"]):
            with self.subTest(argv=argv):
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), *argv],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("usage:", result.stderr)
                self.assertIn("unrecognized arguments:", result.stderr)

        with patch.object(self.validator, "validate") as mock_validate:
            stderr = io.StringIO()
            with patch.object(sys, "stderr", stderr):
                with self.assertRaises(SystemExit) as ctx:
                    self.validator.main(["--docs-dir=elsewhere"])
            self.assertEqual(ctx.exception.code, 2)
            mock_validate.assert_not_called()
            self.assertIn("usage:", stderr.getvalue())

    def test_cli_help_prints_usage_and_exits_zero(self) -> None:
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag):
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), flag],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stderr, "")
                self.assertIn("usage:", result.stdout)

    def test_cli_bare_invocation_and_in_process_main_pass(self) -> None:
        result = subprocess.run(
            [sys.executable, str(SCRIPT)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")
        self.assertIn("cosh-guide references OK", result.stdout)

        stdout = io.StringIO()
        with patch.object(sys, "argv", ["validate-docs.py", "--unrelated-runner-flag"]):
            with patch.object(sys, "stdout", stdout):
                self.assertEqual(self.validator.main(), 0)
        self.assertIn("cosh-guide references OK", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
