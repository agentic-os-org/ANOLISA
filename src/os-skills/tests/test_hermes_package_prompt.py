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
    for tool, wanted in (("rg", need_ripgrep), ("ffmpeg", need_ffmpeg)):
        if not wanted:
            fake = bindir / tool
            fake.write_text("#!/bin/sh\necho fake 1.0\n", encoding="utf-8")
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


if __name__ == "__main__":
    unittest.main()
