#!/usr/bin/env python3
"""Regression tests for uv usability probing and fallback in install-qwenpaw setup.sh."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = (
    Path(__file__).resolve().parents[1] / "ai/install-qwenpaw/scripts/setup.sh"
)

WORKING_UV = r'''#!/bin/bash
case "$*" in
    --version) echo "uv 0.5.0 fixture" ;;
    "pip install qwenpaw "*)
        mkdir -p "$HOME/.qwenpaw/bin"
        printf '#!/bin/bash\necho qwenpaw fixture version\n' > "$HOME/.qwenpaw/bin/qwenpaw"
        chmod +x "$HOME/.qwenpaw/bin/qwenpaw"
        echo "uv installed qwenpaw" >> "$TRACE"
        ;;
    *) exit 94 ;;
esac
'''

BROKEN_UV = "#!/bin/bash\nexit 127\n"


@unittest.skipUnless(os.name == "posix" and Path("/bin/bash").is_file(), "bash required")
class QwenPawUvProbeTests(unittest.TestCase):
    def _run_dep_steps(
        self,
        *,
        existing_uv: str | None,
        pip_script: str,
        curl_script: str,
        local_uv: str | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], str]:
        lines = INSTALLER.read_text(encoding="utf-8").splitlines()
        first = next(i for i, line in enumerate(lines) if line.startswith('echo "[1/6]'))
        last = next(i for i, line in enumerate(lines) if line.startswith('echo "[3/6]'))
        steps = "\n".join(lines[first:last])

        with tempfile.TemporaryDirectory(prefix="qwenpaw-uv-probe-") as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            bindir = root / "bin"
            bindir.mkdir()
            fake_uv = root / "fixture-uv"
            fake_uv.write_text(WORKING_UV, encoding="utf-8")
            for tool in ("bash", "chmod", "mkdir", "grep", "cp", "sh"):
                (bindir / tool).symlink_to(shutil.which(tool))

            if existing_uv is not None:
                uv_bin = bindir / "uv"
                uv_bin.write_text(existing_uv, encoding="utf-8")
                uv_bin.chmod(0o755)

            if local_uv is not None:
                local = home / ".local/bin/uv"
                local.parent.mkdir(parents=True)
                local.write_text(local_uv, encoding="utf-8")
                local.chmod(0o755)

            for name, body in (("pip", pip_script), ("curl", curl_script)):
                stub = bindir / name
                stub.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8")
                stub.chmod(0o755)

            trace = root / "trace"
            result = subprocess.run(
                ["/bin/bash", "-c", "set -euo pipefail\n" + steps],
                cwd=root,
                env={
                    "HOME": str(home),
                    "PATH": str(bindir),
                    "UV_FIXTURE": str(fake_uv),
                    "TRACE": str(trace),
                },
                capture_output=True,
                text=True,
                timeout=10,
            )
            return result, trace.read_text(encoding="utf-8") if trace.exists() else ""

    def test_existing_uv_is_used_before_downloads(self) -> None:
        local = WORKING_UV.replace("uv installed", "local uv installed")
        for path_uv, expected in (
            (None, "local uv"),
            (BROKEN_UV, "local uv"),
            (WORKING_UV, "uv"),
        ):
            with self.subTest(expected=expected, path_present=path_uv is not None):
                result, trace = self._run_dep_steps(
                    existing_uv=path_uv,
                    local_uv=local,
                    pip_script='echo pip >> "$TRACE"; exit 1',
                    curl_script='echo curl >> "$TRACE"; exit 1',
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
                self.assertEqual(trace, f"{expected} installed qwenpaw\n")

    def test_broken_uv_on_path_falls_back_to_pip_install(self) -> None:
        result, trace = self._run_dep_steps(
            existing_uv=BROKEN_UV,
            local_uv=BROKEN_UV,
            pip_script=r'''
                echo "pip fallback invoked" >> "$TRACE"
                mkdir -p "$HOME/.local/bin"
                cp "$UV_FIXTURE" "$HOME/.local/bin/uv"
                chmod +x "$HOME/.local/bin/uv"
            ''',
            curl_script='echo "unexpected curl" >> "$TRACE"; exit 92',
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertIn("pip fallback invoked", trace)
        self.assertIn("uv installed qwenpaw", trace)
        self.assertNotIn("unexpected curl", trace)

    def test_broken_uv_on_path_falls_back_to_official_script_when_pip_fails(self) -> None:
        result, trace = self._run_dep_steps(
            existing_uv=BROKEN_UV,
            pip_script='echo "pip attempted" >> "$TRACE"; exit 1',
            curl_script=r'''
                echo "official script invoked" >> "$TRACE"
                echo 'mkdir -p "$HOME/.local/bin"'
                echo 'cp "$UV_FIXTURE" "$HOME/.local/bin/uv"'
                echo 'chmod +x "$HOME/.local/bin/uv"'
            ''',
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertIn("pip attempted", trace)
        self.assertIn("official script invoked", trace)
        self.assertIn("uv installed qwenpaw", trace)

    def test_pip_succeeds_without_usable_uv_falls_back_to_official_script(self) -> None:
        result, trace = self._run_dep_steps(
            existing_uv=None,
            pip_script='echo "pip exited 0 without usable uv" >> "$TRACE"; exit 0',
            curl_script=r'''
                echo "official script fallback invoked" >> "$TRACE"
                echo 'mkdir -p "$HOME/.local/bin"'
                echo 'cp "$UV_FIXTURE" "$HOME/.local/bin/uv"'
                echo 'chmod +x "$HOME/.local/bin/uv"'
            ''',
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertIn("pip exited 0 without usable uv", trace)
        self.assertIn("official script fallback invoked", trace)
        self.assertIn("uv installed qwenpaw", trace)

    def test_unusable_uv_after_official_script_reports_actionable_error(self) -> None:
        result, trace = self._run_dep_steps(
            existing_uv=None,
            pip_script="exit 1",
            curl_script='echo "true"',
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("uv", (result.stdout + result.stderr).lower())
        self.assertTrue(result.stderr.strip(), "expected error diagnostic on stderr")


if __name__ == "__main__":
    unittest.main(verbosity=2)
