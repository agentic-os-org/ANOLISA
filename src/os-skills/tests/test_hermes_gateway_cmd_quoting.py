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

"""Regression tests for quoting $HERMES_CMD in maybe_start_gateway."""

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

_BASE_TOOLS = ("grep", "cut", "nohup")


def _run_gateway_harness(
    root: Path,
    *,
    env_content: str,
    with_systemctl: bool,
    interactive: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    body = SCRIPT.read_text(encoding="utf-8").rstrip()
    assert body.endswith("main"), "install.sh must end in a bare main invocation"
    body = body[: -len("main")]

    home_dir = root / "user home"
    link_dir = home_dir / ".local" / "bin"
    link_dir.mkdir(parents=True)
    hermes_home = home_dir / ".hermes"
    (hermes_home / "logs").mkdir(parents=True)
    (hermes_home / ".env").write_text(env_content, encoding="utf-8")

    invocations = root / "hermes_calls.log"
    fake_hermes = link_dir / "hermes"
    fake_hermes.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{invocations}"\nexit 0\n',
        encoding="utf-8",
    )
    fake_hermes.chmod(0o755)

    bindir = root / "bin"
    bindir.mkdir()
    for tool in _BASE_TOOLS:
        found = shutil.which(tool)
        if found:
            (bindir / tool).symlink_to(found)
    if with_systemctl:
        fake_systemctl = bindir / "systemctl"
        fake_systemctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_systemctl.chmod(0o755)

    harness = root / "run_gateway.sh"
    harness.write_text(
        body
        + f'\nHOME="{home_dir}"\n'
        + f'HERMES_HOME="{hermes_home}"\n'
        + 'DISTRO="linux"\n'
        + f'IS_INTERACTIVE={"true" if interactive else "false"}\n'
        + "can_use_tty() { return 0; }\n"
        + "prompt_yes_no() { return 0; }\n"
        + f'PATH="{bindir}"\n'
        + "maybe_start_gateway\n"
        + "wait\n",
        encoding="utf-8",
    )
    bash = shutil.which("bash")
    assert bash is not None
    res = subprocess.run(
        [bash, str(harness)],
        check=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    lines = (
        invocations.read_text(encoding="utf-8").splitlines()
        if invocations.exists()
        else []
    )
    return res, lines


@unittest.skipUnless(os.name == "posix", "POSIX bash is required")
class TestHermesGatewayCmdQuoting(unittest.TestCase):
    def test_systemctl_gateway_commands_quote_hermes_path_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res, calls = _run_gateway_harness(
                Path(tmp),
                env_content="TELEGRAM_BOT_TOKEN=secret-token\n",
                with_systemctl=True,
            )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(calls, ["gateway install", "gateway start"])

    def test_background_gateway_quotes_hermes_path_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res, calls = _run_gateway_harness(
                Path(tmp),
                env_content="TELEGRAM_BOT_TOKEN=secret-token\n",
                with_systemctl=False,
            )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(calls, ["gateway"])

    def test_whatsapp_pairing_quotes_hermes_path_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res, calls = _run_gateway_harness(
                Path(tmp),
                env_content="WHATSAPP_ENABLED=true\n",
                with_systemctl=True,
                interactive=True,
            )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(calls, ["whatsapp", "gateway install", "gateway start"])


if __name__ == "__main__":
    unittest.main()
