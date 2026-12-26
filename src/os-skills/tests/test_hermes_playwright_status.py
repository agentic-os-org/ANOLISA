# SPDX-License-Identifier: Apache-2.0
"""Verify install_node_deps() only reports Playwright success when npx succeeds."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
PLAYWRIGHT_MIRROR = "https://npmmirror.com/mirrors/playwright"


def _write_executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _populate_isolated_bin(bindir: Path, tools: tuple[str, ...] = ("sh",)) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    for tool in tools:
        resolved = shutil.which(tool)
        if resolved and not (bindir / tool).exists():
            (bindir / tool).symlink_to(resolved)


@unittest.skipUnless(os.name == "posix" and Path("/bin/bash").is_file(), "POSIX bash required")
class HermesPlaywrightStatusTest(unittest.TestCase):
    def _run_install_node_deps(
        self, *, distro: str, npx_exit: int | None = 0, npm_exit: int = 0, has_node: str = "true",
        install_minimal: str = "false", create_package_json: bool = True, create_tui_package: bool = True,
    ) -> tuple[subprocess.CompletedProcess[str], list[str], dict[str, str], Path]:
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_node_deps() {")
        function = source[start : source.index("\n}", start) + 2]
        with tempfile.TemporaryDirectory(prefix="hermes-playwright-status-") as directory:
            root = Path(directory).resolve()
            bindir, project, npx_log = root / "bin", root / "hermes app", root / "npx.log"
            project.mkdir(parents=True, exist_ok=True)
            _populate_isolated_bin(bindir)
            if create_package_json:
                (project / "package.json").write_text("{}\n", encoding="utf-8")
            if create_tui_package:
                (project / "ui-tui").mkdir(parents=True, exist_ok=True)
                (project / "ui-tui" / "package.json").write_text("{}\n", encoding="utf-8")
            _write_executable(bindir / "npm", f"exit {npm_exit}\n")
            if npx_exit is not None:
                err = 'echo "playwright download error" >&2\n' if npx_exit != 0 else ""
                _write_executable(bindir / "npx", 'printf "CWD=%s|HOST=%s|ARGS=%s\\n" "$(pwd -P)" "${PLAYWRIGHT_DOWNLOAD_HOST:-}" "$*" >> "$NPX_LOG"\n' + err + f"exit {npx_exit}\n")
            harness = (
                'set -e\nlog_info() { printf "INFO: %s\\n" "$*"; }; log_warn() { printf "WARN: %s\\n" "$*"; }\n'
                f'log_success() {{ printf "SUCCESS: %s\\n" "$*"; }}\n{function}\ninstall_node_deps\n'
                'printf "STATE:LEAKED_PW=%s|MIRROR=%s\\n" "${playwright_ok:-unset}" "${PLAYWRIGHT_DOWNLOAD_HOST:-}"\n'
            )
            env = {
                "HOME": str(root), "PATH": str(bindir), "INSTALL_DIR": str(project), "INSTALL_MINIMAL": install_minimal,
                "DISTRO": distro, "HAS_NODE": has_node, "NPM_REGISTRY": "https://mirror.example.invalid/", "NPX_LOG": str(npx_log), "LC_ALL": "C",
            }
            result = subprocess.run(["/bin/bash", "-c", harness], cwd=root, env=env, capture_output=True, text=True, timeout=10, check=False)
            calls = npx_log.read_text(encoding="utf-8").splitlines() if npx_log.exists() else []
            state = dict(pair.split("=", 1) for line in result.stdout.splitlines() if line.startswith("STATE:") for pair in line[6:].split("|"))
            return result, calls, state, project

    def test_known_linux_distros_warn_and_suppress_success_when_npx_fails(self) -> None:
        cases = (
            ("ubuntu", "--yes playwright install --with-deps chromium", "Playwright browser installation failed — browser tools will not work."),
            ("debian", "--yes playwright install --with-deps chromium", "Playwright browser installation failed — browser tools will not work."),
            ("arch", "--yes playwright install chromium", "Playwright browser installation failed — browser tools will not work."),
            ("fedora", "--yes playwright install chromium", "Playwright browser installation failed — install dependencies above and retry."),
            ("opensuse", "--yes playwright install chromium", "Playwright browser installation failed — install dependencies above and retry."),
        )
        for distro, expected_args, expected_warn in cases:
            with self.subTest(distro=distro):
                result, calls, state, project = self._run_install_node_deps(distro=distro, npx_exit=1)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"WARN: {expected_warn}", result.stdout)
                self.assertNotIn("SUCCESS: Browser engine setup complete", result.stdout)
                self.assertIn("SUCCESS: TUI dependencies installed", result.stdout)
                self.assertEqual(result.stderr, "")
                self.assertEqual(calls, [f"CWD={project}|HOST={PLAYWRIGHT_MIRROR}|ARGS={expected_args}"])
                self.assertEqual(state.get("LEAKED_PW"), "unset")

    def test_known_linux_distros_warn_and_suppress_success_when_npx_is_missing(self) -> None:
        for distro in ("ubuntu", "debian", "arch", "fedora", "opensuse"):
            with self.subTest(distro=distro):
                result, calls, state, _ = self._run_install_node_deps(distro=distro, npx_exit=None)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("WARN: Playwright browser installation failed", result.stdout)
                self.assertNotIn("SUCCESS: Browser engine setup complete", result.stdout)
                self.assertEqual(calls, [])
                self.assertEqual(state.get("LEAKED_PW"), "unset")

    def test_fallback_branch_distros_warn_and_suppress_success_on_failure_or_missing_npx(self) -> None:
        expected_warn = "WARN: Playwright browser installation failed (run 'npx playwright install chromium' manually later)"
        for distro in ("macos", "alpine"):
            for mode, npx_exit in (("nonzero_exit", 1), ("missing_npx", None)):
                with self.subTest(distro=distro, mode=mode):
                    result, calls, state, project = self._run_install_node_deps(distro=distro, npx_exit=npx_exit)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn(expected_warn, result.stdout)
                    self.assertNotIn("SUCCESS: Browser engine setup complete", result.stdout)
                    self.assertEqual(state.get("LEAKED_PW"), "unset")
                    expected_calls = [] if npx_exit is None else [f"CWD={project}|HOST={PLAYWRIGHT_MIRROR}|ARGS=--yes playwright install chromium"]
                    self.assertEqual(calls, expected_calls)

    def test_succeeding_npx_reports_browser_engine_complete_across_distro_branches(self) -> None:
        cases = (
            ("ubuntu", "--yes playwright install --with-deps chromium"), ("arch", "--yes playwright install chromium"),
            ("fedora", "--yes playwright install chromium"), ("opensuse", "--yes playwright install chromium"),
            ("macos", "--yes playwright install chromium"), ("alpine", "--yes playwright install chromium"),
        )
        for distro, expected_args in cases:
            with self.subTest(distro=distro):
                result, calls, state, project = self._run_install_node_deps(distro=distro, npx_exit=0)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("SUCCESS: Browser engine setup complete", result.stdout)
                self.assertNotIn("WARN: Playwright browser installation failed", result.stdout)
                self.assertEqual(calls, [f"CWD={project}|HOST={PLAYWRIGHT_MIRROR}|ARGS={expected_args}"])
                self.assertEqual(state.get("LEAKED_PW"), "unset")

    def test_skip_controls_do_not_invoke_npx_or_report_browser_engine_complete(self) -> None:
        controls = (
            ("has_node_false", {"distro": "ubuntu", "has_node": "false"}), ("minimal_install", {"distro": "ubuntu", "install_minimal": "true"}),
            ("termux_distro", {"distro": "termux"}), ("missing_package_json", {"distro": "macos", "create_package_json": False}),
        )
        for label, kwargs in controls:
            with self.subTest(case=label):
                result, calls, _, _ = self._run_install_node_deps(npx_exit=0, **kwargs)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(calls, [])
                self.assertNotIn("SUCCESS: Browser engine setup complete", result.stdout)
                self.assertNotIn("WARN: Playwright browser installation failed", result.stdout)


if __name__ == "__main__":
    unittest.main()
