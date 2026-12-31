#!/usr/bin/env python3
"""Regression tests for pip launcher fallbacks, cargo uv discovery, and hash refresh in install-qwenpaw."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Dict, Optional, Tuple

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
class QwenPawUvPipFallbackTests(unittest.TestCase):
    def _run_dep_steps(
        self,
        *,
        stubs: Dict[str, str],
        existing_uv: Optional[str] = None,
        local_uv: Optional[str] = None,
        cargo_uv: Optional[str] = None,
        early_bin: bool = False,
        prelude: str = "",
        epilogue: str = "",
        extra_env: Optional[Dict[str, str]] = None,
    ) -> Tuple[subprocess.CompletedProcess, str]:
        lines = INSTALLER.read_text(encoding="utf-8").splitlines()
        first = next(i for i, line in enumerate(lines) if line.startswith('echo "[1/6]'))
        last = next(i for i, line in enumerate(lines) if line.startswith('echo "[3/6]'))
        steps = "\n".join(lines[first:last])
        script = "set -euo pipefail\n"
        if prelude:
            script += prelude + "\n"
        script += steps + "\n"
        if epilogue:
            script += epilogue + "\n"

        with tempfile.TemporaryDirectory(prefix="qwenpaw-uv-pip-fallback-") as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            bindir = root / "bin"
            bindir.mkdir()
            early_dir = root / "early-bin"
            if early_bin:
                early_dir.mkdir()
            fake_uv = root / "fixture-uv"
            fake_uv.write_text(WORKING_UV, encoding="utf-8")

            for tool in ("bash", "chmod", "mkdir", "grep", "cp", "sh"):
                resolved = shutil.which(tool)
                self.assertIsNotNone(resolved, f"required tool missing: {tool}")
                (bindir / tool).symlink_to(resolved)

            if existing_uv is not None:
                uv_bin = bindir / "uv"
                uv_bin.write_text(existing_uv, encoding="utf-8")
                uv_bin.chmod(0o755)

            if local_uv is not None:
                local = home / ".local/bin/uv"
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_text(local_uv, encoding="utf-8")
                local.chmod(0o755)

            if cargo_uv is not None:
                cargo = home / ".cargo/bin/uv"
                cargo.parent.mkdir(parents=True, exist_ok=True)
                cargo.write_text(cargo_uv, encoding="utf-8")
                cargo.chmod(0o755)

            for name, body in stubs.items():
                stub = bindir / name
                stub.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8")
                stub.chmod(0o755)

            # Place companion binaries in ~/.local/bin and ~/.cargo/bin so tests can
            # assert neither directory is exported onto PATH during pip or reuse paths.
            for rel, companion_name in (
                (".local/bin", "fixture-local-companion"),
                (".cargo/bin", "fixture-cargo-companion"),
            ):
                comp_dir = home / rel
                comp_dir.mkdir(parents=True, exist_ok=True)
                comp = comp_dir / companion_name
                comp.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
                comp.chmod(0o755)

            trace = root / "trace"
            path_value = f"{early_dir}:{bindir}" if early_bin else str(bindir)
            env = {
                "HOME": str(home),
                "PATH": path_value,
                "UV_FIXTURE": str(fake_uv),
                "EARLY_BIN": str(early_dir),
                "TRACE": str(trace),
            }
            if extra_env:
                env.update(extra_env)

            result = subprocess.run(
                ["/bin/bash", "-c", script],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            return result, trace.read_text(encoding="utf-8") if trace.exists() else ""

    def test_pip3_only_host_installs_uv_from_aliyun_mirror_without_curl(self) -> None:
        result, trace = self._run_dep_steps(
            stubs={
                "pip3": r'''
                    [[ "$*" == "install uv -i https://mirrors.aliyun.com/pypi/simple/ -q" ]] || exit 91
                    echo "pip3 installed uv" >> "$TRACE"
                    mkdir -p "$HOME/.local/bin"
                    cp "$UV_FIXTURE" "$HOME/.local/bin/uv"
                    chmod +x "$HOME/.local/bin/uv"
                ''',
                "curl": 'echo "unexpected curl" >> "$TRACE"; exit 92',
            },
            epilogue='if command -v fixture-local-companion >/dev/null; then exit 95; fi',
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertIn("pip3 installed uv", trace)
        self.assertIn("uv installed qwenpaw", trace)
        self.assertNotIn("unexpected curl", trace)
        self.assertIn("pip3", result.stdout)

    def test_python3_m_pip_only_host_installs_uv_from_aliyun_mirror_without_curl(self) -> None:
        result, trace = self._run_dep_steps(
            stubs={
                "python3": r'''
                    [[ "$*" == "-m pip install uv -i https://mirrors.aliyun.com/pypi/simple/ -q" ]] || exit 91
                    echo "python3 -m pip installed uv" >> "$TRACE"
                    mkdir -p "$HOME/.local/bin"
                    cp "$UV_FIXTURE" "$HOME/.local/bin/uv"
                    chmod +x "$HOME/.local/bin/uv"
                ''',
                "curl": 'echo "unexpected curl" >> "$TRACE"; exit 92',
            },
            epilogue='if command -v fixture-local-companion >/dev/null; then exit 95; fi',
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertIn("python3 -m pip installed uv", trace)
        self.assertIn("uv installed qwenpaw", trace)
        self.assertNotIn("unexpected curl", trace)
        self.assertIn("python3 -m pip", result.stdout)

    def test_broken_pip_falls_back_to_pip3_without_curl(self) -> None:
        result, trace = self._run_dep_steps(
            stubs={
                "pip": 'echo "pip failed" >> "$TRACE"; exit 1',
                "pip3": r'''
                    [[ "$*" == "install uv -i https://mirrors.aliyun.com/pypi/simple/ -q" ]] || exit 91
                    echo "pip3 installed uv" >> "$TRACE"
                    mkdir -p "$HOME/.local/bin"
                    cp "$UV_FIXTURE" "$HOME/.local/bin/uv"
                    chmod +x "$HOME/.local/bin/uv"
                ''',
                "python3": 'echo "unexpected python3" >> "$TRACE"; exit 96',
                "curl": 'echo "unexpected curl" >> "$TRACE"; exit 92',
            },
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertIn("pip failed", trace)
        self.assertIn("pip3 installed uv", trace)
        self.assertIn("uv installed qwenpaw", trace)
        self.assertNotIn("unexpected python3", trace)
        self.assertNotIn("unexpected curl", trace)

    def test_pip_exiting_zero_without_usable_uv_falls_back_to_pip3(self) -> None:
        result, trace = self._run_dep_steps(
            stubs={
                "pip": 'echo "pip no-op" >> "$TRACE"; exit 0',
                "pip3": r'''
                    [[ "$*" == "install uv -i https://mirrors.aliyun.com/pypi/simple/ -q" ]] || exit 91
                    echo "pip3 installed uv" >> "$TRACE"
                    mkdir -p "$HOME/.local/bin"
                    cp "$UV_FIXTURE" "$HOME/.local/bin/uv"
                    chmod +x "$HOME/.local/bin/uv"
                ''',
                "curl": 'echo "unexpected curl" >> "$TRACE"; exit 92',
            },
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertIn("pip no-op", trace)
        self.assertIn("pip3 installed uv", trace)
        self.assertIn("uv installed qwenpaw", trace)
        self.assertNotIn("unexpected curl", trace)

    def test_broken_pip_and_pip3_fall_back_to_python3_m_pip(self) -> None:
        result, trace = self._run_dep_steps(
            stubs={
                "pip": 'echo "pip failed" >> "$TRACE"; exit 1',
                "pip3": 'echo "pip3 failed" >> "$TRACE"; exit 1',
                "python3": r'''
                    [[ "$*" == "-m pip install uv -i https://mirrors.aliyun.com/pypi/simple/ -q" ]] || exit 91
                    echo "python3 -m pip installed uv" >> "$TRACE"
                    mkdir -p "$HOME/.local/bin"
                    cp "$UV_FIXTURE" "$HOME/.local/bin/uv"
                    chmod +x "$HOME/.local/bin/uv"
                ''',
                "curl": 'echo "unexpected curl" >> "$TRACE"; exit 92',
            },
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertIn("pip failed", trace)
        self.assertIn("pip3 failed", trace)
        self.assertIn("python3 -m pip installed uv", trace)
        self.assertIn("uv installed qwenpaw", trace)
        self.assertNotIn("unexpected curl", trace)

    def test_existing_cargo_bin_uv_is_reused_without_downloads(self) -> None:
        cargo_uv = WORKING_UV.replace("uv installed", "cargo uv installed")
        for path_uv, local_uv, label in (
            (None, None, "cargo_only"),
            (BROKEN_UV, BROKEN_UV, "broken_path_and_local"),
        ):
            with self.subTest(case=label):
                result, trace = self._run_dep_steps(
                    existing_uv=path_uv,
                    local_uv=local_uv,
                    cargo_uv=cargo_uv,
                    stubs={
                        "pip": 'echo "unexpected pip" >> "$TRACE"; exit 92',
                        "pip3": 'echo "unexpected pip3" >> "$TRACE"; exit 92',
                        "python3": 'echo "unexpected python3" >> "$TRACE"; exit 92',
                        "curl": 'echo "unexpected curl" >> "$TRACE"; exit 92',
                    },
                    epilogue='if command -v fixture-cargo-companion >/dev/null; then exit 95; fi',
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
                self.assertEqual(trace, "cargo uv installed qwenpaw\n")

    def test_curl_fallback_discovers_uv_installed_in_cargo_bin(self) -> None:
        result, trace = self._run_dep_steps(
            stubs={
                "pip": 'echo "pip failed" >> "$TRACE"; exit 1',
                "curl": r'''
                    [[ "$*" == "-LsSf https://astral.sh/uv/install.sh" ]] || exit 93
                    echo "official script installed cargo uv" >> "$TRACE"
                    echo 'mkdir -p "$HOME/.cargo/bin"'
                    echo 'cp "$UV_FIXTURE" "$HOME/.cargo/bin/uv"'
                    echo 'chmod +x "$HOME/.cargo/bin/uv"'
                ''',
            },
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertIn("official script installed cargo uv", trace)
        self.assertIn("uv installed qwenpaw", trace)

    def test_hash_refresh_discovers_newly_installed_uv_shadowing_stale_path_hash(self) -> None:
        result, trace = self._run_dep_steps(
            existing_uv=BROKEN_UV,
            early_bin=True,
            prelude="uv --version >/dev/null 2>&1 || true",
            stubs={
                "pip": r'''
                    [[ "$*" == "install uv -i https://mirrors.aliyun.com/pypi/simple/ -q" ]] || exit 91
                    echo "pip installed uv into early PATH" >> "$TRACE"
                    cp "$UV_FIXTURE" "$EARLY_BIN/uv"
                    chmod +x "$EARLY_BIN/uv"
                ''',
                "curl": 'echo "unexpected curl" >> "$TRACE"; exit 92',
            },
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace)
        self.assertIn("pip installed uv into early PATH", trace)
        self.assertIn("uv installed qwenpaw", trace)
        self.assertNotIn("unexpected curl", trace)


if __name__ == "__main__":
    unittest.main(verbosity=2)
