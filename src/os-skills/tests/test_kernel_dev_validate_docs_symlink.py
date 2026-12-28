"""Regression tests for symlink rejection in kernel-dev validate-docs.py."""

import errno
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "devops"
    / "kernel-dev"
    / "scripts"
    / "validate-docs.py"
)


def load_validator():
    spec = importlib.util.spec_from_file_location("kernel_dev_validate_docs_symlink", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class KernelDevValidateDocsSymlinkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest("missing script: %s" % SCRIPT)
        cls.validator = load_validator()

    def write_valid_docs(self, docs: Path) -> None:
        for name, required in self.validator.REQUIRED.items():
            (docs / name).write_text("\n".join(required), encoding="utf-8")

    def symlink_or_skip(self, source: Path, target: Path) -> None:
        try:
            os.symlink(source, target)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("symlinks not available: %s" % exc)

    def test_symlinked_document_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            docs.mkdir()
            self.write_valid_docs(docs)
            external = root / "external.md"
            external.write_text(
                "\n".join(self.validator.REQUIRED["troubleshooting.md"]),
                encoding="utf-8",
            )
            (docs / "troubleshooting.md").unlink()
            self.symlink_or_skip(external, docs / "troubleshooting.md")
            errors = self.validator.validate(docs)
        self.assertIn("troubleshooting.md: symlink not allowed", errors)
        self.assertNotIn("troubleshooting.md: missing file", errors)

    def test_symlinked_docs_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            docs.mkdir()
            self.write_valid_docs(docs)
            link = root / "docs-link"
            self.symlink_or_skip(docs, link)
            errors = self.validator.validate(link)
        self.assertEqual(errors, ["docs directory: symlink not allowed"])

    def test_symlink_to_directory_named_document_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            docs.mkdir()
            self.write_valid_docs(docs)
            target = root / "target-dir"
            target.mkdir()
            (docs / "troubleshooting.md").unlink()
            self.symlink_or_skip(target, docs / "troubleshooting.md")
            errors = self.validator.validate(docs)
        self.assertIn("troubleshooting.md: symlink not allowed", errors)

    def test_directory_named_document_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            self.write_valid_docs(docs)
            (docs / "troubleshooting.md").unlink()
            (docs / "troubleshooting.md").mkdir()
            errors = self.validator.validate(docs)
        self.assertIn("troubleshooting.md: not a regular file", errors)

    def test_missing_docs_directory_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            errors = self.validator.validate(Path(tmp) / "missing")
        self.assertEqual(errors, ["docs directory: missing"])

    def test_docs_path_not_directory_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "docs"
            path.write_text("not a directory", encoding="utf-8")
            errors = self.validator.validate(path)
        self.assertEqual(errors, ["docs directory: not a directory"])

    def test_valid_docs_still_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            self.write_valid_docs(docs)
            errors = self.validator.validate(docs)
        self.assertEqual(errors, [])

    def test_lookup_rejects_unresolvable_directory_links_before_search(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for target in ("missing", "self"):
                with self.subTest(target=target):
                    link = root / ("link-" + target)
                    source = link if target == "self" else root / target
                    self.symlink_or_skip(source, link)
                    self.assertEqual(
                        self.validator.validate(link),
                        ["docs directory: symlink not allowed"],
                    )

    @unittest.skipUnless(os.name == "posix", "requires POSIX ELOOP")
    def test_lookup_reports_a_loop_above_the_docs_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first, second = root / "first", root / "second"
            self.symlink_or_skip(first, second)
            self.symlink_or_skip(second, first)
            for parent in (first, second):
                with self.subTest(parent=parent.name):
                    errors = self.validator.validate(parent / "docs")
                    self.assertEqual(
                        errors,
                        ["docs directory: cannot inspect: " + os.strerror(errno.ELOOP)],
                    )

    def test_lookup_distinguishes_document_links_from_missing_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            missing = docs / "troubleshooting.md"
            dangling = docs / "module-signing.md"
            loop = docs / "build-performance.md"
            for source, link in ((missing, dangling), (loop, loop)):
                self.symlink_or_skip(source, link)
            self.assertEqual(
                self.validator.validate(docs),
                [
                    "troubleshooting.md: missing file",
                    "module-signing.md: symlink not allowed",
                    "build-performance.md: symlink not allowed",
                ],
            )

    @unittest.skipUnless(os.name == "posix", "requires POSIX ELOOP")
    def test_lookup_distinguishes_a_loop_from_a_final_file_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            loop = Path(tmp) / "loop"
            self.symlink_or_skip(loop, loop)
            for name, patterns in self.validator.FORBIDDEN.items():
                with self.subTest(name=name):
                    errors = self.validator.check_document(loop, name, patterns)
                    self.assertEqual(
                        errors, [f"{name}: cannot inspect: " + os.strerror(errno.ELOOP)]
                    )
            self.assertEqual(
                self.validator.check_file(loop, (), ()), ["loop: symlink not allowed"]
            )


if __name__ == "__main__":
    unittest.main()
