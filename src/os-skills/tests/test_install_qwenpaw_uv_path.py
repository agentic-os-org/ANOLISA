"""Run QwenPaw's installer dependency steps under an isolated tool stub."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = (
    Path(__file__).resolve().parents[1] / "ai/install-qwenpaw/scripts/setup.sh"
)
UV = r'''#!/bin/bash
case "$*" in
    --version) echo "uv fixture version" ;;
    "pip install qwenpaw "*)
        if [[ "$MODE" != missing-launcher ]]; then
            mkdir -p "$HOME/.qwenpaw/bin"
            printf '#!/bin/bash\necho qwenpaw fixture version\n' > "$HOME/.qwenpaw/bin/qwenpaw"
            chmod +x "$HOME/.qwenpaw/bin/qwenpaw"
        fi
        echo "uv args: $*" >> "$TRACE"
        echo "uv installed qwenpaw" >> "$TRACE"
        ;;
    *) exit 94 ;;
esac
'''


@unittest.skipUnless(os.name == "posix" and Path("/bin/bash").is_file(), "bash required")
class QwenPawUvPathTests(unittest.TestCase):
    def run_steps(self, mode, virtual_env=None, launcher=None):
        lines = INSTALLER.read_text(encoding="utf-8").splitlines()
        first = next(i for i, line in enumerate(lines) if line.startswith('echo "[1/6]'))
        last = next(i for i, line in enumerate(lines) if line.startswith('echo "[3/6]'))
        # Execute the original dependency commands only; skip argument/credential
        # parsing, service startup, and real config. All tools are stubbed.
        steps = "\n".join(lines[first:last])
        with tempfile.TemporaryDirectory(prefix="qwenpaw-uv-") as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            bindir = root / "bin"
            bindir.mkdir()
            fake_uv = root / "fixture-uv"
            fake_uv.write_text(UV, encoding="utf-8")
            for tool in ("bash", "chmod", "mkdir", "grep", "cp", "sh"):
                (bindir / tool).symlink_to(shutil.which(tool))
            for name, stub in {
                "pip": r'''
                    [[ "$1" == install && "$2" == uv ]] || exit 91
                    if [[ "$MODE" == fallback ]]; then exit 1; fi
                    echo "installed uv with pip" >> "$TRACE"
                    mkdir -p "$INSTALL_BIN"
                    cp "$UV_FIXTURE" "$INSTALL_BIN/uv"
                    chmod +x "$INSTALL_BIN/uv"
                ''',
                "curl": r'''
                    if [[ "$MODE" != fallback ]]; then
                        echo "unexpected fallback" >> "$TRACE"; exit 92
                    fi
                    [[ "$*" == "-LsSf https://astral.sh/uv/install.sh" ]] || exit 93
                    echo "official uv fallback exercised" >> "$TRACE"
                    echo 'mkdir -p "$HOME/.local/bin"'
                    echo 'cp "$UV_FIXTURE" "$HOME/.local/bin/uv"'
                    echo 'chmod +x "$HOME/.local/bin/uv"'
                ''',
            }.items():
                path = bindir / name
                path.write_text("#!/bin/bash\n" + stub + "\n", encoding="utf-8")
                path.chmod(0o755)
            if mode in ("existing", "missing-launcher"):
                shutil.copyfile(fake_uv, bindir / "uv")
                (bindir / "uv").chmod(0o755)
            if launcher is not None:
                path = bindir / "qwenpaw"
                path.write_text("#!/bin/bash\n" + launcher + "\n", encoding="utf-8")
                path.chmod(0o755)
            user_bin = home / ".local/bin"
            if mode == "user":
                user_bin.mkdir(parents=True)
                companion = user_bin / "fixture-companion"
                companion.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
                companion.chmod(0o755)
                steps += '\nif command -v fixture-companion >/dev/null; then exit 95; fi\n'
            trace = root / "trace"
            result = subprocess.run(
                ["/bin/bash", "-c", "set -euo pipefail\n" + steps],
                cwd=root,
                env={
                    "HOME": str(home),
                    "PATH": str(bindir),
                    "INSTALL_BIN": str(home / ".local/bin" if mode == "user" else bindir),
                    "UV_FIXTURE": str(fake_uv),
                    "MODE": mode,
                    "TRACE": str(trace),
                    **({"VIRTUAL_ENV": virtual_env} if virtual_env else {}),
                },
                capture_output=True,
                text=True,
                timeout=10,
            )
            return result, trace.read_text(encoding="utf-8") if trace.exists() else ""

    def test_pip_user_install_is_visible_to_next_step(self):
        result, trace = self.run_steps("user")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertIn("installed uv with pip", trace)
        self.assertIn("uv installed qwenpaw", trace)
        self.assertNotIn("unexpected fallback", trace)

    def test_official_uv_fallback_still_works(self):
        result, trace = self.run_steps("fallback")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertIn("official uv fallback exercised", trace)
        self.assertIn("uv installed qwenpaw", trace)

    def test_existing_uv_and_new_uv_already_on_path(self):
        for mode in ("existing", "path"):
            with self.subTest(mode=mode):
                result, trace = self.run_steps(mode)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
                self.assertIn("uv installed qwenpaw", trace)
                self.assertIn("--system", trace)
                self.assertNotIn("unexpected fallback", trace)

    def test_active_virtual_env_omits_system_flag(self):
        result, trace = self.run_steps("existing", virtual_env="/tmp/fake-venv")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertIn("uv installed qwenpaw", trace)
        self.assertNotIn("--system", trace)

    def test_broken_qwenpaw_launcher_is_replaced_with_working_install(self):
        result, trace = self.run_steps("existing", launcher="exit 127")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertIn("uv installed qwenpaw", trace)
        self.assertIn("qwenpaw fixture version", result.stdout)

    def test_working_qwenpaw_launcher_skips_install(self):
        result, trace = self.run_steps("existing", launcher="echo qwenpaw existing version")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertNotIn("uv installed qwenpaw", trace)
        self.assertIn("qwenpaw existing version", result.stdout)

    def test_successful_install_exit_without_launcher_stops_before_configuration(self):
        result, trace = self.run_steps("missing-launcher")
        self.assertIn("uv installed qwenpaw", trace)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("qwenpaw --version", result.stderr)


if __name__ == "__main__":
    unittest.main()
