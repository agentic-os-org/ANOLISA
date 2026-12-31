# SPDX-License-Identifier: Apache-2.0
"""Verify the Hermes skill sync interpreter and copy fallback."""

import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesSkillsSyncPythonTest(unittest.TestCase):
    def _run_copy_config_templates(self, *options: str) -> str:
        source = SCRIPT.read_text(encoding="utf-8")
        script = source[: source.index("# Helper functions")]
        for name in ("_replace_env_file", "copy_config_templates"):
            start = source.index(f"{name}() {{")
            script += source[start : source.index("\n}", start) + 2] + "\n"
        script += r"""
log_info() { :; }
log_success() { :; }
log_warn() { :; }
log_error() { echo "$1" >&2; }
PYTHON_PATH="$HOME/managed runtime/python3"
copy_config_templates
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            install_dir = root / "install"
            (install_dir / "tools").mkdir(parents=True)
            (install_dir / "tools" / "skills_sync.py").write_text(
                "# stub sync script\n", encoding="utf-8"
            )
            marker_file = root / "sync_marker.txt"

            for rel_path, label in (
                ("managed runtime/python3", "managed"),
                ("install/venv/bin/python", "venv"),
            ):
                interp = root / rel_path
                interp.parent.mkdir(parents=True, exist_ok=True)
                interp.write_text(
                    "#!/bin/sh\n"
                    f'if [ "$1" = "{install_dir}/tools/skills_sync.py" ]; then\n'
                    f'  printf "%s" "{label}" > "{marker_file}"\n'
                    "  exit 0\n"
                    "fi\n"
                    'exec /usr/bin/env python3 "$@"\n',
                    encoding="utf-8",
                )
                interp.chmod(0o755)

            result = subprocess.run(
                ["/bin/bash", "-c", script, "install.sh", *options],
                cwd=root,
                env={
                    "HOME": directory,
                    "HERMES_HOME": str(root / "hermes-home"),
                    "HERMES_INSTALL_DIR": str(install_dir),
                    "PATH": "/usr/local/bin:/usr/bin:/bin",
                },
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(marker_file.exists(), "skills_sync.py was not invoked")
            return marker_file.read_text(encoding="utf-8")

    def test_no_venv_uses_resolved_python_path(self):
        self.assertEqual(self._run_copy_config_templates("--no-venv"), "managed")

    def test_venv_mode_uses_venv_python(self):
        self.assertEqual(self._run_copy_config_templates(), "venv")

    def test_hermes_home_option_exports_resolved_path_to_skills_sync(self):
        source = SCRIPT.read_text(encoding="utf-8")
        script = source[: source.index("# Helper functions")]
        for name in ("_replace_env_file", "copy_config_templates"):
            start = source.index(f"{name}() {{")
            script += source[start : source.index("\n}", start) + 2] + "\n"
        script += (
            'log_info() { :; }; log_success() { :; }; log_warn() { :; }; log_error() { echo "$1" >&2; }\n'
            'PYTHON_PATH="$HOME/managed runtime/python3"\ncd "$INSTALL_DIR"\ncopy_config_templates\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            install_dir = root / "checkout dir"
            (install_dir / "tools").mkdir(parents=True)
            (install_dir / "tools" / "skills_sync.py").write_text("# stub sync script\n", encoding="utf-8")
            marker = root / "exported_home.txt"
            for rel_path, label in (("managed runtime/python3", "managed"), ("checkout dir/venv/bin/python", "venv")):
                interp = root / rel_path
                interp.parent.mkdir(parents=True, exist_ok=True)
                interp.write_text(
                    f'#!/bin/sh\nif [ "$1" = "{install_dir}/tools/skills_sync.py" ]; then\n'
                    f'  printf "%s|%s" "{label}" "${{HERMES_HOME:-UNSET}}" > "{marker}"\n  exit 0\nfi\n'
                    'exec /usr/bin/env python3 "$@"\n',
                    encoding="utf-8",
                )
                interp.chmod(0o755)
            for label, mode_args in (("venv", []), ("managed", ["--no-venv"])):
                with self.subTest(mode=label):
                    marker.unlink(missing_ok=True)
                    result = subprocess.run(
                        ["/bin/bash", "-c", script, "install.sh", "--dir", str(install_dir), "--hermes-home", "relative data dir", *mode_args],
                        cwd=root, env={"HOME": str(root), "PATH": "/usr/local/bin:/usr/bin:/bin"},
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    observed_label, observed_home = marker.read_text(encoding="utf-8").split("|", 1)
                    self.assertEqual(observed_label, label)
                    self.assertEqual(Path(observed_home).resolve(), root / "relative data dir")


class HermesSkillsFallbackTest(unittest.TestCase):
    def _copy(self, root: Path, *, before_sync: str = "") -> str:
        install_dir = root / "checkout"
        (install_dir / "tools").mkdir(exist_ok=True)
        (install_dir / "tools" / "skills_sync.py").write_text(
            "raise SystemExit(1)\n", encoding="utf-8"
        )
        source = SCRIPT.read_text(encoding="utf-8")
        script = source[: source.index("\nmain() {")]
        script += f"\n{before_sync}\n"
        script += '\nPYTHON_PATH="$(command -v python3)"\ncopy_config_templates\n'
        result = subprocess.run(
            ["/bin/bash", "-s", "--", "--no-venv"],
            input=script,
            cwd=root,
            env={
                "HOME": str(root),
                "HERMES_HOME": str(root / "data dir"),
                "HERMES_INSTALL_DIR": str(install_dir),
                "PATH": "/usr/local/bin:/usr/bin:/bin",
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout + result.stderr

    def test_sync_failure_preserves_personal_skills(self):
        for category in (
            "notes.bundled_manifest.old",
            "abundled_manifest",
            ".bundled_manifest.bak",
            "\n",
            "personal",
        ):
            with self.subTest(category=category), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                bundled = root / "checkout/skills" / category
                installed = root / "data dir/skills" / category
                for path, text in ((bundled, "default"), (installed, "user edit")):
                    path.mkdir(parents=True)
                    (path / "SKILL.md").write_text(text, encoding="utf-8")
                log = self._copy(root)
                self.assertEqual((installed / "SKILL.md").read_text(encoding="utf-8"), "user edit")
                self.assertNotIn("Skills copied", log)

    def test_empty_or_manifest_only_directory_still_gets_skills(self):
        for marker in (False, True):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                bundled = root / "checkout/skills/example"
                bundled.mkdir(parents=True)
                (bundled / "SKILL.md").write_text("default", encoding="utf-8")
                skills = root / "data dir/skills"
                skills.mkdir(parents=True)
                manifest = skills / ".bundled_manifest"
                if marker:
                    manifest.write_bytes(b"{}")
                self.assertIn("Skills copied", self._copy(root))
                self.assertEqual((skills / "example/SKILL.md").read_bytes(), b"default")
                if marker:
                    self.assertEqual(manifest.read_bytes(), b"{}")

    def test_failed_copy_can_retry_without_removing_personal_files(self):
        for marker in (False, True):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "checkout/skills"
                small = source / "alpha/SKILL.md"
                large = source / "zeta/SKILL.md"
                for path in (small, large):
                    path.parent.mkdir(parents=True)
                small.write_bytes(b"first")
                large.write_bytes(b"x" * 32768)

                skills = root / "data dir/skills"
                skills.mkdir(parents=True)
                manifest = skills / ".bundled_manifest"
                if marker:
                    manifest.write_bytes(b"{}")

                # A staged read-only category still needs cleanup if a later file fails.
                small.parent.chmod(0o555)
                try:
                    log = self._copy(root, before_sync="ulimit -c 0\nulimit -f 8")
                finally:
                    small.parent.chmod(0o755)
                self.assertIn("Could not copy bundled skills", log)
                self.assertNotIn("Skills copied", log)
                self.assertEqual(list(skills.iterdir()), [manifest] if marker else [])

                self.assertIn("Skills copied", self._copy(root))
                for path in (small, large):
                    installed = skills / path.relative_to(source)
                    self.assertEqual(installed.read_bytes(), path.read_bytes())
                if marker:
                    self.assertEqual(manifest.read_bytes(), b"{}")

    def test_personal_entry_added_during_copy_prevents_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "checkout/skills/example"
            source.mkdir(parents=True)
            (source / "SKILL.md").write_bytes(b"default")
            before_sync = r"""
cp() {
    command cp "$@" || return 1
    printf 'mine' > "$HERMES_HOME/skills/notes"
}
"""
            log = self._copy(root, before_sync=before_sync)
            skills = root / "data dir/skills"
            self.assertEqual(list(skills.iterdir()), [skills / "notes"])
            self.assertEqual((skills / "notes").read_bytes(), b"mine")
            self.assertNotIn("Skills copied", log)

    def test_failed_copy_does_not_report_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "checkout/skills").mkdir(parents=True)
            log = self._copy(root)
            self.assertNotIn("Skills copied", log)
            self.assertIn("Could not copy bundled skills", log)


if __name__ == "__main__":
    unittest.main()
