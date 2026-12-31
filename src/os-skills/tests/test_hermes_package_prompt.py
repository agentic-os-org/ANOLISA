# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Regression tests for the install-hermes optional-package sudo prompt."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-hermes"
    / "scripts"
    / "install.sh"
)

# Tools install_system_packages needs; rg, ffmpeg and cargo stay absent.
_TOOLS = ("id", "head", "awk", "cat", "printf")


def _prompts(root: Path, need_ripgrep: bool, need_ffmpeg: bool) -> list[str]:
    body = SCRIPT.read_text(encoding="utf-8").rstrip()
    assert body.endswith("main"), "install.sh must end in a bare main invocation"
    body = body[: -len("main")]

    bindir = root / "bin"
    bindir.mkdir()
    for tool in _TOOLS:
        found = shutil.which(tool)
        if found:
            (bindir / tool).symlink_to(found)
    # Present-but-unwanted tools are fake executables, so the check skips them.
    for tool, wanted, banner in (
        ("rg", need_ripgrep, "ripgrep 14.1.0"),
        ("ffmpeg", need_ffmpeg, "ffmpeg version 6.1.1"),
    ):
        if not wanted:
            fake = bindir / tool
            fake.write_text(f"#!/bin/sh\necho '{banner}'\n", encoding="utf-8")
            fake.chmod(0o755)

    harness = root / "run_install_system_packages.sh"
    harness.write_text(
        body + "\nOS=linux\nDISTRO=debian\nIS_INTERACTIVE=true\n"
        # A non-root user whose sudo needs a password.
        + 'id() { if [ "$1" = -u ]; then echo 1000; else command id "$@"; fi; }\n'
        + "sudo() { return 1; }\n"
        + "prompt_yes_no() { printf 'PROMPT:%s\\n' \"$1\"; return 1; }\n"
        + "show_manual_install_hint() { :; }\n"
        + f'PATH="{bindir}"\n'
        + "install_system_packages\n",
        encoding="utf-8",
    )
    bash = shutil.which("bash")
    assert bash is not None
    res = subprocess.run(
        [bash, str(harness)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    return [
        line[len("PROMPT:") :]
        for line in res.stdout.splitlines()
        if line.startswith("PROMPT:")
    ]


@unittest.skipUnless(os.name == "posix", "POSIX bash is required")
class TestHermesPackagePrompt(unittest.TestCase):
    def test_two_packages_are_joined_with_and(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prompts = _prompts(Path(tmp), need_ripgrep=True, need_ffmpeg=True)
        both = "ripgrep for faster file search and ffmpeg for TTS voice messages"
        self.assertEqual(prompts, [f"Install {both}? (requires sudo)"])

    def test_single_package_has_no_separator(self) -> None:
        for need_ripgrep, expected in (
            (True, "ripgrep for faster file search"),
            (False, "ffmpeg for TTS voice messages"),
        ):
            with self.subTest(expected=expected):
                with tempfile.TemporaryDirectory() as tmp:
                    prompts = _prompts(
                        Path(tmp),
                        need_ripgrep=need_ripgrep,
                        need_ffmpeg=not need_ripgrep,
                    )
                self.assertEqual(prompts, [f"Install {expected}? (requires sudo)"])

    def test_non_interactive_without_usable_tty_skips_tty_sudo(self) -> None:
        """When /dev/tty exists on disk but has no controlling terminal, skip /dev/tty sudo."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = SCRIPT.read_text(encoding="utf-8").rstrip()
            self.assertTrue(body.endswith("main"))
            body = body[: -len("main")]

            bindir = root / "bin"
            bindir.mkdir()
            for tool in _TOOLS:
                found = shutil.which(tool)
                if found:
                    (bindir / tool).symlink_to(found)

            sudo_calls = root / "sudo_calls.log"
            harness = root / "run_no_tty.sh"
            harness.write_text(
                body
                + "\nOS=linux\nDISTRO=debian\nIS_INTERACTIVE=false\n"
                + 'id() { if [ "$1" = -u ]; then echo 1000; else command id "$@"; fi; }\n'
                + f'sudo() {{ if [ "$1" = "-n" ]; then return 1; fi; printf "SUDO:%s\\n" "$*" >> "{sudo_calls}"; return 0; }}\n'
                + "show_manual_install_hint() { :; }\n"
                + f'PATH="{bindir}"\n'
                + "install_system_packages\n",
                encoding="utf-8",
            )
            bash = shutil.which("bash")
            self.assertIsNotNone(bash)
            res = subprocess.run(
                [bash, str(harness)],
                check=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                start_new_session=True,
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertFalse(
                sudo_calls.exists(),
                "sudo should not be invoked with < /dev/tty when no controlling terminal is available",
            )
            self.assertNotIn("/dev/tty", res.stderr)
            self.assertIn(
                "Non-interactive mode and no terminal available",
                res.stdout + res.stderr,
            )

    def test_broken_or_blank_shims_still_prompt_for_unusable_packages(self) -> None:
        cases = (
            ("broken_rg", "echo 'rg broken' >&2\nexit 127\n", "echo 'ffmpeg version 6.1.1'\n", "ripgrep for faster file search"),
            ("blank_ffmpeg", "echo 'ripgrep 14.1.0'\n", 'printf "  \\r\\n"\n', "ffmpeg for TTS voice messages"),
            ("both_unusable", "exit 127\n", "exit 127\n", "ripgrep for faster file search and ffmpeg for TTS voice messages"),
        )
        body = SCRIPT.read_text(encoding="utf-8").rstrip()[: -len("main")]
        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        for label, rg_body, ff_body, expected_desc in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root, bindir = Path(tmp), Path(tmp) / "bin"
                bindir.mkdir()
                for tool in _TOOLS:
                    if found := shutil.which(tool):
                        (bindir / tool).symlink_to(found)
                for tool, script_body in (("rg", rg_body), ("ffmpeg", ff_body)):
                    stub = bindir / tool
                    stub.write_text("#!/bin/sh\n" + script_body, encoding="utf-8")
                    stub.chmod(0o755)
                harness = root / "run_broken_shims.sh"
                harness.write_text(
                    body + '\nOS=linux\nDISTRO=debian\nIS_INTERACTIVE=true\nid() { if [ "$1" = -u ]; then echo 1000; else command id "$@"; fi; }\n'
                    + 'sudo() { return 1; }\nprompt_yes_no() { printf "PROMPT:%s\\n" "$1"; return 1; }\nshow_manual_install_hint() { :; }\n'
                    + f'PATH="{bindir}"\ninstall_system_packages\n', encoding="utf-8",
                )
                res = subprocess.run([bash, str(harness)], check=False, capture_output=True, text=True, encoding="utf-8", timeout=30)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertEqual([line[7:] for line in res.stdout.splitlines() if line.startswith("PROMPT:")], [f"Install {expected_desc}? (requires sudo)"])
                self.assertNotIn("rg broken", res.stderr)


if __name__ == "__main__":
    unittest.main()
