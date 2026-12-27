# SPDX-License-Identifier: Apache-2.0
"""Verify copy_config_templates uses the active Python interpreter for skills_sync."""

import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesSkillsSyncPythonTest(unittest.TestCase):
    def _run_copy_config_templates(self, *options: str) -> str:
        source = SCRIPT.read_text(encoding="utf-8")
        script = source[: source.index("# Helper functions")]
        for name in ("_select_python", "_replace_env_file", "copy_config_templates"):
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
        for name in ("_select_python", "_replace_env_file", "copy_config_templates"):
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


if __name__ == "__main__":
    unittest.main()
